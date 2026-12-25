package receiver

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/mikomiel/agent-chat/prototypes/go-session/worker"
)

// inProcess is package worker without a process of its own. Frames and answers still go through JSON: so the worker
// gets the types that its checks expect, and every answer is redacted and bounded as on the pipe of a child.
type inProcess struct {
	worker  *worker.Worker
	closing chan struct{} // what the end of stdin is for a child
	close   func()
	base    context.Context // its end is what SIGTERM is for a child
	stop    context.CancelFunc
}

// InProcess needs no interpreter: the "python" of the config is then only text of the binding.
func InProcess(*Config) (Worker, error) {
	w := &inProcess{closing: make(chan struct{})}
	w.close = sync.OnceFunc(func() { close(w.closing) })
	w.base, w.stop = context.WithCancel(context.Background())
	w.worker = &worker.Worker{Abandoned: w.closed}
	return w, nil
}

func (w *inProcess) closed() bool {
	select {
	case <-w.closing:
		return true
	default:
		return false
	}
}

func (w *inProcess) Do(ctx context.Context, frame map[string]any) (any, error) {
	if w.closed() {
		return nil, &WorkerError{Code: "CHAT_WORKER_CLOSED"}
	}
	raw, err := json.Marshal(frame)
	if err != nil || len(raw)+1 > maxFrame {
		return nil, &WorkerError{Code: "CHAT_REQUEST_INVALID"}
	}
	decoded, err := worker.Decode(raw)
	if err != nil {
		return nil, &WorkerError{Code: "CHAT_REQUEST_INVALID"}
	}
	running, cancel := context.WithCancelCause(w.base)
	if op := frame["op"]; op == "receipts" || op == "receipts_delivered" {
		defer context.AfterFunc(ctx, func() { cancel(worker.ErrCancelled) })()
	}
	out := make(chan answer, 1)
	go func() {
		defer cancel(nil)
		out <- w.run(running, decoded)
	}()
	select {
	case a := <-out:
		if a.err != nil {
			return nil, a.err
		}
		return a.result, nil
	case <-w.closing:
		return nil, &WorkerError{Code: "CHAT_REQUEST_UNCERTAIN"}
	}
}

func (w *inProcess) run(ctx context.Context, frame map[string]any) answer {
	result, err := w.worker.Do(ctx, frame)
	var line []byte
	if err == nil {
		line, err = w.worker.Encode(object{"result": result})
	}
	if err != nil {
		failed := &WorkerError{Code: "CHAT_WORKER_REFUSED"}
		var known *worker.Error
		if errors.As(err, &known) && safeCodes[known.Code] {
			failed.WorkerCode = known.Code
		}
		return answer{err: failed}
	}
	var reply struct {
		Result object `json:"result"`
	}
	if json.Unmarshal(line, &reply) != nil || reply.Result == nil {
		return answer{err: &WorkerError{Code: "CHAT_PROTOCOL_INVALID"}}
	}
	return answer{result: reply.Result}
}

// Close lets a running operation finish for 3 s, as for a child, and then ends the instance.
func (w *inProcess) Close(ctx context.Context) error {
	w.close()
	timer := time.AfterFunc(3*time.Second, w.stop)
	defer w.stop()
	defer timer.Stop()
	return w.worker.Close(ctx)
}
