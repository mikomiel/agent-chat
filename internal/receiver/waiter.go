package receiver

import (
	"math"
	"time"
)

// This file is the wake of an idle session, in integrations/claude-code/lib/receiver.js. The hook of a stopped turn stays
// connected, and a message that comes is its output, which starts a turn.

const (
	wakePollEvery = 2 * time.Second

	// The receiver counts a hold as over this much early, in milliseconds: an older hook does not say when its time began. Too
	// early only leaves a batch to a later hook; too late writes to a hook that has left.
	waitSafetyMS = 1_000
)

// waiter is the hook of an idle session that waits for a message.
type waiter struct {
	link       *link
	ends       float64 // when the hook leaves, in milliseconds of the monotonic clock; +Inf when it did not say
	poll       *timer
	delivering bool
	replaced   bool // during a delivery: it gets nothing more, and is told when the delivery ends
}

// dropWaiter is receiver.js:284-288.
func (r *receiver) dropWaiter() {
	r.waiter.poll.stop()
	r.waiter = nil
}

// dismiss (receiver.js:290) answers a waiter and lets it go. The reply is written with the lock: it is a few bytes, and there
// is room for them.
func dismiss(w *waiter, reply statusReply) {
	if w.link.send(reply) == nil { // otherwise the hook has left
		w.link.close()
	}
}

// cancelWaiter (receiver.js:294-299) leaves a waiter alone that a delivery writes to.
func (r *receiver) cancelWaiter(reply statusReply) {
	if w := r.waiter; w != nil && !w.delivering {
		r.dropWaiter()
		dismiss(w, reply)
	}
}

// leaveWaiter (receiver.js:303-307) is for a new waiter, or a session that goes on in another process. The place is free at
// once, also during a delivery.
func (r *receiver) leaveWaiter() {
	if w := r.waiter; w != nil && w.delivering {
		w.replaced = true
		r.dropWaiter()
		return
	}
	r.cancelWaiter(statusReply{Cancelled: true})
}

// wakePoll (receiver.js:492-502) looks for a message for the waiter.
func (r *receiver) wakePoll() {
	w := r.waiter
	if w == nil {
		return
	}
	d := r.deliver(consumer{link: w.link, waiter: w})
	if d == nil {
		return
	}
	r.spawn(func() {
		r.wait(d.ended)
		if w.replaced && !d.replied {
			dismiss(w, statusReply{Cancelled: true})
		}
		if r.waiter == w {
			switch {
			case d.replied:
				r.dropWaiter()
			case r.failure != "":
				// Chat was turned off during the delivery, so disable left the waiter alone. In the JavaScript the delivery of a
				// worker that ends is always over before that.
				r.cancelWaiter(statusReply{Disabled: true})
			}
		}
		r.report(false)
	})
}

// onWait is receiver.js:704-728. The hook stays connected until it gets a message, is cancelled or leaves.
//
// A resumed session is idle, but no hook of its process says so: the first Stop comes only after a turn. So a resume counts as
// idle, unless it names Plan Mode.
func (r *receiver) onWait(q hookRequest, l *link) {
	if r.failure != "" {
		r.send(l, statusReply{Disabled: true})
		return
	}
	if hasClosed(l) {
		return
	}
	if q.resume {
		r.active = r.host.mono()
		r.native = nativeIdle
		if q.permissionMode == "plan" {
			r.native = nativePlan
		}
		r.stopped = false
	}
	r.leaveWaiter()
	w := &waiter{link: l, ends: math.Inf(1)}
	if q.hold > 0 {
		w.ends = r.monoMS() + q.hold - waitSafetyMS
		if q.startedAt != nil { // the frame can be handled late
			if late := r.host.since() - *q.startedAt; late > 0 {
				w.ends -= late
			}
		}
	}
	w.poll = r.every(wakePollEvery, r.wakePoll)
	r.waiter = w
	if q.resume {
		r.report(false)
	} else {
		r.reportPassive()
	}
	r.wait(l.closed)
	if r.waiter == w {
		r.dropWaiter()
		r.reportPassive()
	}
}
