package receiver

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"maps"
	"os"
	"os/exec"
	"sync"
	"syscall"
	"time"
)

// Worker speaks the frames of agent_chat.instance_worker. The first Do is the join frame. There is one request at a
// time. An answer of the server that refuses the request is a normal result with a "refused" field; an error is a
// *WorkerError and means that the worker can not be used again.
//
// The end of the context of a "receipts" or "receipts_delivered" request asks the worker to end that request: it then
// answers {"refused": ...} and goes on. No other request is ended by its context.
type Worker interface {
	Do(ctx context.Context, frame map[string]any) (any, error)
	Close(ctx context.Context) error
}

// exiter is what a worker with a process of its own adds: the channel closes when that process has gone.
type exiter interface{ Exited() <-chan struct{} }

// Factory makes the worker of one join.
type Factory func(*Config) (Worker, error)

type WorkerError struct{ Code, WorkerCode, operation string }

func (e *WorkerError) Error() string {
	text := e.Code
	if e.operation != "" {
		text = e.operation + ":" + text
	}
	if e.WorkerCode != "" {
		text += ":" + e.WorkerCode
	}
	return text
}

const (
	maxFrame  = 128 * 1024
	workerMS  = 20_000
	requestMS = workerMS + 2_000
)

// The remote codes that may reach a notice to the user.
var safeCodes = set("UNAUTHENTICATED", "SESSION_FORBIDDEN", "CSRF_FORBIDDEN", "ROOM_FORBIDDEN", "STATE_KEY_FORBIDDEN",
	"BINDING_CONFLICT", "ROOM_CONFLICT", "ROLE_CONFLICT", "STALE_INSTANCE", "IDEMPOTENCY_CONFLICT",
	"NOT_FOUND", "MESSAGE_EXPIRED", "CURSOR_EXPIRED", "INVALID_REQUEST", "INVALID_RESPONSE",
	"INVALID_RECIPIENT", "INVALID_CURSOR", "INVALID_ORIGIN", "DELIVERY_DISABLED", "DELIVERY_BLOCKED",
	"DELIVERY_INELIGIBLE", "DELIVERY_IN_FLIGHT", "DELIVERY_BATCH_CONFLICT", "DELIVERY_CLOSED",
	"DELIVERY_EXHAUSTED", "DELIVERY_BACKOFF", "CONSULTATION_LIMIT", "WAKE_LIMIT", "INSTANCE_LIMIT",
	"REGISTRATION_LIMIT", "PUBLICATION_LIMIT", "BINDING_FILE_UNSAFE", "BINDING_FILE_INVALID",
	"BINDING_FILE_CONFLICT", "REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE",
	"REDIRECT_REFUSED", "HTTP_REFUSED")

func set(items ...string) map[string]bool {
	m := make(map[string]bool, len(items))
	for _, item := range items {
		m[item] = true
	}
	return m
}

func hasCapability(joined object, name string) bool {
	list, _ := joined["capabilities"].([]any)
	for _, item := range list {
		if item == name {
			return true
		}
	}
	return false
}

type answer struct {
	result object
	err    *WorkerError
}

// child is the Python worker as a child process, the port of lib/worker-core.js.
type child struct {
	cmd      *exec.Cmd
	stdin    io.WriteCloser
	mu       sync.Mutex
	pending  chan answer // nil when no request is out
	id       int         // of the newest request
	stopping bool
	cancels  bool
	exited   chan struct{}
}

// StartChild starts the interpreter of the config file with an empty environment.
func StartChild(c *Config) (Worker, error) {
	cmd := exec.Command(c.Python, "-I", "-m", "agent_chat.instance_worker")
	cmd.Dir, cmd.Env = c.Directory, []string{}
	unavailable := &WorkerError{Code: "CHAT_WORKER_UNAVAILABLE"}
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, unavailable
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, unavailable
	}
	if cmd.Start() != nil {
		return nil, unavailable
	}
	w := &child{cmd: cmd, stdin: stdin, id: -1, exited: make(chan struct{})}
	go w.read(stdout)
	return w, nil
}

func (w *child) Exited() <-chan struct{} { return w.exited }

func (w *child) settle(a answer) {
	if w.pending != nil {
		w.pending <- a
		w.pending = nil
	}
}

func (w *child) fail(code, workerCode string) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.settle(answer{err: &WorkerError{Code: code, WorkerCode: workerCode}})
	w.stop()
}

// stop runs under the lock.
func (w *child) stop() {
	if w.stopping {
		return
	}
	w.stopping = true
	w.settle(answer{err: &WorkerError{Code: "CHAT_REQUEST_UNCERTAIN"}})
	w.stdin.Close()
	go func() {
		for _, step := range []struct {
			after  time.Duration
			signal os.Signal
		}{{3 * time.Second, syscall.SIGTERM}, {2 * time.Second, syscall.SIGKILL}} {
			select {
			case <-w.exited:
				return
			case <-time.After(step.after):
				w.cmd.Process.Signal(step.signal)
			}
		}
	}()
}

func (w *child) read(stdout io.Reader) {
	var buffer []byte
	chunk := make([]byte, 4096)
	for {
		n, err := stdout.Read(chunk)
		w.mu.Lock()
		stopping := w.stopping
		w.mu.Unlock()
		if n > 0 && !stopping {
			buffer = append(buffer, chunk[:n]...)
			newline := bytes.IndexByte(buffer, '\n')
			if len(buffer) > maxFrame || newline >= 0 && newline != len(buffer)-1 {
				w.fail("CHAT_PROTOCOL_INVALID", "")
			} else if newline >= 0 {
				w.take(buffer)
				buffer = nil
			}
		}
		if err != nil {
			break
		}
	}
	w.cmd.Wait()
	w.fail("CHAT_REQUEST_UNCERTAIN", "")
	close(w.exited)
}

func (w *child) take(line []byte) {
	var frame struct {
		ID     *int   `json:"id"`
		Result object `json:"result"`
		Error  *struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	bad := json.Unmarshal(line, &frame) != nil
	w.mu.Lock()
	bad = bad || w.pending == nil || frame.ID == nil || *frame.ID != w.id || frame.Error == nil && frame.Result == nil
	if !bad && frame.Error == nil {
		w.settle(answer{result: frame.Result})
		w.mu.Unlock()
		return
	}
	w.mu.Unlock()
	if bad {
		w.fail("CHAT_PROTOCOL_INVALID", "")
	} else if safeCodes[frame.Error.Code] {
		w.fail("CHAT_WORKER_REFUSED", frame.Error.Code)
	} else {
		w.fail("CHAT_WORKER_REFUSED", "")
	}
}

func (w *child) Do(ctx context.Context, frame map[string]any) (any, error) {
	op := str(frame["op"])
	out := make(chan answer, 1)
	w.mu.Lock()
	if w.stopping || w.pending != nil {
		code := "CHAT_WORKER_BUSY"
		if w.stopping {
			code = "CHAT_WORKER_CLOSED"
		}
		w.mu.Unlock()
		return nil, &WorkerError{Code: code}
	}
	frame = maps.Clone(frame)
	frame["id"] = w.id + 1
	raw, err := json.Marshal(frame)
	if err != nil || len(raw)+1 > maxFrame {
		w.mu.Unlock()
		return nil, &WorkerError{Code: "CHAT_REQUEST_INVALID"}
	}
	w.id++
	w.pending = out
	cancels := w.cancels && (op == "receipts" || op == "receipts_delivered")
	w.mu.Unlock()

	deadline := time.AfterFunc(requestMS*time.Millisecond, func() { w.fail("REQUEST_UNCERTAIN", "") })
	defer deadline.Stop()
	if _, err := w.stdin.Write(append(raw, '\n')); err != nil {
		w.fail("CHAT_REQUEST_UNCERTAIN", "")
	}
	var cancelled <-chan struct{}
	if cancels {
		cancelled = ctx.Done()
	}
	var again <-chan time.Time
	for {
		select {
		case a := <-out:
			if a.err != nil {
				return nil, a.err
			}
			if op == "join" {
				w.mu.Lock()
				w.cancels = hasCapability(a.result, "receipts-cancel")
				w.mu.Unlock()
			}
			return a.result, nil
		case <-cancelled:
			cancelled = nil
			ticker := time.NewTicker(5 * time.Millisecond) // the worker drops a signal that comes between two requests
			defer ticker.Stop()
			again = ticker.C
			w.cmd.Process.Signal(syscall.SIGUSR1)
		case <-again:
			w.cmd.Process.Signal(syscall.SIGUSR1)
		}
	}
}

func (w *child) Close(ctx context.Context) error {
	w.mu.Lock()
	w.stop()
	w.mu.Unlock()
	select {
	case <-w.exited:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}
