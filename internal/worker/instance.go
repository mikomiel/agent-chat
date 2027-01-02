package worker

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"sync"
	"time"
)

// This file runs the worker inside the process of its parent. The operations, their time limits and the redaction are those
// of worker.go and pipe.go. Instance also does what integrations/shared/worker-core.js does for a worker behind a pipe, with
// the same codes.
//
// One limit has no counterpart: a worker behind a pipe ends when its parent is silent for 90 s. Here they end together.

const (
	termTime  = 4 * time.Second // after Stop, for the request that runs
	closeTime = 5 * time.Second // after Stop, for all
)

// Refusal is the code of a failure that ended the worker.
type Refusal = codeError

var (
	ErrStopped = errors.New("CHAT_REQUEST_UNCERTAIN") // Stop came during the request
	ErrClosed  = errors.New("CHAT_WORKER_CLOSED")
	ErrBusy    = errors.New("CHAT_WORKER_BUSY")
)

// Settings are those of one join. They hold the host token: never print them.
type Settings struct {
	Directory, ServerOrigin, HostToken string
	NativeSessionID, BootID, Harness   string
	KeyDigest                          string // of the connection key, or "" without one
	Repositories                       map[string][]string

	// Before is the first step of the join, inside its time limit. After an error nothing is registered.
	Before func(context.Context) error
	// Joined is called before the join is answered. end sends the end of the instance, with the token in memory. It uses no
	// file, and any goroutine can call it at any time.
	Joined func(end func(context.Context) error)
	// Watch calls each step that a file system can block, once.
	Watch func(step func())
}

// Instance is one worker: its join, its requests, one at a time, and the end of its instance.
type Instance struct {
	worker *worker
	join   object // the frame, which holds the host token

	tasks    chan task     // never has more than one
	stopping chan struct{} // closed by Stop
	closed   chan struct{}

	stop                     sync.Once
	cancelRequest, cancelAll context.CancelFunc

	mu      sync.Mutex
	over    bool // it takes no more requests
	running bool
	leftAt  time.Time // of Stop
}

type task struct {
	ctx   context.Context // ends this request alone
	frame object
	done  chan taskResult // with room for the result, because the caller can leave first
	taken chan struct{}   // closed when the caller has the result, or has left without it
}

type taskResult struct {
	result jsontext.Value
	err    error
}

// Start makes a worker. Call Join next, and Stop in the end.
func Start(s Settings) *Instance { return startWorker(&worker{}, s) }

func startWorker(w *worker, s Settings) *Instance {
	all, cancelAll := context.WithCancel(context.Background()) // Stop ends it
	request, cancelRequest := context.WithCancel(all)
	p := &Instance{
		worker: w,
		join: object{
			"op": "join", "enabled": true, "directory": s.Directory, "server_origin": s.ServerOrigin,
			"host_token": s.HostToken, "native_session_id": s.NativeSessionID, "boot_id": s.BootID, "harness": s.Harness,
		},
		tasks: make(chan task, 1), stopping: make(chan struct{}), closed: make(chan struct{}),
		cancelRequest: cancelRequest, cancelAll: cancelAll,
	}
	if s.KeyDigest != "" {
		p.join["connection_key_hash"] = s.KeyDigest
	}
	if len(s.Repositories) > 0 {
		p.join["repositories"] = s.Repositories
	}
	w.parentLeft = p.stopped
	go p.serve(request, all, s)
	return p
}

// Join returns the answer to the join, a JSON object.
func (p *Instance) Join() (jsontext.Value, error) { return p.ask(context.Background(), p.join) }

// Request returns the answer to one request after the join, a JSON object. A Refusal has ended the worker. Fields must be a
// JSON object.
func (p *Instance) Request(operation string, fields any) (jsontext.Value, error) {
	return p.send(context.Background(), operation, fields)
}

// Receipts is Request for the two operations about receipts. The end of ctx ends the request, if it still runs: the answer is
// then the refusal CLI_INTERRUPTED, and the worker goes on. Nothing is sent after the end of ctx. The server can have applied
// what was sent before.
func (p *Instance) Receipts(ctx context.Context, operation string, fields any) (jsontext.Value, error) {
	return p.send(ctx, operation, fields)
}

func (p *Instance) send(ctx context.Context, operation string, fields any) (jsontext.Value, error) {
	text, err := json.Marshal(fields)
	if err != nil {
		return nil, codeError("INVALID_REQUEST")
	}
	frame, err := decodeObject(text)
	if err != nil {
		return nil, codeError("INVALID_REQUEST")
	}
	frame["op"] = operation
	return p.ask(ctx, frame)
}

// Stop ends the instance. It does not wait and can be called again. A request that runs still has 4 seconds to reach the
// server, but its caller gets ErrStopped at once.
func (p *Instance) Stop() {
	p.stop.Do(func() {
		p.mu.Lock()
		p.over = true
		p.leftAt = time.Now()
		close(p.stopping) // with the lock, see ask
		p.mu.Unlock()
		time.AfterFunc(termTime, p.cancelRequest)
		time.AfterFunc(closeTime, p.cancelAll)
	})
}

// Closed is closed when nothing of the worker runs any more.
func (p *Instance) Closed() <-chan struct{} { return p.closed }

func (p *Instance) ask(ctx context.Context, frame object) (jsontext.Value, error) {
	frame["id"] = 0 // each request has its own answer here
	t := task{ctx, frame, make(chan taskResult, 1), make(chan struct{})}
	p.mu.Lock()
	switch {
	case p.over:
		p.mu.Unlock()
		return nil, ErrClosed
	case p.running:
		p.mu.Unlock()
		return nil, ErrBusy
	}
	p.running = true
	p.tasks <- t
	p.mu.Unlock()
	defer close(t.taken)
	select {
	case o := <-t.done:
		// With the lock, so that serve knows whether the caller has the answer or Stop came before.
		p.mu.Lock()
		defer p.mu.Unlock()
		if p.stopped() {
			return nil, ErrStopped
		}
		p.running = false // only now, so that no other request comes before delivered
		if operation, _ := frame["op"].(string); o.err == nil {
			p.worker.delivered(operation)
		}
		return o.result, o.err
	case <-p.stopping:
		return nil, ErrStopped
	}
}

func (p *Instance) stopped() bool {
	select {
	case <-p.stopping:
		return true
	default:
		return false
	}
}

// next waits for a request. One that came before Stop still runs, as a frame that is in the pipe does.
func (p *Instance) next() (t task, ok bool) {
	select {
	case t = <-p.tasks:
		return t, true
	case <-p.stopping:
	}
	select {
	case t = <-p.tasks:
		return t, true
	default:
		return task{}, false
	}
}

// serve is Run and worker.serve without the pipe. request ends the request that runs, and all also ends the last one.
func (p *Instance) serve(request, all context.Context, s Settings) {
	defer close(p.closed)
	defer p.cancelAll()
	w := p.worker
	for {
		t, ok := p.next()
		if !ok {
			break
		}
		join := !w.joined
		var o taskResult
		s.Watch(func() { o.result, o.err = p.run(request, s, t) })
		p.mu.Lock()
		p.over = p.over || o.err != nil
		p.mu.Unlock()
		t.done <- o
		if o.err != nil {
			<-t.taken // so that leave knows whether the caller has learned of the failure or has left before
			break
		}
		if join {
			s.Watch(func() { sweepRecords(w.directory, w.bootID) })
		}
	}
	if w.joined {
		p.mu.Lock() // after a failure Stop can come now
		left := closeTime - time.Since(p.leftAt)
		p.mu.Unlock()
		s.Watch(func() { _ = w.leave(all, left) }) // after a failure the lease of the server ends the instance
	}
}

// run answers one request. The first one is the join.
func (p *Instance) run(stop context.Context, s Settings, t task) (jsontext.Value, error) {
	const interrupted = `{"refused":"CLI_INTERRUPTED"}`
	if t.ctx.Err() != nil {
		return jsontext.Value(interrupted), nil
	}
	both, cancel := context.WithCancel(t.ctx) // t.ctx is the parent, so its end counts at once
	defer cancel()
	defer context.AfterFunc(stop, cancel)()
	alarm := time.Now().Add(requestTime)
	w := p.worker
	join := !w.joined
	if join {
		ctx, cancel := context.WithDeadline(both, alarm)
		defer cancel()
		if err := s.Before(ctx); err != nil {
			return nil, codeOf(err)
		}
	}
	reply, err := w.answer(both, alarm, t.frame)
	if err != nil && t.ctx.Err() != nil {
		return jsontext.Value(interrupted), nil
	}
	if err != nil {
		return nil, codeOf(err)
	}
	if join {
		s.Joined(w.endInMemory)
	}
	line, err := encode(reply) // also for its limit
	if err != nil {
		return nil, codeOf(err)
	}
	var answer struct {
		Result jsontext.Value `json:"result"`
	}
	if json.Unmarshal(line, &answer) != nil {
		return nil, codeError("INVALID_RESPONSE")
	}
	return answer.Result, nil
}

// endInMemory only reads what the join has set for good.
func (w *worker) endInMemory(ctx context.Context) error {
	_, err := w.request(ctx, call{path: "/v1/instance/end", payload: object{}})
	return err
}
