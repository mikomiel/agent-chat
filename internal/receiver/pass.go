package receiver

import (
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"slices"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// This file is the sender receipts of integrations/claude-code/lib/receiver.js. receipts.go has their rules.
//
// A receipts pass has a turn in the queue, but it gives way: it is not counted, so no hook skips a claim because of it, and a
// sequence that comes behind its request cancels that request.

const refreshEvery = 2 * time.Second

// receiptNotice is a notice that waits for a hook.
type receiptNotice struct {
	text string
	ids  []string
	at   time.Time // when its request was made, on the wall clock
}

// receiptsPass (receiver.js:576-598) queues a pass, if there is something to ask. It sends one request: the mark that waits,
// or else the poll. force is for the mark right after a confirmation, which does not wait until a poll is due.
func (r *receiver) receiptsPass(force bool) {
	if r.passing {
		r.markAfter = r.markAfter || force
		return
	}
	if r.joined == nil || !slices.Contains(r.joined.Capabilities, receiptsCancel) || !force && !r.receipts.due(r.host.wall()) {
		return
	}
	poll := !force && r.pollable()
	if !poll && len(r.receipts.toMark()) == 0 {
		return
	}
	r.passing = true
	r.lane(func() error {
		err := r.pass(poll, force)
		// A failure of the worker ends it, as after each request. Any other fault is held: it never turns chat off.
		if failure, ok := errors.AsType[*workerError](err); ok && failure.code != "CHAT_REQUEST_INVALID" {
			r.handleFailure(err)
		}
		r.passing = false
		if r.markAfter {
			r.markAfter = false
			r.receiptsPass(true)
		}
		return nil
	})
}

// pollable says that a turn runs which can show a notice.
func (r *receiver) pollable() bool { return !r.handing && r.state() == nativeBusy }

func (r *receiver) pass(poll, force bool) error {
	if r.joined == nil { // the worker was stopped meanwhile
		return nil
	}
	// A notice can have been confirmed while the pass waited.
	if ids := r.receipts.toMark(); len(ids) > 0 {
		return r.markReceipts(ids, !force)
	}
	if poll && r.pollable() {
		return r.pollReceipts()
	}
	return nil
}

// markReceipts (receiver.js:540-545) tells the server which receipts were shown. The ids stay for the next pass, unless the
// answer says that it took them.
func (r *receiver) markReceipts(ids []string, paced bool) error {
	answer, err := r.askReceipts("receipts_delivered", struct {
		Receipts []string `json:"receipts"`
	}{ids}, paced)
	if err != nil {
		return err
	}
	fields := readObject(answer)
	if _, refused := fields["refused"]; !refused && fields["delivered"].Kind() == '[' {
		r.receipts.marked(ids)
	}
	return nil
}

// pollReceipts (receiver.js:549-563) stages a notice for the next hook, in place of one that still waits. An answer without a
// mute flag is a refusal and changes nothing.
func (r *receiver) pollReceipts() error {
	askedAt := r.host.wall() // before the request, so that an answer which is read after a suspend is not taken for a new one
	answer, err := r.askReceipts("receipts", struct{}{}, true)
	if err != nil {
		return err
	}
	fields := readObject(answer)
	if _, answered := fields["muted"]; !answered {
		return nil
	}
	muted, known := fields.get("muted").(bool)
	muted = muted || !known
	r.receipts.muteSeen(muted)
	if r.joined == nil || !r.pollable() { // the worker was stopped, the turn is over, or a hook writes a notice
		return nil
	}
	r.releaseReceipts()
	if text, ids := renderReceiptNotice(r.receipts.offer(muted, readReceipts(fields["receipts"])), maxOutputBytes); text != "" {
		r.staged = &receiptNotice{text, ids, askedAt}
		r.receipts.issue(ids)
	}
	return nil
}

// askReceipts (receiver.js:529-536) is ask for a receipts request. It sends nothing when a counted sequence waits. paced is for
// a request that the time to the next poll counts from.
func (r *receiver) askReceipts(operation string, fields any, paced bool) (jsontext.Value, error) {
	if r.inflight > 0 {
		return jsontext.Value(`{"refused":"CLI_INTERRUPTED"}`), nil
	}
	if paced {
		r.receipts.polled(r.host.wall())
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	r.cancelReceipts = cancel
	w := r.live
	r.mu.Unlock()
	answer, err := w.receipts(ctx, operation, fields)
	r.mu.Lock()
	r.cancelReceipts = nil
	return answer, err
}

// refreshReceipts (receiver.js:601) keeps a notice that waits recent, because no hook runs during a long step.
func (r *receiver) refreshReceipts() {
	if r.staged != nil {
		r.receiptsPass(false)
	}
}

// receiptsReply (receiver.js:608-627) answers a hook that has nothing else to carry, with the notice if one waits. A notice
// that is not confirmed is not marked, so the feed offers its rows again. One waits only while its worker serves: stopLive
// drops it.
func (r *receiver) receiptsReply(l *link, message string) {
	if notice := r.staged; notice != nil && r.state() == nativeBusy {
		if r.receipts.showable(notice.at, r.host.wall()) {
			r.handReceipts(l, notice, message)
			return
		}
		r.releaseReceipts()
	}
	r.send(l, contextReply{Message: message})
}

func (r *receiver) handReceipts(l *link, notice *receiptNotice, message string) {
	r.staged = nil
	r.handing = true
	written := r.send(l, contextReply{Context: &notice.text, Ack: true, Message: message}) &&
		r.receipt(l, handoffMS*time.Millisecond) == "written"
	r.handing = false
	if !written {
		r.receipts.release(notice.ids)
		return
	}
	r.receipts.confirm(notice.ids)
	r.receiptsPass(true)
}

// releaseReceipts (receiver.js:630-633) drops the notice that waits. Its rows can be offered again.
func (r *receiver) releaseReceipts() {
	if r.staged != nil {
		r.receipts.release(r.staged.ids)
		r.staged = nil
	}
}

// readReceipts reads the rows of the feed. A field that is no text is empty, which is not valid in a notice.
func readReceipts(raw jsontext.Value) []receiptRow {
	var values []jsontext.Value
	if json.Unmarshal(raw, &values, local.LikeNode) != nil {
		return nil
	}
	rows := make([]receiptRow, len(values))
	for i, value := range values {
		fields := readObject(value)
		text := func(name string) string {
			value, _ := fields.get(name).(string)
			return value
		}
		rows[i] = receiptRow{
			ID: text("id"), MessageID: text("message_id"), State: text("state"), RecipientSessionID: text("recipient_session_id"),
			RecipientHarness: text("recipient_harness"), RecipientHost: text("recipient_host"), CreatedAt: text("created_at"),
		}
	}
	return rows
}
