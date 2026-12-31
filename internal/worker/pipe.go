package worker

import (
	"bufio"
	"cmp"
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"io"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"
	"unicode/utf16"
)

const (
	maxFrame  = 128 << 10 // with its newline
	idleTime  = 90 * time.Second
	errorTime = time.Second // for the last frame of a worker that failed

	cancelSignal = syscall.SIGUSR1
	markSignal   = syscall.SIGUSR2
	markTime     = 100 * time.Millisecond
)

// Run serves one parent on stdin and stdout, as `python -I -m agent_chat.instance_worker` does, and returns the exit
// code. It writes nothing else.
func Run() int {
	signal.Ignore(syscall.SIGPIPE) // a write to a parent that left is an error, and must not skip the end request
	// A parent that leaves closes the pipe or sends SIGTERM. SIGINT ends the worker too, but says nothing about the parent.
	terminated, release := signal.NotifyContext(context.Background(), syscall.SIGTERM)
	defer release()
	stop, release := signal.NotifyContext(terminated, syscall.SIGINT)
	defer release()
	left := func() bool { return terminated.Err() != nil || parentLeft() }
	w := &worker{parentLeft: left, cancels: cancels{marked: make(chan struct{}, 1)}}
	signals := make(chan os.Signal, 16)
	signal.Notify(signals, cancelSignal, markSignal)
	go w.cancels.count(signals) // until the process exits

	sequence, err := w.serve(stop, bufio.NewReaderSize(os.Stdin, maxFrame), os.Stdout)
	code := 0
	if err != nil {
		code = 1
		// Only fixed codes, so nothing to redact. A parent that does not take the frame changes nothing here.
		ctx, cancel := context.WithTimeout(context.Background(), errorTime)
		defer cancel()
		_ = write(ctx, os.Stdout, object{"id": sequence, "error": object{"code": string(codeOf(err))}})
	}
	if w.joined && !w.ended {
		ctx, cancel := context.WithTimeout(context.Background(), requestTime)
		defer cancel()
		rest := requestTime
		if stop.Err() != nil {
			rest = closeTime - termTime
		}
		// The first signal has ended the request that ran. A later one ends this one, except after a settlement: the parent that
		// left sends its SIGTERM then, and it must not cost the end.
		if !w.abandoned() {
			ctx, cancel = signal.NotifyContext(ctx, syscall.SIGTERM, syscall.SIGINT)
			defer cancel()
		}
		if err := w.leave(ctx, rest); err != nil {
			code = 1 // the lease of the server ends the instance
		}
	}
	return code
}

// serve answers frames until the parent closes its end, an `end` succeeds or something fails. The number is that of the
// last frame. Each frame has its own time limit, which also covers the reply.
func (w *worker) serve(stop context.Context, input *bufio.Reader, output io.Writer) (int, error) {
	alarm := time.Now().Add(requestTime) // the join has one limit, with its frame
	for sequence := 0; ; sequence++ {
		if sequence > 0 {
			alarm = time.Now().Add(idleTime)
		}
		frame, err := next(stop, alarm, input)
		if err == io.EOF {
			return sequence, nil
		}
		if err != nil {
			return sequence, err
		}
		if sequence > 0 {
			alarm = time.Now().Add(requestTime)
		}
		if id, ok := wholeNumber(frame["id"]); !ok || id != int64(sequence) {
			return sequence, codeError("INVALID_REQUEST")
		}
		w.cancels.begin(frame["op"] == "receipts" || frame["op"] == "receipts_delivered")
		reply, err := w.answer(stop, alarm, frame)
		if w.unshown != "" && w.parentLeft() {
			return sequence, cmp.Or(err, stop.Err()) // without the answer, which would permit to show the messages
		}
		if err != nil {
			return sequence, err // leave looks for the parent once more
		}
		operation, _ := frame["op"].(string)
		w.delivered(operation)
		// An outage that used the whole limit is still answered.
		if least := time.Now().Add(errorTime); alarm.Before(least) {
			alarm = least
		}
		if err := writeBy(stop, alarm, output, reply); err != nil {
			return sequence, err
		}
		if sequence == 0 {
			sweepRecords(w.directory, w.bootID)
		}
		if w.ended {
			return sequence, nil
		}
		if err := stop.Err(); err != nil {
			return sequence, err
		}
	}
}

// next reads one frame. The parent sends one only after the reply to the one before.
func next(stop context.Context, alarm time.Time, input *bufio.Reader) (object, error) {
	ctx, cancel := context.WithDeadline(stop, alarm)
	defer cancel()
	type read struct {
		frame object
		err   error
	}
	done := make(chan read, 1)
	go func() { // a read of stdin cannot be cancelled; when ctx ends first, the worker exits over it
		frame, err := readFrame(input)
		done <- read{frame, err}
	}()
	select {
	case r := <-done:
		return r.frame, r.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// readFrame returns io.EOF only for a parent that closed its end between two frames.
func readFrame(input *bufio.Reader) (object, error) {
	line, err := input.ReadSlice('\n') // the size of the buffer is the limit
	switch {
	case err == io.EOF && len(line) == 0:
		return nil, io.EOF
	case err == io.EOF || err == bufio.ErrBufferFull:
		return nil, codeError("INVALID_REQUEST")
	case err != nil:
		return nil, err
	}
	frame, err := decodeObject(line)
	if err != nil {
		return nil, codeError("INVALID_REQUEST")
	}
	return frame, nil
}

// answer runs the operation of one frame and returns the reply without the credentials.
func (w *worker) answer(stop context.Context, alarm time.Time, frame object) (object, error) {
	ctx, cancel := context.WithDeadline(stop, alarm)
	defer cancel()
	operation, _ := frame["op"].(string)
	w.arrived(operation)
	var result object
	var err error
	switch {
	case !w.joined:
		result, err = w.join(ctx, frame)
	case operation == "end" && has(frame, []string{"id", "op"}):
		result, err = w.end(stop)
	default:
		result, err = w.run(ctx, frame)
	}
	if err != nil {
		return nil, err
	}
	reply, ok := w.redactor.redact(object{"id": frame["id"], "result": result}).(object)
	if !ok {
		return nil, codeError("INVALID_RESPONSE")
	}
	return reply, nil
}

// codeOf is what a parent sees of a failure that ended the worker. A time limit or the loss of the parent does not prove
// that a request failed.
func codeOf(err error) codeError {
	if code, ok := errors.AsType[codeError](err); ok {
		return code
	}
	return "REQUEST_UNCERTAIN"
}

func writeBy(stop context.Context, alarm time.Time, output io.Writer, frame object) error {
	ctx, cancel := context.WithDeadline(stop, alarm)
	defer cancel()
	return write(ctx, output, frame)
}

// write sends one frame. The end of ctx leaves a write to a parent that does not read behind, and the worker exits
// over it.
func write(ctx context.Context, output io.Writer, frame object) error {
	line, err := encode(frame)
	if err != nil {
		return err
	}
	done := make(chan error, 1)
	go func() {
		_, err := output.Write(line)
		done <- err
	}()
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		return ctx.Err()
	}
}

// encode renders a line of ASCII with the spaces of Python's json.dumps, so that the limit of a frame, and the share of
// it that boundBody gives a body, count the same bytes.
func encode(frame object) ([]byte, error) {
	text, err := json.Marshal(frame, jsontext.SpaceAfterColon(true), jsontext.SpaceAfterComma(true))
	if err != nil {
		return nil, codeError("INVALID_RESPONSE")
	}
	line := make([]byte, 0, len(text)+1)
	escape := func(unit rune) {
		const digits = "0123456789abcdef"
		line = append(line, '\\', 'u', digits[unit>>12], digits[unit>>8&15], digits[unit>>4&15], digits[unit&15])
	}
	for _, char := range string(text) { // only a string can hold a character that is not ASCII
		switch {
		case char > 0xFFFF:
			high, low := utf16.EncodeRune(char)
			escape(high)
			escape(low)
		case char > '~':
			escape(char)
		default:
			line = append(line, byte(char))
		}
	}
	if len(line) >= maxFrame {
		return nil, codeError("INVALID_RESPONSE")
	}
	return append(line, '\n'), nil
}

// parentLeft reports that the parent closed its end during a request. It sends nothing before the reply, so a stdin that
// can be read now is at its end.
func parentLeft() bool {
	for {
		var set syscall.FdSet
		set.Bits[0] = 1 // stdin
		if err := selectNow(&set); err != syscall.EINTR {
			return err != nil || set.Bits[0] != 0
		}
	}
}

// cancels is what SIGUSR1 does now. The signal ends the receipts request that runs. After the answer to one, and until
// the next frame is read, it may be late for that request, so it is dropped. At any other time it is remembered once: a
// receipts request that comes next is refused without a request, and any other request forgets it.
//
// The runtime hands a signal over on another goroutine, so a late one could reach the state after the next frame. begin
// prevents that. A parent sends a late signal before it writes the next frame, so the kernel has that signal when the
// frame is read. Only then begin sends markSignal to this process, and it waits until count has seen it. The kernel and
// the runtime both deliver the lower of two pending signals first, and SIGUSR1 is lower. So the late signal is counted
// before the frame changes the state.
//
// What is left is a thread that the kernel stops after it took SIGUSR1 and before the runtime noted it, while another
// thread handles the mark, or a mark that takes longer than markTime. The next receipts request is then refused as
// CLI_INTERRUPTED, and the parent asks again at its next poll. No other request can end on this signal.
type cancels struct {
	marked chan struct{} // nil: nothing sends signals

	mu       sync.Mutex
	running  context.CancelFunc // of the receipts request that runs
	answered bool
	latched  bool
}

func (c *cancels) count(signals <-chan os.Signal) {
	for number := range signals {
		if number == cancelSignal {
			c.signal()
			continue
		}
		select {
		case c.marked <- struct{}{}:
		default: // a mark that nobody waits for
		}
	}
}

func (c *cancels) signal() {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.answered {
		return
	}
	c.latched = true
	if c.running != nil {
		c.running()
	}
}

// begin is called for each frame, before anything else happens for it.
func (c *cancels) begin(receipts bool) {
	if c.marked != nil && syscall.Kill(os.Getpid(), markSignal) == nil {
		select {
		case <-c.marked:
		case <-time.After(markTime): // for example when the parent started this process with the signal blocked
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.answered = false
	c.latched = c.latched && receipts
}

// open starts a receipts request, unless a signal came for it before.
func (c *cancels) open(cancel context.CancelFunc) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.running = cancel
	return !c.latched
}

// close ends it, and reports whether a signal came for it.
func (c *cancels) close() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	cancelled := c.latched
	c.running, c.answered, c.latched = nil, true, false
	return cancelled
}
