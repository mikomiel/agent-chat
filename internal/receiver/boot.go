package receiver

import (
	"os"
	"path/filepath"
	"slices"
	"uuid"
)

// This file is integrations/shared/boot.js: the boot identifier of each join, and the end of its binding file.
//
// A join whose answer was lost may have registered on the server. Only the same identifier, with the token in its binding
// file, can adopt that registration while its lease runs. So a join that ended without a certain answer keeps its
// identifier for the next one. Every other identifier is used once.

// keepCodes are the failures of a join that keep its identifier. The last two are certain, but this identifier is not
// registered, and its file serves the retry.
var keepCodes = []string{"REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "BINDING_CONFLICT", "INSTANCE_LIMIT"}

// bootAttempt is one join.
type bootAttempt struct {
	id     string
	kept   bool          // the join is unconfirmed, so the next one repeats the identifier
	open   bool          // its worker has not ended
	closed chan struct{} // closed when its worker has ended and its binding file is gone
}

// boot is used under the lock of the receiver.
type boot struct {
	directory string
	last      *bootAttempt
	watch     func(step func()) // see host
}

func newBoot(directory string) *boot {
	return &boot{directory, &bootAttempt{closed: closedChan()}, func(step func()) { step() }}
}

func (b *boot) file(id string) string { return filepath.Join(b.directory, id+".json") }

// clear (boot.js:23-26) removes the binding file of an attempt whose worker has ended. The worker removes the file itself
// when it ends an instance, but not when its join failed. What stays is left to the sweep of the core.
func (b *boot) clear(attempt *bootAttempt) {
	if attempt.id != "" && !attempt.kept {
		b.watch(func() { os.Remove(b.file(attempt.id)) })
	}
}

// drop (boot.js:29-33) gives a kept identifier up. The channel is closed when the newest worker has ended and its file is gone.
func (b *boot) drop() <-chan struct{} {
	b.last.kept = false
	if !b.last.open { // otherwise ended clears it
		b.clear(b.last)
	}
	return b.last.closed
}

// ready (boot.js:38) is closed when the next join may start: a kept identifier waits for the worker that used it.
func (b *boot) ready() <-chan struct{} {
	if b.last.kept {
		return b.last.closed
	}
	return closedChan()
}

// start (boot.js:41-51) starts a worker with the kept identifier, or with a new one when its binding file is gone: a new
// token under the same identifier would only meet BINDING_CONFLICT. When the worker has ended, call ended.
func (b *boot) start(spawn func(bootID string) (worker, error)) (*bootAttempt, worker, error) {
	id := b.last.id
	repeat := b.last.kept && !b.last.open
	if repeat {
		b.watch(func() {
			_, err := os.Stat(b.file(id))
			repeat = err == nil
		})
	}
	if !repeat {
		id = uuid.NewV4().String()
		b.drop()
	}
	attempt := &bootAttempt{id: id, closed: closedChan()}
	b.last = attempt
	w, err := spawn(id)
	if err != nil {
		return attempt, nil, err
	}
	attempt.open, attempt.closed = true, make(chan struct{})
	return attempt, w, nil
}

// ended (boot.js:48).
func (b *boot) ended(attempt *bootAttempt) {
	attempt.open = false
	b.clear(attempt)
	close(attempt.closed)
}

// failed (boot.js:53) records that the newest join failed. Call it before its worker is stopped.
func (b *boot) failed(code string) { b.last.kept = slices.Contains(keepCodes, code) }

func closedChan() chan struct{} {
	ended := make(chan struct{})
	close(ended)
	return ended
}
