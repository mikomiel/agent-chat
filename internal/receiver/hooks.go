package receiver

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"math"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// hookRequest is the first frame of a hook. A member of a wrong type counts as absent, as in the JavaScript.
type hookRequest struct {
	op             string
	wait           time.Duration // for the first join
	patience       time.Duration // of the hook, for the whole reply
	permissionMode string
	plan           bool // of Antigravity
	stopped        bool // of Antigravity: the user cancelled the turn
	owner          processHint
	title          *string
	setupHash      *string
	resume         bool
	hold           float64  // how long a waiter stays, in milliseconds; 0 when it does not say
	startedAt      *float64 // when that time began, on the suspend-aware clock
	cwd            *string  // workspace of the harness
}

// processHint is the Claude Code process that a hook names.
type processHint struct {
	kind hintKind
	pid  float64 // of a whole number
	bad  string  // any other value, which is only compared
}

type hintKind int

const (
	hintAbsent hintKind = iota // an older hook names none
	hintBad                    // not a whole number
	hintPID
)

func processOf(pid int) processHint { return processHint{kind: hintPID, pid: float64(pid)} }

// object is a JSON object whose members are read one by one, so that one of a wrong type spoils no other.
type object map[string]jsontext.Value

func readObject(raw jsontext.Value) object {
	var o object
	if json.Unmarshal(raw, &o, local.LikeNode) != nil {
		return nil
	}
	return o
}

// get returns nil for a member that is absent, or is a number that is too large.
func (o object) get(name string) any {
	var value any
	if json.Unmarshal(o[name], &value, local.LikeNode) != nil {
		return nil
	}
	return value
}

func readRequest(frame jsontext.Value) hookRequest {
	members := readObject(frame)
	text := func(name string) *string {
		if value, ok := members.get(name).(string); ok {
			return &value
		}
		return nil
	}
	// clamp (receiver.js:73)
	clamp := func(name string, most time.Duration) time.Duration {
		ms, _ := members.get(name).(float64)
		return time.Duration(min(max(ms, 0), float64(most.Milliseconds())) * float64(time.Millisecond))
	}
	q := hookRequest{
		wait: clamp("wait_ms", maxJoinWait), patience: clamp("patience_ms", maxPatience),
		title: text("title"), setupHash: text("setup_hash"), resume: members.get("resume") == true,
		plan: members.get("plan") == true, stopped: members.get("stopped") == true, cwd: text("cwd"),
	}
	q.op, _ = members.get("op").(string)
	q.permissionMode, _ = members.get("permission_mode").(string)
	const maxSafeInteger = 1<<53 - 1
	if ms, ok := members.get("hold_ms").(float64); ok && ms > 0 && ms <= maxSafeInteger && ms == math.Trunc(ms) {
		q.hold = ms
	}
	if ms, ok := members.get("started_at").(float64); ok {
		q.startedAt = &ms
	}
	if value, present := members["owner_pid"]; present {
		q.owner = processHint{kind: hintBad, bad: string(value)}
		if pid, ok := members.get("owner_pid").(float64); ok && pid == math.Trunc(pid) {
			q.owner = processHint{kind: hintPID, pid: pid}
		}
	}
	return q
}

// contextReply gives a hook the text for the model, or null, and a message for the user. With ack the hook confirms its output.
type contextReply struct {
	Context *string `json:"context"`
	Ack     bool    `json:"ack,omitzero"`
	Message string  `json:"message,omitzero"`
	WriteBy float64 `json:"write_by,omitzero"` // of a delivery: no write counts after this reading of the suspend-aware clock
}

// statusReply is every other reply. It has one flag, and a disabled one can have a message for the user.
type statusReply struct {
	OK        bool   `json:"ok,omitzero"`
	Cancelled bool   `json:"cancelled,omitzero"`
	Disabled  bool   `json:"disabled,omitzero"`
	Retired   bool   `json:"retired,omitzero"`
	Error     string `json:"error,omitzero"`
	Arm       string `json:"arm,omitzero"` // of Antigravity: asks the model for an idle waiter
	Message   string `json:"message,omitzero"`
}

// send releases the lock until the reply is written, and reports whether it was. A hook that has left gets nothing.
func (r *receiver) send(l *link, reply any) bool {
	r.mu.Unlock()
	defer r.mu.Lock()
	return l.send(reply) == nil
}

// receipt releases the lock until the hook sends its next frame. It returns what that frame says about the output, or "".
func (r *receiver) receipt(l *link, limit time.Duration) string {
	r.mu.Unlock()
	defer r.mu.Lock()
	done := readObject(l.next(limit))
	outcome, _ := done.get("outcome").(string)
	if done.get("op") != "done" {
		return ""
	}
	return outcome
}

func hasClosed(l *link) bool {
	select {
	case <-l.closed:
		return true
	default:
		return false
	}
}

// limitMessage (receiver.js:514-518) says that the join waits for a free place on the server: once for each wait.
func (r *receiver) limitMessage(l *link) string {
	if !r.full || r.fullShown || hasClosed(l) {
		return ""
	}
	r.fullShown = true
	return instanceLimitNotice
}

// offMessage (receiver.js:506-510) says once that the server has delivery switched off.
func (r *receiver) offMessage(l *link) string {
	if !r.deliveryOff || r.offShown || hasClosed(l) {
		return ""
	}
	r.offShown = true
	return deliveryOffNotice
}

// announce (receiver.js:520-523 and 658-659) gives the hook the binding and waits for its receipt.
func (r *receiver) announce(l *link, a *announcement, message string) {
	r.send(l, contextReply{Context: &a.text, Ack: true, Message: message})
	if r.receipt(l, receiptWait) == "written" {
		r.confirm(a)
	}
}

// disabledReply (receiver.js:635-639) tells the user the reason once.
func (r *receiver) disabledReply() statusReply {
	reply := statusReply{Disabled: true}
	if !r.failureShown {
		r.failureShown = true
		reply.Message = fmt.Sprintf("SessionYard stopped (%s); the Claude Code session is unchanged.", r.failure)
	}
	return reply
}

// onStart is receiver.js:641-660.
func (r *receiver) onStart(q hookRequest, l *link) {
	r.active = r.host.mono()
	// The start may have removed the text of the binding, by a compaction or a resume. That counts from now, before any wait: a
	// turn that arrives during the wait is newer than this start.
	r.announced = ""
	r.shown++
	from := r.shown
	r.within(r.attempted, q.wait)
	if r.failure != "" {
		r.send(l, r.disabledReply())
		return
	}
	if a := r.announcement(true, from); a != nil {
		r.announce(l, a, joinNotice(*r.joined))
		return
	}
	r.send(l, contextReply{Message: r.limitMessage(l)})
}

// setNative (receiver.js:662-667) takes the state from a hook. A hook without a permission mode says nothing about it.
func (r *receiver) setNative(q hookRequest, running string) {
	r.active = r.host.mono()
	switch q.permissionMode {
	case "":
		r.native = nativeUnknown
	case "plan":
		r.native = nativePlan
	default:
		r.native = running
	}
	r.stopped = false
}

// onTurn is receiver.js:669-693.
func (r *receiver) onTurn(q hookRequest, l *link) {
	deadline := r.host.wall().Add(q.patience) // for the whole reply: the report below uses this time too
	r.cancelWaiter(statusReply{Cancelled: true})
	from := r.shown
	r.setNative(q, nativeBusy)
	// Only the prompt that started this receiver waits for the join.
	joinWait := min(q.wait, q.patience)
	if joinWait > 0 {
		r.within(r.attempted, joinWait)
	}
	if r.failure != "" {
		r.send(l, r.disabledReply())
		return
	}
	// A slow request does not hold up every hook, and the prompt that waited for the join gets its binding at once. The next
	// hook, or the waiter, asks for messages.
	busy := r.inflight > 0 || joinWait > 0
	reported := r.report(!busy)
	if !busy {
		r.wait(reported)
		if d := r.deliver(consumer{link: l, from: from, deadline: deadline}); d != nil {
			r.wait(d.ended)
			if d.replied {
				return
			}
		}
	}
	// The report and the delivery can end the binding that this turn began with, so the one that is current now is announced.
	a, message := r.announcement(false, from), r.limitMessage(l)
	if message == "" {
		message = r.offMessage(l)
	}
	if a != nil {
		r.announce(l, a, message)
		return
	}
	r.receiptsReply(l, message)
}

// onStop is receiver.js:695-700.
func (r *receiver) onStop(q hookRequest, l *link) {
	r.setNative(q, nativeIdle)
	r.releaseReceipts()
	r.within(r.report(false), reportWait)
	r.send(l, statusReply{OK: true})
}

// shutdown (receiver.js:737-748) ends the receiver. The listener goes first, so a resumed session can bind a new socket while
// this worker ends its instance. finish, if not nil, runs with the lock when the worker has ended, before the exit.
func (r *receiver) shutdown(finish func()) {
	if r.closed {
		return
	}
	r.closed = true
	r.host.release()
	r.wake.poll.stop()
	r.cancelWaiter(statusReply{Cancelled: true})
	if r.waiter != nil { // it gets a message now, and the poll would go on
		r.waiter.poll.stop()
	}
	r.heartbeatTimer.stop()
	r.watchTimer.stop()
	r.refreshTimer.stop()
	r.rejoinTimer.stop()
	r.stopLive()
	dropped := r.boot.drop()
	r.spawn(func() {
		r.within(dropped, stopGrace)
		if finish != nil {
			finish()
		}
		close(r.exited)
	})
}

// retire (receiver.js:752-757) ends the receiver for a hook with another setup, and tells it to start the next one. Two hooks
// of one session start run at once, so each of them is told.
func (r *receiver) retire(l *link) {
	if r.retiring == nil {
		r.retiring = make(chan struct{})
		r.shutdown(func() {
			close(r.retiring)
			r.within(nil, retireLinger)
		})
	}
	r.wait(r.retiring)
	r.send(l, statusReply{Retired: true})
}

func (r *receiver) follow(pid int) {
	r.owner = processOf(pid)
	r.ownerStart = r.host.startTime(pid)
}

// adoptOwner (receiver.js:764-769) follows the process that a hook names, if it runs. The waiter belongs to the process
// before it, which can have another setup.
func (r *receiver) adoptOwner(hint processHint) bool {
	if hint.kind != hintPID || hint.pid <= 1 || hint.pid > math.MaxInt32 || !r.host.alive(int(hint.pid)) {
		return false
	}
	dropped := false
	if hint != r.owner {
		dropped = r.waiter != nil
		r.leaveWaiter()
	}
	r.follow(int(hint.pid))
	return dropped
}

// ownerRunning (receiver.js:774-778) reports that the recorded process runs, and not a later one with its pid. A start time that
// cannot be read proves nothing.
func (r *receiver) ownerRunning() bool {
	pid := int(r.owner.pid)
	if !r.host.alive(pid) {
		return false
	}
	if r.ownerStart == "" {
		return true
	}
	current := r.host.startTime(pid)
	return current == "" || current == r.ownerStart
}

// otherSetup (receiver.js:795) reports that the hook runs with another config or connection key.
func (r *receiver) otherSetup(q hookRequest) bool {
	return q.setupHash != nil && *q.setupHash != r.setupHash
}

// onOtherSetup (receiver.js:801-811) is for a hook with another setup while a delivery runs. The receiver cannot end yet: the
// server settles a claim of an ended instance as uncertain and never offers that batch again. So the state follows the hook,
// but the hook gets nothing of the old setup. A later start or turn ends the receiver.
func (r *receiver) onOtherSetup(q hookRequest, l *link) {
	if q.op == "start" {
		r.announced = ""
		r.shown++
	} else {
		r.cancelWaiter(statusReply{Cancelled: true})
		r.setNative(q, nativeBusy)
		r.report(false)
	}
	r.send(l, contextReply{})
}

// handle serves one connection. It takes the lock.
func (r *receiver) handle(first jsontext.Value, l *link) {
	q := readRequest(first)
	r.mu.Lock()
	defer r.mu.Unlock()
	if q.cwd != nil && strings.HasPrefix(*q.cwd, "/") {
		r.cwd = *q.cwd
	}
	if r.antigravity() {
		r.dispatchAntigravity(q, l)
		return
	}
	r.dispatch(q, l)
}

// dispatch is receiver.js:784-786 (lateEnd) and 813-855 (handle).
func (r *receiver) dispatch(q hookRequest, l *link) {
	owned := q.owner == r.owner
	// An end of a process that a resume replaced is late, and is not even a contact. Any other end counts, also one that names no
	// process, or that comes when the followed process is gone: Claude Code can exit before its end hook runs.
	if q.op == "end" && q.owner.kind == hintPID && !owned && r.ownerRunning() {
		r.send(l, statusReply{OK: true})
		return
	}
	resume := q.op == "wait" && q.resume
	ofTurn := q.op == "stop" || q.op == "wait" && !resume // the setup that the turn ended with goes on
	if ofTurn && q.owner.kind != hintAbsent && !owned && r.ownerRunning() {
		if q.op == "stop" {
			r.turned[q.owner] = true
		}
		switch {
		case r.otherSetup(q):
			r.send(l, contextReply{})
		case q.op == "stop":
			r.send(l, statusReply{OK: true})
		default:
			r.send(l, statusReply{Cancelled: true})
		}
		return
	}
	r.contact = r.host.wall()
	if q.op == "turn" || q.op == "stop" {
		r.turned[q.owner] = true
	}
	// After a turn, the Stop of that process registers a waiter, so this resume is late.
	if resume && r.turned[q.owner] {
		r.send(l, statusReply{Cancelled: true})
		return
	}
	if r.closed {
		if r.retiring != nil && r.otherSetup(q) && (q.op != "wait" || resume) {
			r.retire(l)
		} else {
			r.send(l, statusReply{Disabled: true})
		}
		return
	}
	// A session that is resumed in a new process names it with its start or its resume. Any other hook only recovers a receiver
	// whose owner is gone, and an end never does.
	moves := q.op == "start" || resume || q.op != "end" && !r.ownerRunning()
	if ofTurn {
		if r.otherSetup(q) && !owned {
			r.send(l, contextReply{})
			return
		}
		if moves {
			r.adoptOwner(q.owner)
		}
		if q.op == "stop" {
			r.onStop(q, l)
		} else {
			r.onWait(q, l)
		}
		return
	}
	differs := r.otherSetup(q)
	if differs && !moves && !owned { // a process that is not followed says nothing about the session
		r.send(l, contextReply{})
		return
	}
	if q.setupHash != nil && (moves || owned) {
		r.outdated = differs
	}
	if differs && !r.delivering {
		r.retire(l)
		return
	}
	droppedWaiter := false
	if moves {
		droppedWaiter = r.adoptOwner(q.owner)
	}
	if differs {
		if droppedWaiter && q.op == "start" {
			r.reportPassive()
		}
		if resume { // no later hook of that process may come, so it is held until the delivery has ended
			r.wait(r.claiming)
			r.dispatch(q, l)
		} else {
			r.onOtherSetup(q, l)
		}
		return
	}
	if q.title != nil {
		r.title = q.title
	}
	switch q.op {
	case "wait":
		r.onWait(q, l)
	case "start":
		if droppedWaiter {
			r.reportPassive()
		}
		r.onStart(q, l)
	case "turn":
		r.onTurn(q, l)
		r.receiptsPass(false)
	case "end": // receiver.js:730-733
		r.send(l, statusReply{OK: true})
		r.shutdown(nil)
	default:
		r.send(l, statusReply{Error: "bad_op"})
	}
}

// idleTooLong (receiver.js:860-861) reports that a session gives its place on the server back. An interrupted turn fires no
// hook, so a turn does not count as use. A receiver that turned chat off stays, or the next one would forget that.
func (r *receiver) idleTooLong() bool {
	return r.idleRelease > 0 && r.joined != nil && r.inflight == 0 && r.cancelReceipts == nil &&
		r.host.mono()-r.active >= r.idleRelease
}

// start is receiver.js:865-874.
func (r *receiver) start() {
	r.watchTimer = r.every(ownerEvery, func() {
		if r.antigravity() {
			r.watchAntigravity()
			return
		}
		if r.idleTooLong() {
			r.shutdown(nil)
			return
		}
		if r.waiter != nil {
			r.contact = r.host.wall()
		}
		// A Claude Code process that crashed sends no end.
		if !r.ownerRunning() && wallSince(r.contact, r.host.wall()) > quietTime {
			r.shutdown(nil)
		}
	})
	// A binding that could not be shown must not be joined for.
	if !bindingFits(r.binding(longestJoin(r.directory, r.pkg.Harness()))) {
		r.disable("CHAT_BINDING_TOO_LONG")
		return
	}
	if !r.antigravity() {
		r.refreshTimer = r.every(refreshEvery, r.refreshReceipts)
	}
	r.spawn(r.connect)
}

// run (receiver.js:879-893) is the process of one session: its arguments are the session of the harness and the pid of the
// harness. It returns when the process can exit. What still runs then waits for a hook that is connected, and the exit ends it.
//
// start makes the worker of each join. nil is the worker in this process.
func run(pkg local.Package, args []string, start func(joinRequest) (worker, error)) error {
	identity := pkg.ConfigIdentity() // before the config: a write between the two then ends a latch, and never keeps one
	config := pkg.Load()
	if config == nil || len(args) < 2 || len(args) > 3 || args[0] == "" {
		return errors.New("SessionYard is not configured")
	}
	workspaceCwd := ""
	if len(args) == 3 && strings.HasPrefix(args[2], "/") {
		workspaceCwd = args[2]
	}
	if workspaceCwd == "" {
		if cwd := os.Getenv("AGENT_CHAT_WORKSPACE_CWD"); strings.HasPrefix(cwd, "/") {
			workspaceCwd = cwd
		}
	}
	directory, err := local.StateDirectory(config.Directory)
	if err != nil {
		return err
	}
	path, err := pkg.SocketPath(directory, args[0])
	if err != nil {
		return err
	}
	python, err := config.Python()
	if err != nil {
		return err
	}
	keyDigest := os.Getenv("AGENT_CHAT_CONNECTION_KEY_DIGEST")
	setupHash, err := config.SetupHash(directory, keyDigest)
	if err != nil {
		return err
	}
	owner, err := strconv.Atoi(args[1])
	if err != nil {
		return fmt.Errorf("the owner: %w", err)
	}
	p := newProcess(path, directory, args[0])
	p.pkg = pkg
	if start == nil {
		start = p.start
	}
	// From here on a signal ends the receiver as the end of the session does. A later one changes nothing.
	signalled, release := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP)
	defer release()
	h := newHost()
	h.watch = p.watch
	h.latch = func(pid int, start string) bool { return writeLatch(path, pid, start, identity) }
	var r *receiver
	h.start = func(bootID string) (worker, error) {
		cwd := workspaceCwd
		if r != nil {
			cwd = r.cwd
		}
		return start(joinRequest{
			directory: directory, serverOrigin: config.ServerOrigin, hostToken: config.HostToken,
			sessionID: args[0], bootID: bootID, keyDigest: keyDigest, cwd: cwd,
			repositories: local.RepositoriesForCwd(cwd, config.ForgeHosts),
		})
	}
	r = newReceiver(settings{
		pkg: pkg, directory: directory, python: python, toolRoute: config.ToolRoute, setupHash: setupHash,
		noticeBodies: config.NoticeBodies, sessionID: args[0], idleRelease: config.IdleRelease, owner: owner,
		cwd: workspaceCwd,
	}, h)
	// The lock holds the first hooks back until the receiver has started.
	r.mu.Lock()
	socket, err := listen(path, r.handle)
	if err != nil {
		r.mu.Unlock()
		return err
	}
	// The socket is won here, and nothing has joined yet.
	r.host.release = func() {
		p.watch(func() {
			p.pointer.release(socket)
			r.wake.place.close()
		})
	}
	r.start()
	r.mu.Unlock()
	if r.antigravity() && config.IdleWake {
		go r.openWake()
	}
	defer context.AfterFunc(signalled, func() {
		r.mu.Lock()
		defer r.mu.Unlock()
		r.shutdown(nil)
	})()
	select {
	case <-r.exited:
		return nil
	case <-p.stuck:
		socket.abandon()
		p.endInstance()
		return errOperationStuck
	}
}
