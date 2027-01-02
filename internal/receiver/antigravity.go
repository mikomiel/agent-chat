package receiver

import "github.com/mikomiel/sessionyard/internal/local"

// This file is what the receiver of integrations/antigravity/lib/receiver.js does in another way than the one of Claude Code:
// its two operations, and its checks of the owner and of the idle time. The line numbers in this file are of that source.
//
// Antigravity has no channel that only the user sees, so no reply here has a message. It also has no sender receipts.

// dispatchAntigravity is receiver.js:447-469.
func (r *receiver) dispatchAntigravity(q hookRequest, l *link) {
	if r.closed {
		r.send(l, statusReply{Disabled: true})
		return
	}
	turn := q.op == "turn"
	if !turn && q.op != "stop" {
		r.send(l, statusReply{Error: "bad_op"})
		return
	}
	owned := q.owner == r.owner
	// A turn moves the watch only when the followed process is gone: a conversation that was resumed in a new process.
	moves := turn && !r.ownerRunning()
	differs := r.otherSetup(q)
	if differs && !moves && !owned { // the messages of this setup are not for that process
		r.send(l, contextReply{})
		return
	}
	if !turn {
		if q.owner.kind != hintAbsent && !owned && r.ownerRunning() {
			r.send(l, statusReply{OK: true})
			return
		}
		r.onAntigravityStop(q, l)
		return
	}
	// The server settles a claim of an ended instance as uncertain, so a delivery that runs ends first, and a later turn ends the
	// receiver. Chat that is off is off for one Antigravity process, so a new one gets a new receiver.
	if (differs || moves && r.failure != "") && !r.delivering {
		r.shutdown(func() { r.send(l, statusReply{Retired: true}) })
		r.wait(r.exited)
		return
	}
	if moves {
		r.adoptOwner(q.owner)
	}
	if differs {
		r.send(l, contextReply{})
		return
	}
	r.onAntigravityTurn(q, l)
}

// onAntigravityTurn is receiver.js:380-401.
func (r *receiver) onAntigravityTurn(q hookRequest, l *link) {
	r.active = r.host.mono()
	r.native = nativeBusy
	if q.plan {
		r.native = nativePlan
	}
	r.stopped = false
	leaves := inMS(r.active + q.patience)
	// Only the hook that started this receiver waits for the join. It gets the binding alone and at once.
	joinWait := min(q.wait, q.patience)
	if joinWait > 0 {
		r.within(r.attempted, joinWait)
	}
	if r.failure != "" {
		r.send(l, statusReply{Disabled: true})
		return
	}
	busy := r.inflight > 0 || joinWait > 0 // then the next hook asks for messages
	reported := r.report(true)
	if !busy {
		r.wait(reported)
		if d := r.deliver(consumer{link: l, leaves: leaves}); d != nil {
			r.wait(d.ended)
			if d.replied {
				return
			}
		}
	}
	// The report and the delivery can each end the binding that this turn began with, so it is read only now.
	if a := r.announcement(false, r.shown); a != nil {
		r.announce(l, a, "")
		return
	}
	r.send(l, contextReply{})
}

// onAntigravityStop is receiver.js:404-419. Plan Mode stays until a turn says otherwise.
func (r *receiver) onAntigravityStop(q hookRequest, l *link) {
	r.active = r.host.mono()
	if r.native != nativePlan {
		r.native = nativeIdle
	}
	r.stopped = r.stopped || q.stopped
	r.within(r.report(true), reportWait)
	if r.wake.place != nil && r.wake.place.listener != nil && consumeExpired(r.wake.place.listener.path) {
		r.wake.asked, r.wake.expired = true, true
	}
	// The waiter of an earlier receiver connects within this time. A request before that would leave the session with two.
	if early := r.wake.opened + reconnectTime - r.host.mono(); early > 0 && r.wakeRequest() != "" {
		r.within(nil, early)
	}
	arm := r.wakeRequest()
	if arm == "" {
		if r.wake.expired {
			r.wake.asked, r.wake.expired = false, false
		}
		r.send(l, statusReply{OK: true})
		return
	}
	r.wake.asked, r.wake.expired = true, false
	if !r.send(l, statusReply{OK: true, Arm: arm}) || r.receipt(l, refusalWait) == "refused" {
		r.wake.asked = false
	} else {
		r.wake.place.armed()
	}
}

// watchAntigravity (receiver.js:483) ends the receiver of a gone owner, of a conversation that nobody uses, and of chat that
// is off. Antigravity reports no end of a session. A delivery that runs ends first, because a second process can wait for it.
func (r *receiver) watchAntigravity() {
	if !r.ownerRunning() && !r.delivering || r.inflight == 0 && r.unused() || r.latched() {
		r.shutdown(nil)
		return
	}
	// The heartbeat has the same period, and Linux lets two timers that are close fire together, in any order. In the JavaScript
	// this check then comes first. Here a heartbeat that came first would put the end off by a period, again and again. So the
	// check runs again when what is open has ended. What waits behind it then is not looked at: a hook would have set active.
	if r.inflight > 0 {
		r.lane(func() error {
			if r.unused() {
				r.shutdown(nil)
			}
			return nil
		})
	}
}

// unused (receiver.js:476) reports that the conversation gives its place on the server back, also without a join. A join that
// can have registered keeps the receiver, because only the next join can take that place. A receiver that turned chat off ends
// through latched alone, or the next one would forget that. The caller makes sure that no request runs.
func (r *receiver) unused() bool {
	return r.idleRelease > 0 && r.failure == "" && !r.connecting && !r.uncertainJoin &&
		r.host.mono()-r.active >= r.idleRelease
}

// latched (receiver.js:478) writes the record of a chat that is off. It is there before the socket goes, so no hook finds
// neither. Without a record the receiver stays and tries again.
func (r *receiver) latched() (kept bool) {
	if r.failure == "" || r.inflight > 0 || r.connecting {
		return false
	}
	r.host.watch(func() { kept = r.host.latch(int(r.owner.pid), r.ownerStart) })
	return kept
}

// antigravity says which receiver this is.
func (r *receiver) antigravity() bool { return r.pkg == local.Antigravity }
