// The worker as a process: newline-delimited JSON on stdin and stdout, in place of
// "python -I -m agent_chat.instance_worker". Arguments are ignored.
package main

import (
	"bufio"
	"context"
	"errors"
	"io"
	"os"
	"os/signal"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/mikomiel/agent-chat/prototypes/go-session/worker"
)

var (
	errStopped = errors.New("stopped")
	errFrame   = errors.New("invalid frame")
)

// cancels is what SIGUSR1 does now. It ends the receipts request that runs. After the answer of one, and until the
// next frame is taken, it may be late for that request and is dropped. Anywhere else it is remembered once.
type cancels struct {
	sync.Mutex
	running  context.CancelCauseFunc
	answered bool
	latched  bool
}

func (c *cancels) signal() {
	c.Lock()
	defer c.Unlock()
	if c.running != nil {
		c.running(worker.ErrCancelled)
	} else if !c.answered {
		c.latched = true
	}
}

// begin takes a new frame. Only a receipts request can be cancelled; any other forgets a remembered signal.
func (c *cancels) begin(parent context.Context, receipts bool) (context.Context, func()) {
	c.Lock()
	defer c.Unlock()
	ctx, cancel := context.WithCancelCause(parent)
	if receipts {
		c.running = cancel
		if c.latched {
			cancel(worker.ErrCancelled)
		}
	}
	c.latched, c.answered = false, false
	return ctx, func() {
		c.Lock()
		defer c.Unlock()
		c.running, c.answered = nil, receipts
		cancel(nil)
	}
}

type line struct {
	data []byte
	err  error
}

// read passes lines on and reads one ahead, so that it sees the parent close its end during a request.
func read(lines chan<- line, closed *atomic.Bool) {
	input := bufio.NewReader(os.Stdin)
	for {
		var data []byte
		for {
			part, err := input.ReadSlice('\n')
			data = append(data, part...)
			if err == bufio.ErrBufferFull && len(data) <= worker.MaxFrame {
				continue
			}
			if err != nil || len(data) > worker.MaxFrame {
				closed.Store(err == io.EOF)
				if err != io.EOF || len(data) > 0 {
					err = errFrame
				}
				lines <- line{err: err}
				return
			}
			break
		}
		lines <- line{data: data}
	}
}

// write cannot outlast ctx: a parent that no longer reads leaves the write behind, and the process exits over it.
func write(ctx context.Context, data []byte) error {
	done := make(chan error, 1)
	go func() {
		_, err := os.Stdout.Write(data)
		done <- err
	}()
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

func main() { os.Exit(run()) }

func run() int {
	signal.Ignore(syscall.SIGPIPE) // a closed stdout is an error to handle, not a death that skips the end request
	signals := make(chan os.Signal, 16)
	signal.Notify(signals, syscall.SIGUSR1, syscall.SIGTERM, syscall.SIGINT)
	var cancel cancels
	stopped, stop := context.WithCancelCause(context.Background())
	closing, abort := context.WithCancel(context.Background()) // a second SIGTERM ends the end request too
	go func() {
		for number := range signals {
			if number == syscall.SIGUSR1 {
				cancel.signal()
			} else if stopped.Err() == nil {
				stop(errStopped)
			} else {
				abort()
			}
		}
	}()
	var parentLeft atomic.Bool
	lines := make(chan line)
	go read(lines, &parentLeft)

	session := &worker.Worker{Abandoned: parentLeft.Load}
	sequence, err := serve(stopped, session, lines, &cancel)
	code := 0
	if err != nil {
		code = 1
		var known *worker.Error
		reason := "REQUEST_UNCERTAIN" // a timeout or the loss of the parent does not prove that a mutation failed
		if errors.As(err, &known) {
			reason = known.Code
		} else if errors.Is(err, errFrame) {
			reason = "INVALID_REQUEST"
		}
		// Fixed codes only.
		if data, err := session.Encode(map[string]any{"id": sequence, "error": map[string]any{"code": reason}}); err == nil {
			ctx, release := context.WithTimeout(context.Background(), time.Second)
			write(ctx, data)
			release()
		}
	}
	if session.Close(closing) != nil {
		code = 1 // the server lease remains the fallback
	}
	return code
}

func serve(stopped context.Context, session *worker.Worker, lines <-chan line, cancel *cancels) (int, error) {
	wait := worker.RequestTime // the whole join, its frame included
	for sequence := 0; ; sequence++ {
		limit, release := context.WithTimeout(stopped, wait)
		var next line
		select {
		case next = <-lines:
		case <-limit.Done():
			release()
			return sequence, limit.Err()
		}
		parent := limit
		if sequence > 0 { // Do sets its own limit, and must tell that one from a stop
			release()
			limit, release = context.WithTimeout(stopped, worker.RequestTime)
			parent = stopped
		}
		wait = worker.IdleTime
		done, err := answer(parent, limit, session, sequence, next, cancel)
		release()
		if done || err != nil {
			return sequence, err
		}
	}
}

func answer(
	parent, limit context.Context, session *worker.Worker, sequence int, next line, cancel *cancels,
) (done bool, err error) {
	if next.err == io.EOF {
		return true, nil
	}
	if next.err != nil {
		return false, next.err
	}
	frame, err := worker.Decode(next.data)
	if err != nil {
		return false, errFrame
	}
	if id, ok := worker.Integer(frame["id"]); !ok || id != int64(sequence) {
		return false, errFrame
	}
	operation, _ := frame["op"].(string)
	ctx, finish := cancel.begin(parent, operation == "receipts" || operation == "receipts_delivered")
	result, err := session.Do(ctx, frame)
	finish()
	if err != nil {
		return false, err
	}
	data, err := session.Encode(map[string]any{"id": sequence, "result": result})
	if err != nil {
		return false, err
	}
	return operation == "end", write(limit, data)
}
