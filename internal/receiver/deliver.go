package receiver

import (
	"encoding/json/jsontext"
	"encoding/json/v2"
	"math"
	"slices"
	"time"
	"uuid"

	"github.com/mikomiel/sessionyard/internal/local"
)

// This file is a delivery (receiver.js:368-490): it claims a batch of messages for one hook, gives the hook the notice and
// tells the server what came of it.
//
// The server counts an attempt from the claim, so each grant is settled once. Without a settlement the end of the instance
// settles it, as uncertain. The server offers a batch again after "failed" or "deferred", and never after "uncertain", so
// "uncertain" is for a write that can have happened and for a reservation that is used up.

const (
	// chatPrefix and maxOutputBytes are integrations/claude-code/lib/channel.js. Claude Code shows no longer output whole.
	chatPrefix     = "SessionYard message(s) delivered by the native adapter.\n"
	maxOutputBytes = 10_000

	// All in milliseconds, as float64, as in reservation.go.
	handoffMS        = 5_000 // the longest wait for the receipt of a notice
	minReservationMS = 500
	claimMarginMS    = 2_500 // what a hook needs, to claim and to answer
	wakeWriteMS      = 1_500 // the status request and the write
	// A waiter that has less left gets no claim. The shortest hold of a hook, 10 s, leaves 7 s at its first poll.
	wakeFloorMS = claimMarginMS + wakeWriteMS
)

// consumer is the hook that a delivery is for: a turn, or the waiter of an idle session.
type consumer struct {
	link     *link
	waiter   *waiter   // nil for a turn
	from     int       // of a turn: the value of shown when it arrived
	deadline time.Time // of a turn, on the wall clock
	leaves   float64   // of a turn of Antigravity: when its hook leaves, in milliseconds of the monotonic clock
}

// delivery is one sequence of requests. replied can be read after ended is closed.
type delivery struct {
	ended   <-chan struct{}
	replied bool // the notice was written, or can have been
}

// settlement is the result of an attempt.
type settlement struct {
	Outcome string  `json:"outcome"`
	Reason  *string `json:"reason"`
}

func inMS(d time.Duration) float64 { return float64(d) / float64(time.Millisecond) }

func (r *receiver) monoMS() float64 { return inMS(r.host.mono()) }

// remaining is how long the hook still waits, in milliseconds: +Inf for a waiter that did not say.
func (r *receiver) remaining(c consumer) float64 {
	if c.waiter != nil {
		return c.waiter.ends - r.monoMS()
	}
	if r.antigravity() {
		return c.leaves - r.monoMS()
	}
	return inMS(wallSince(r.host.wall(), c.deadline))
}

// short (receiver.js:419) says that the hook has too little time left for a claim.
func (r *receiver) short(c consumer) bool {
	if c.waiter != nil {
		return r.remaining(c) < wakeFloorMS
	}
	return r.remaining(c) < claimMarginMS
}

// gone (receiver.js:416) says that the hook has left. The end of a hold can show before the connection closes. A turn hook of
// Antigravity also counts as gone when it has no time left to write and to confirm, so the batch stays offerable.
func (r *receiver) gone(c consumer) bool {
	if r.antigravity() && r.remaining(c) <= minReservationMS {
		return true
	}
	return hasClosed(c.link) || c.waiter != nil && (c.waiter.replaced || r.remaining(c) <= 0)
}

// eligible is receiver.js:368. An idle session is woken, and a turn gets its messages. Every other state gets nothing.
func (r *receiver) eligible(c consumer) bool {
	if c.waiter != nil {
		return r.state() == nativeIdle
	}
	return r.state() == nativeBusy
}

// deliver (receiver.js:408-425) queues a delivery, or returns nil when there can be none now.
func (r *receiver) deliver(c consumer) *delivery {
	if r.live == nil || r.joined == nil || r.closed || r.failure != "" || r.outdated || r.delivering || r.inflight > 0 ||
		!r.eligible(c) || r.short(c) {
		return nil
	}
	d := &delivery{}
	d.ended = r.exclusive(func() (err error) {
		d.replied, err = r.claimFor(c)
		return err
	}, true)
	r.claiming = d.ended
	return d
}

type bodiesField struct {
	Bodies bool `json:"bodies,omitzero"`
}

// readPending asks what is offered. ids is empty when nothing can be used.
func (r *receiver) readPending(bodies bool) (ids []string, sizes map[string]int, retry bool, err error) {
	answer, refused, err := r.ask("pending", bodiesField{bodies})
	if err != nil || r.live == nil || slices.Contains(briefOutage, refused) {
		return nil, nil, false, err
	}
	r.deliveryOff = refused == "DELIVERY_DISABLED"
	if refused != "" {
		return nil, nil, false, nil
	}
	ids, sizes, retry = readCandidates(answer)
	return ids, sizes, retry, nil
}

// claimFor (receiver.js:426-490) is the sequence of a delivery. After an error replied is false, as in the JavaScript.
func (r *receiver) claimFor(c consumer) (replied bool, err error) {
	if r.live == nil || r.closed {
		return false, nil
	}
	r.delivering = true
	if c.waiter != nil {
		c.waiter.delivering = true
	}
	defer func() {
		r.delivering = false
		if c.waiter != nil {
			c.waiter.delivering = false
		}
	}()

	ids, sizes, retry, err := r.readPending(r.noticeBodies)
	if err != nil {
		return false, err
	}
	if len(ids) == 0 || r.gone(c) || r.outdated || !r.eligible(c) {
		return false, nil
	}
	// The lock is kept from here to the claim. Another hook can have confirmed the binding during the pending read, so what is
	// due is known only now. A waiter shows no binding.
	var due *announcement
	if c.waiter == nil {
		due = r.announcement(false, c.from)
	}
	n, err := newNotices(*r.joined, r.python, r.toolRoute)
	if err != nil {
		return false, err
	}
	// What can stand before the notice, best first.
	prefixes := []string{chatPrefix}
	if due != nil {
		prefixes = []string{due.text + "\n\n" + chatPrefix, due.bare + "\n\n" + chatPrefix}
	}
	if r.noticeBodies {
		ids = n.pack(ids, sizes, retry, maxOutputBytes-len(prefixes[0]))
	}
	// A batch that may not fit beside the binding is not claimed, so it uses up no attempt. The binding goes alone, and the
	// next hook has more room.
	if due != nil && !slices.ContainsFunc(prefixes, func(prefix string) bool {
		return n.fits(len(ids), r.noticeBodies, maxOutputBytes-len(prefix))
	}) {
		return false, nil
	}
	if r.short(c) {
		return false, nil
	}

	var read float64                              // the last reading of the suspend-aware clock
	reserved := startReservation(func() float64 { // before the claim, so that its round trip counts
		read = r.host.since()
		return read
	}, r.monoMS)
	answer, refused, err := r.ask("claim", claimFields{
		Key: uuid.NewV4().String(), Messages: ids, bodiesField: bodiesField{r.noticeBodies}, BudgetMS: r.claimBudget(c),
	})
	if err != nil || r.live == nil || refused != "" {
		return false, err
	}
	grant := readObject(answer)
	attempt, named := grant.get("attempt_id").(string)
	if grant.get("dispatch") != true || !named {
		return false, nil
	}
	grantMS, known := grant.get("reservation_ms").(float64)
	if !known {
		grantMS = math.NaN() // no time is left then
	}
	left := func() float64 { return reserved.left(grantMS) }

	result, open, err := r.ready(c, left)
	if err != nil || r.live == nil {
		return false, err
	}
	if open {
		result = settlement{"deferred", new("offline")} // no notice fits
		admittedAt, _ := grant.get("admitted_at").(string)
		messages := readMessages(grant["messages"])
		for _, prefix := range prefixes {
			if notice := n.render(messages, r.noticeBodies, maxOutputBytes-len(prefix), admittedAt); notice != "" {
				result, replied = r.hand(c, prefix+notice, left, &read, due)
				break
			}
		}
	}
	if r.live == nil {
		return replied, nil
	}
	if _, _, err := r.ask("settle", settleFields{attempt, result}); err != nil {
		// The hook reads one reply. With one written, the turn of Antigravity gets no second one.
		return replied && r.antigravity(), err
	}
	return replied, nil
}

type claimFields struct {
	Key      string   `json:"key"`
	Messages []string `json:"messages"`
	bodiesField
	BudgetMS *int64 `json:"budget_ms,omitzero"`
}

type settleFields struct {
	Attempt string     `json:"attempt"`
	Result  settlement `json:"result"`
}

// claimBudget (receiver.js:422 and worker-core.js:43-45) is for how long the hook can use a grant. The worker repeats a claim
// without an answer only in that time. A worker that does not name the field would refuse it. nil sends none.
func (r *receiver) claimBudget(c consumer) *int64 {
	usable := r.remaining(c)
	if c.waiter != nil {
		usable -= wakeWriteMS
	}
	if !slices.Contains(r.joined.Capabilities, "claim-budget") || math.IsInf(usable, 1) {
		return nil
	}
	return new(int64(max(0, usable)))
}

// ready is receiver.js:468-474: the last checks before a notice is made. With open false, the attempt ends with result.
//
// A hook that has left saw nothing, so it asks for no status: a failure of that request would leave the attempt without a
// settlement.
func (r *receiver) ready(c consumer, left func() float64) (result settlement, open bool, err error) {
	if r.gone(c) {
		return hookGone, false, nil
	}
	if left() <= minReservationMS {
		return uncertain, false, nil
	}
	answer, refused, err := r.ask("status", struct{}{})
	if err != nil || r.live == nil {
		return settlement{}, false, err
	}
	muted, known := readObject(answer).get("muted").(bool)
	r.receipts.muteSeen(muted || !known)
	switch {
	case refused != "" || !known:
		return settlement{"deferred", new(nativeUnknown)}, false, nil
	case muted:
		return settlement{"deferred", new("muted")}, false, nil
	case r.antigravity() && r.gone(c):
		return hookGone, false, nil
	case r.antigravity() || left() > minReservationMS: // there hand looks at the state first, and then at what is left
		return settlement{}, true, nil
	case r.gone(c):
		return hookGone, false, nil
	}
	return uncertain, false, nil
}

var (
	uncertain = settlement{"uncertain", new("transport_ambiguous")}
	hookGone  = settlement{"deferred", new("offline")} // before anything was written
)

// hand (receiver.js:376-404) sends the text and waits for the receipt of the hook. "handed" says that the hook wrote the text,
// not that the model has read it. read is the reading of the suspend-aware clock that left made last.
func (r *receiver) hand(c consumer, text string, left func() float64, read *float64, due *announcement) (result settlement, replied bool) {
	if !r.eligible(c) {
		reason := r.state()
		if reason == nativeIdle { // the turn is over
			reason = nativeUnknown
		}
		return settlement{"deferred", &reason}, false
	}
	if r.gone(c) {
		return hookGone, false
	}
	rest, least, limit := left(), 0.0, float64(handoffMS)
	if r.antigravity() {
		least, limit = minReservationMS, min(limit, r.remaining(c))
	}
	if rest <= least {
		return uncertain, false
	}
	// The hook does not write after this time, because the attempt is settled then.
	reply := contextReply{Context: &text, Ack: true, WriteBy: *read + min(limit, rest)}
	receipt := ""
	if r.send(c.link, reply) {
		receipt = r.receipt(c.link, time.Duration(max(0, min(limit, left()))*float64(time.Millisecond)))
	}
	switch receipt {
	case "written":
		if due != nil {
			r.confirm(due)
		}
		if c.waiter != nil && !c.waiter.replaced { // the notice starts a turn
			r.native = nativeBusy
			r.active = r.host.mono()
		}
		return settlement{Outcome: "handed"}, true
	case "refused": // nothing was written
		return settlement{"failed", new("native_unavailable")}, true
	}
	return uncertain, true
}

// readCandidates reads the answer to a pending request. sizes is nil when the answer has none.
func readCandidates(answer jsontext.Value) (ids []string, sizes map[string]int, retry bool) {
	offer := readObject(answer)
	list, _ := offer.get("messages").([]any)
	for _, value := range list {
		if id, ok := value.(string); ok {
			ids = append(ids, id)
		}
	}
	if members, ok := offer.get("sizes").(map[string]any); ok {
		sizes = make(map[string]int, len(members))
		for id, value := range members {
			if size, ok := value.(float64); ok && size >= 0 && size == math.Trunc(size) {
				sizes[id] = int(min(size, noticeBodyBytes)) // a larger body is cut there
			}
		}
	}
	return ids, sizes, offer.get("retry") == true
}

// readMessages returns nil, which renders no notice, when a field has a wrong type.
func readMessages(raw jsontext.Value) []message {
	var messages []message
	if json.Unmarshal(raw, &messages, local.LikeNode) != nil {
		return nil
	}
	return messages
}
