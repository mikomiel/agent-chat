package receiver

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"math"
	"math/rand/v2"
	"slices"
	"sync"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// This file, hooks.go, deliver.go, waiter.go and pass.go are integrations/claude-code/lib/receiver.js. This one has the state
// of a session and its worker; hooks.go has the requests of the hooks and the end; deliver.go gives a hook its messages;
// waiter.go wakes an idle session; pass.go has the sender receipts. antigravity.go, wake.go and latch.go are what the receiver of
// integrations/antigravity does in another way.
//
// The JavaScript runs on one thread and gives way only where it awaits. Here one lock stands for that thread, and it is
// released only in wait, within, ask, askReceipts, join, send and receipt. So what is atomic there is atomic here, and the two
// sources can be compared line by line. Each function names its lines there. All of them need the lock, unless the comment says
// otherwise.

const (
	heartbeatEvery = 30 * time.Second
	ownerEvery     = 30 * time.Second
	quietTime      = 3 * time.Minute        // without a contact, before a receiver without its owner ends
	stopGrace      = 6 * time.Second        // for the worker, at the end
	retireLinger   = 250 * time.Millisecond // for a hook that connected before the end
	receiptWait    = 2 * time.Second        // for a hook to confirm its output

	maxJoinWait = 10 * time.Second
	maxPatience = 30 * time.Second
	reportWait  = 3 * time.Second
)

// briefOutage are the refusals of a heartbeat, a pending read or a status after which the worker keeps the binding. The next one
// is the retry, so they use up no rejoin.
var briefOutage = []string{"SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"}

// settings are fixed for the life of a receiver.
type settings struct {
	pkg                       local.Package
	directory                 string // resolved
	python                    string
	toolRoute                 string
	noticeBodies              bool // a notice carries the bodies of its messages
	setupHash                 string
	sessionID                 string // of the harness
	idleRelease               time.Duration
	idleWaiterMaxDisconnected time.Duration
	owner                     int // the process of the harness that started this receiver
}

// host is what the receiver reads and starts outside itself. The tests replace it.
type host struct {
	start     func(bootID string) (worker, error)
	wall      func() time.Time
	mono      func() time.Duration // stands still in a suspend
	since     func() float64       // milliseconds that count a suspend, or NaN; the hooks read the same clock
	timer     func(time.Duration) (fired <-chan time.Time, stop func() bool)
	random    func() float64 // in [0, 1)
	alive     func(pid int) bool
	startTime func(pid int) string             // "" when it cannot be read
	release   func()                           // stops to listen
	latch     func(pid int, start string) bool // records for the hooks of that process that chat is off; false when it cannot
	watch     func(step func())                // runs a step that a file system can block; see process.watch
}

// newHost is the real host, without start and release.
func newHost() host {
	began := time.Now()
	return host{
		wall: time.Now,
		mono: func() time.Duration { return time.Since(began) },
		since: func() float64 {
			ms, err := local.SinceMS()
			if err != nil { // then nothing is handed over
				return math.NaN()
			}
			return ms
		},
		timer: func(d time.Duration) (<-chan time.Time, func() bool) {
			t := time.NewTimer(d)
			return t.C, t.Stop
		},
		random:    rand.Float64,
		alive:     func(pid int) bool { return pid > 1 && processAlive(pid) },
		startTime: processStartTime,
		watch:     func(step func()) { step() },
	}
}

// The native states of a session, as its hooks tell them.
const (
	nativeUnknown = "unknown"
	nativeIdle    = "idle"
	nativeBusy    = "busy"
	nativePlan    = "plan"
)

// receiver follows one Claude Code session and owns its worker.
type receiver struct {
	settings
	host host

	mu    sync.Mutex
	tasks sync.WaitGroup // each goroutine that this receiver starts

	policy rejoinPolicy
	boot   *boot

	live      worker         // nil while none runs
	joined    *joinedSession // nil without a join
	bootID    string         // of the join
	announced string         // the boot identifier whose binding the model has been shown
	shown     int            // counts the starts: each one drops the earlier receipt of a binding

	native  string
	stopped bool    // no turn event yet
	title   *string // the newest one that a hook named

	failure       string // why chat is off for good
	failureShown  bool
	connecting    bool // a join is open, with its first heartbeat
	uncertainJoin bool // the last join can have registered

	full      bool // the server had no free place for the last join
	fullShown bool

	closed   bool
	exited   chan struct{} // closed when the process can exit
	retiring chan struct{} // closed when the worker has ended, if a hook with another setup ends this receiver

	reported   string // the state that the newest heartbeat carries, as JSON
	reportWait <-chan struct{}
	waiter     *waiter
	wake       wake                 // of Antigravity, in place of waiter
	turned     map[processHint]bool // the processes that sent a turn or a stop

	delivering  bool
	claiming    <-chan struct{} // closed when the newest delivery has ended
	outdated    bool            // the last hook that was compared has another setup, so nothing new is claimed
	deliveryOff bool            // the server has delivery switched off
	offShown    bool

	inflight   int        // the counted sequences that run or wait for their turn
	queue      []sequence // those that wait, counted or not
	draining   bool
	contact    time.Time     // of a hook, or of a waiter that is there
	active     time.Duration // the last start, turn, stop or wake, on the monotonic clock
	owner      processHint   // the process that the owner check follows; a resume replaces it
	ownerStart string        // so a later process with the same pid is not taken for it

	receipts       receiptState
	staged         *receiptNotice     // waits for a hook that has nothing else to carry
	handing        bool               // a notice is on its way to a hook, and not yet confirmed
	passing        bool               // a receipts pass runs or waits for its turn
	markAfter      bool               // a notice was confirmed during that pass, so its mark follows
	cancelReceipts context.CancelFunc // of the receipts request that runs; nil without one

	heartbeatTimer, rejoinTimer, watchTimer, refreshTimer *timer

	attempted chan struct{} // closed when the first join has ended, in one way or the other
}

// newReceiver is receiver.js:91-149. It starts nothing.
func newReceiver(s settings, h host) *receiver {
	r := &receiver{
		settings: s, host: h, boot: newBoot(s.directory),
		native: nativeUnknown, stopped: true,
		exited: make(chan struct{}), attempted: make(chan struct{}),
		turned: map[processHint]bool{}, claiming: closedChan(),
		contact: h.wall(), active: h.mono(),
	}
	r.boot.watch = h.watch
	r.receipts.polled(h.wall()) // a session that has just joined has sent nothing yet
	r.follow(s.owner)
	return r
}

// spawn runs task on its own goroutine, with the lock. It stands for the call of an async function that nobody awaits. Each
// task ends by itself after shutdown: the timers are stopped, and the requests of a stopped worker return.
func (r *receiver) spawn(task func()) {
	r.tasks.Go(func() {
		r.mu.Lock()
		defer r.mu.Unlock()
		task()
	})
}

// wait releases the lock until ended is closed.
func (r *receiver) wait(ended <-chan struct{}) {
	r.mu.Unlock()
	defer r.mu.Lock()
	<-ended
}

// within (receiver.js:172-175) releases the lock until ended is closed, but no longer than limit. With nil it waits for limit.
func (r *receiver) within(ended <-chan struct{}, limit time.Duration) {
	r.mu.Unlock()
	defer r.mu.Lock()
	fired, stop := r.host.timer(limit)
	defer stop()
	select {
	case <-ended:
	case <-fired:
	}
}

// timer is a call that is still to come.
type timer struct {
	stopped bool
	cancel  chan struct{}
}

// stop can be called again, and on nil.
func (t *timer) stop() {
	if t != nil && !t.stopped {
		t.stopped = true
		close(t.cancel)
	}
}

// after runs f with the lock when d has passed.
func (r *receiver) after(d time.Duration, f func()) *timer { return r.schedule(d, false, f) }

// every runs f with the lock each time that d has passed. f must not release the lock.
func (r *receiver) every(d time.Duration, f func()) *timer { return r.schedule(d, true, f) }

func (r *receiver) schedule(d time.Duration, again bool, f func()) *timer {
	t := &timer{cancel: make(chan struct{})}
	fired, stop := r.host.timer(d)
	r.tasks.Go(func() {
		for {
			select {
			case <-t.cancel:
				stop()
				return
			case <-fired:
			}
			r.mu.Lock()
			if !t.stopped {
				if again {
					fired, stop = r.host.timer(d)
				}
				f()
			}
			r.mu.Unlock()
			if !again {
				return
			}
		}
	})
	return t
}

// sequence is some requests to the worker that no other request may come between.
type sequence struct {
	run   func() error
	ended chan struct{}
}

// lane (receiver.js:151-155) queues a sequence: one runs at a time, in the order of the calls. The channel is closed when it has
// ended and its failure was handled.
func (r *receiver) lane(run func() error) <-chan struct{} {
	ended := make(chan struct{})
	r.queue = append(r.queue, sequence{run, ended})
	if !r.draining {
		r.draining = true
		r.spawn(r.drain)
	}
	return ended
}

// exclusive (receiver.js:163-171, exclusive and guard) queues a counted sequence. While one is counted, no hook claims.
//
// Behind a receipts request it ends that request, and goes as soon as the worker has answered. There a heartbeat counts only
// from its start, so that a hook which comes before that queues its claim behind it. atOnce is for what a hook queues for its
// own claim: it counts from now on, as it does without a receipts request, and a second hook does not wait for that delivery.
func (r *receiver) exclusive(run func() error, atOnce bool) <-chan struct{} {
	counted := atOnce || r.cancelReceipts == nil
	if counted {
		r.inflight++
	}
	if r.cancelReceipts != nil {
		r.cancelReceipts()
	}
	return r.lane(func() error {
		if !counted {
			r.inflight++
		}
		defer func() { r.inflight-- }()
		return run()
	})
}

// drain runs the queue. It keeps the lock between two sequences, so the next one starts before a hook that waited for the last
// one goes on. That is the order in the JavaScript, and without it such a hook reports a state that is already on its way.
func (r *receiver) drain() {
	for len(r.queue) > 0 {
		next := r.queue[0]
		r.queue = r.queue[1:]
		if err := next.run(); err != nil {
			r.handleFailure(err)
		}
		close(next.ended)
	}
	r.draining = false
}

// state (receiver.js:177-183). The state is "offline" or "stopped", or one of the native ones.
func (r *receiver) state() string {
	switch {
	case r.failure != "":
		return "offline"
	case r.native == nativePlan:
		return nativePlan
	case r.stopped:
		return "stopped"
	}
	return r.native
}

type heartbeatState struct {
	NativeState string  `json:"native_state"`
	Stopped     bool    `json:"stopped"`
	PlanMode    bool    `json:"plan_mode"`
	WakeReady   bool    `json:"wake_ready"`
	Title       *string `json:"title,omitzero"` // without one the server keeps the title that it has
}

func (r *receiver) wakeReady() bool {
	state := r.state()
	if state != nativeIdle && state != nativeBusy {
		return false
	}
	if r.antigravity() {
		return len(r.wake.waiters) > 0
	}
	return r.waiter != nil
}

// heartbeatState (receiver.js:186-194) is the state for the server, and the same as text, to compare it.
func (r *receiver) heartbeatState() (heartbeatState, string) {
	now := heartbeatState{NativeState: nativeUnknown, WakeReady: r.wakeReady(), Title: r.title}
	switch r.state() {
	case nativeIdle:
		now.NativeState = nativeIdle
	case nativeBusy:
		now.NativeState = nativeBusy
	case nativePlan:
		now.PlanMode, now.Stopped = true, r.stopped
	default:
		now.Stopped = true
	}
	text, err := json.Marshal(now)
	if err != nil { // the title comes from a decoder, which returns only UTF-8
		panic(err)
	}
	return now, string(text)
}

// announcement is a binding on its way to the model.
type announcement struct {
	text  string
	bare  string // without the receipts sentence
	boot  string
	shown int
}

// announcement (receiver.js:234-237) returns the binding that is due, or nil. from is the value of shown when the hook
// arrived. always is for a start, which announces whatever was confirmed before.
func (r *receiver) announcement(always bool, from int) *announcement {
	if r.joined == nil || !always && r.announced == r.bootID {
		return nil
	}
	text := r.binding(*r.joined)
	return &announcement{text, withoutReceipts(text, r.toolRoute), r.bootID, from}
}

func (r *receiver) binding(joined joinedSession) string {
	text := renderBinding(joined, r.python, r.sessionID, r.toolRoute)
	if r.antigravity() {
		return withoutReceipts(text, r.toolRoute)
	}
	return text
}

// confirm (receiver.js:239) records that a hook wrote the binding. It does not count after a later start: that start may have
// removed the text.
func (r *receiver) confirm(a *announcement) {
	if a.shown == r.shown {
		r.announced = a.boot
	}
}

// ask (receiver.js:241-252, ask and check) sends one request and releases the lock until it is answered. refused is the code
// of a refusal that is an ordinary answer. A refusal that proves the lease gone is an error. The worker can be stopped
// meanwhile: look at live before the next step.
func (r *receiver) ask(operation string, fields any) (answer jsontext.Value, refused string, err error) {
	if r.live == nil {
		return nil, "", &workerError{operation: operation, code: "CHAT_WORKER_CLOSED"}
	}
	w := r.live
	r.mu.Unlock()
	answer, err = w.request(operation, fields)
	r.mu.Lock()
	if err != nil {
		return nil, "", err
	}
	refused = refusedCode(answer)
	retried := operation == "heartbeat" || operation == "pending" || operation == "status"
	if rejoins(refused) && !(retried && slices.Contains(briefOutage, refused)) {
		return nil, "", &workerError{operation: operation, code: refused}
	}
	return answer, refused, nil
}

func rejoins(code string) bool {
	return slices.Contains(rejoinCodes, code) || slices.Contains(joinRejoinCodes, code)
}

// beat (receiver.js:255-260) is the sequence of one heartbeat.
func (r *receiver) beat() error {
	state, text := r.heartbeatState()
	r.reported = text
	_, _, err := r.ask("heartbeat", struct {
		State heartbeatState `json:"state"`
	}{state})
	return err
}

// report (receiver.js:265-270) sends the state if it changed. atOnce is for exclusive.
func (r *receiver) report(atOnce bool) <-chan struct{} {
	return r.reportState(atOnce, true)
}

// reportPassive sends a state change (such as waiter attach/detach) on the worker queue without counting
// against inflight, so an advisory wake_ready update never suppresses a concurrent turn delivery or wake poll.
func (r *receiver) reportPassive() <-chan struct{} {
	return r.reportState(false, false)
}

func (r *receiver) reportState(atOnce, counted bool) <-chan struct{} {
	if r.live == nil || r.joined == nil || r.failure != "" {
		return closedChan()
	}
	_, text := r.heartbeatState()
	if text == r.reported {
		return closedChan()
	}
	if !atOnce && r.reportWait != nil {
		return r.reportWait
	}
	if counted && r.cancelReceipts != nil { // the heartbeat has to wait, and a hook that comes before it sends no second one
		r.reported = text
	}
	run := func() error {
		r.reportWait = nil
		return r.beat()
	}
	var done <-chan struct{}
	if counted {
		done = r.exclusive(run, atOnce)
	} else {
		done = r.lane(run)
	}
	if !atOnce {
		r.reportWait = done
	}
	return done
}

// stopLive (receiver.js:274-282).
func (r *receiver) stopLive() {
	w := r.live
	r.live, r.joined, r.reportWait = nil, nil, nil
	r.releaseReceipts() // the feed of the next worker has these rows again
	r.heartbeatTimer.stop()
	if w != nil {
		w.stop()
	}
}

// disable (receiver.js:309-318) turns chat off for the rest of this session.
func (r *receiver) disable(reason string) {
	if r.failure != "" || r.closed {
		return
	}
	r.failure = reason
	r.cancelWaiter(statusReply{Disabled: true})
	r.rejoinTimer.stop()
	r.stopLive()
	r.boot.drop()
	r.endAttempt()
}

func (r *receiver) endAttempt() {
	select {
	case <-r.attempted:
	default:
		close(r.attempted)
	}
}

// handleFailure (receiver.js:320-332) ends the worker. A lease that is gone starts the bounded rejoin; any other failure
// turns chat off.
func (r *receiver) handleFailure(err error) {
	if r.closed || r.failure != "" || r.live == nil {
		return
	}
	failure, _ := errors.AsType[*workerError](err)
	if failure == nil {
		failure = &workerError{}
	}
	code := failure.workerCode
	if code == "" {
		code = failure.code
	}
	join := failure.operation == "join"
	if !rejoins(code) || slices.Contains(joinRejoinCodes, code) && !join {
		r.disable(describeFailure(err))
		return
	}
	if join {
		r.boot.failed(code)
		if code != "INSTANCE_LIMIT" { // which says nothing about a join before it
			r.uncertainJoin = code != "STALE_INSTANCE"
		}
	}
	r.stopLive()
	delay, err := r.policy.next(code, r.host.wall(), r.host.random())
	if err != nil {
		r.disable(err.Error())
		return
	}
	if code == "INSTANCE_LIMIT" {
		r.full = true
	}
	r.rejoinTimer = r.after(delay, r.connect)
}

// connect (receiver.js:334-366) starts a worker and follows it until it ends.
func (r *receiver) connect() {
	if r.closed || r.failure != "" {
		return
	}
	attempt, w := r.open()
	if w == nil {
		return
	}
	// A worker that failed can close before its error is handled. The error decides whether the boot identifier is kept and
	// whether chat goes on, so both steps below come after it: the error of the join is handled in join, and that of any other
	// request in the queue, before an empty sequence can run.
	r.wait(w.closed())
	r.boot.ended(attempt)
	if r.live == w {
		r.wait(r.lane(func() error { return nil }))
	}
	if r.live == w && !r.closed && r.failure == "" {
		r.disable("end:CHAT_WORKER_EXITED")
	}
}

// open starts the next worker and waits until its join has ended. The worker is nil when none was started.
func (r *receiver) open() (*bootAttempt, worker) {
	r.connecting = true
	defer func() { r.connecting = false }()
	r.wait(r.boot.ready())
	if r.closed || r.failure != "" {
		return nil, nil
	}
	if err := r.policy.check(r.host.wall()); err != nil {
		r.disable(err.Error())
		return nil, nil
	}
	attempt, w, err := r.boot.start(r.host.start)
	if err != nil {
		r.disable(describeFailure(err))
		return nil, nil
	}
	r.live = w
	r.join(w, attempt.id)
	r.endAttempt()
	return attempt, w
}

// join is receiver.js:346-362.
func (r *receiver) join(w worker, bootID string) {
	r.mu.Unlock()
	joined, err := w.join()
	r.mu.Lock()
	if r.live != w { // stopped meanwhile, by a failure or by the end
		return
	}
	if err != nil {
		r.handleFailure(err)
		return
	}
	switch text := r.binding(joined); {
	case text == "":
		r.disable("CHAT_PROTOCOL_INVALID")
		return
	case !bindingFits(text):
		r.disable("CHAT_BINDING_TOO_LONG")
		return
	}
	r.joined, r.bootID, r.reported = &joined, bootID, ""
	r.policy.succeeded(r.host.wall())
	r.full, r.fullShown = false, false
	r.uncertainJoin = false
	r.heartbeatTimer = r.every(heartbeatEvery, func() { r.exclusive(r.beat, false) })
	r.wait(r.exclusive(r.beat, false))
}
