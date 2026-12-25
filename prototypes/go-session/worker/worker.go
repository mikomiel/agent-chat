// Package worker is one instance binding of Agent Chat: what agent_chat.instance_worker does, without its process.
//
// Do runs one operation at a time. A soft refusal is a result, {"refused": code}. An error is fatal, as the exit of
// the Python worker is: the caller then calls Close and joins again with a new boot. Cancelling ctx with ErrCancelled
// refuses a receipts operation and leaves the worker alive, which is what SIGUSR1 does to the Python worker; any other
// end of ctx is fatal, as SIGTERM is.
package worker

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"path/filepath"
	"regexp"
	"slices"
	"sync"
	"time"
)

const (
	ReceiptTime  = 2 * time.Second
	IdleTime     = 90 * time.Second
	leaseTime    = 90 * time.Second
	settlePause  = 500 * time.Millisecond
	settleMargin = time.Second
	claimRetry   = 3500 * time.Millisecond
	claimSubmit  = 3 * time.Second
	claimSettle  = time.Second
	claimLimit   = 16
	receiptLimit = 50
)

// requestTime is text so that a test build can lower it with -ldflags "-X"; nothing changes it at run time.
var requestTime = "20s"

// RequestTime bounds one operation, its reply included.
var RequestTime = func() time.Duration {
	limit, err := time.ParseDuration(requestTime)
	if err != nil {
		panic(err)
	}
	return limit
}()

// ErrCancelled is the context cause that ends only a receipts operation.
var ErrCancelled = errors.New("receipts request cancelled")

var (
	pendingOutage   = []string{"TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE"}
	heartbeatOutage = append(slices.Clone(pendingOutage), "REQUEST_UNCERTAIN")
	refusals        = []string{
		"DELIVERY_DISABLED", "DELIVERY_BLOCKED", "DELIVERY_IN_FLIGHT", "DELIVERY_BATCH_CONFLICT", "DELIVERY_CLOSED",
		"DELIVERY_EXHAUSTED", "DELIVERY_BACKOFF", "DELIVERY_INELIGIBLE", "CONSULTATION_LIMIT", "WAKE_LIMIT",
		"NOT_FOUND", "MESSAGE_EXPIRED",
	}
)

type object = map[string]any

type Worker struct {
	// Abandoned tells a claim that its parent left: no repeat starts, and a late grant is deferred. Nil is "never".
	Abandoned func() bool

	mutex                   sync.Mutex
	client                  *client
	directory               string
	record                  record
	session, instance, room string
	joined, ended           bool

	hostToken    string // only until the join reply is encoded
	pendingAt    time.Time
	pendingDelay time.Duration
	published    object
	failingSince map[string]time.Time
}

// Do runs one frame. An "id" is the caller's own and is ignored.
func (w *Worker) Do(ctx context.Context, frame map[string]any) (any, error) {
	w.mutex.Lock()
	defer w.mutex.Unlock()
	fields := object{}
	for name, value := range frame {
		if name != "id" && name != "op" {
			fields[name] = value
		}
	}
	operation, _ := frame["op"].(string)
	limited, cancel := context.WithTimeout(ctx, RequestTime)
	defer cancel()
	result, err := w.run(limited, ctx, operation, fields)
	if err == nil {
		return result, nil
	}
	var known *Error
	if !errors.As(err, &known) {
		err = fail("REQUEST_UNCERTAIN") // a local failure or a timeout does not prove that a mutation failed
	}
	return nil, err
}

// Close drops the record and ends the instance, unless `end` did. It needs a ctx of its own, not a cancelled one.
func (w *Worker) Close(ctx context.Context) error {
	w.mutex.Lock()
	defer w.mutex.Unlock()
	if !w.joined || w.ended {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, RequestTime)
	defer cancel()
	_, err := w.end(ctx)
	return err
}

func (w *Worker) run(ctx, caller context.Context, operation string, fields object) (object, error) {
	if w.joined == (operation == "join") || w.ended {
		return nil, fail("INVALID_REQUEST")
	}
	switch {
	case operation == "join":
		return w.join(ctx, fields)
	case operation == "heartbeat" && exact(fields, "state"):
		return w.heartbeat(ctx, caller, fields["state"])
	case operation == "pending" && between(fields, nil, "bodies"):
		return w.pending(ctx, caller, fields)
	case operation == "status" && exact(fields):
		return w.bound(ctx, call{method: "GET", path: "/v1/instance/status"})
	case operation == "claim" && between(fields, []string{"key", "messages"}, "bodies", "budget_ms"):
		return soft(w.claim(ctx, fields))
	case operation == "settle" && exact(fields, "attempt", "result"):
		text, _ := fields["attempt"].(string)
		attempt, ok := parseUUID(text)
		result, isObject := fields["result"].(object)
		outcome, _ := result["outcome"].(string)
		if !ok || !isObject || !between(result, []string{"outcome"}, "reason") ||
			!slices.Contains(reasons[outcome], result["reason"]) {
			return nil, fail("INVALID_REQUEST")
		}
		return soft(w.settle(ctx, attempt, outcome, result["reason"], alarm(ctx)))
	case operation == "receipts" && exact(fields):
		return receipt(ctx, caller, w.receipts)
	case operation == "receipts_delivered" && exact(fields, "receipts"):
		ids, ok := idList(fields["receipts"], receiptLimit)
		if !ok {
			return nil, fail("INVALID_REQUEST")
		}
		return receipt(ctx, caller, func(ctx context.Context, until time.Time) (object, error) {
			return w.delivered(ctx, ids, until)
		})
	case operation == "end" && exact(fields):
		return w.end(ctx)
	}
	return nil, fail("INVALID_REQUEST")
}

func alarm(ctx context.Context) time.Time {
	deadline, _ := ctx.Deadline()
	return deadline.Add(-settleMargin)
}

// soft turns the ledger's definite refusal into a result; anything else stays fatal.
func soft(result object, err error) (object, error) {
	var known *Error
	if errors.As(err, &known) && slices.Contains(refusals, known.Code) {
		return object{"refused": known.Code}, nil
	}
	return result, err
}

// outage tolerates an unbroken streak of failures of one operation for less than the server lease.
func (w *Worker) outage(caller context.Context, operation string, err error, codes []string) (object, error) {
	var known *Error
	if caller.Err() != nil || !errors.As(err, &known) || !slices.Contains(codes, known.Code) {
		return nil, err
	}
	since, failing := w.failingSince[operation]
	if !failing {
		since = time.Now()
		w.failingSince[operation] = since
	}
	if time.Since(since) >= leaseTime {
		return nil, err
	}
	return object{"refused": known.Code}, nil
}

// receipt: advisory work. Every failure is a refusal, except the end of the worker itself.
func receipt(ctx, caller context.Context, run func(context.Context, time.Time) (object, error)) (object, error) {
	result, err := run(ctx, time.Now().Add(ReceiptTime))
	cancelled := context.Cause(caller) == ErrCancelled
	var known *Error
	switch {
	case cancelled: // also when the answer came first, as the Python worker
		return object{"refused": "CLI_INTERRUPTED"}, nil
	case err == nil || ctx.Err() != nil || !errors.As(err, &known):
		return result, err
	}
	return object{"refused": known.Code}, nil
}

var digestPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)

func (w *Worker) join(ctx context.Context, fields object) (object, error) {
	names := []string{"directory", "native_session_id", "boot_id", "server_origin", "host_token", "harness"}
	text := map[string]string{}
	valid := between(fields, append([]string{"enabled"}, names...), "connection_key_hash")
	for _, name := range names {
		value, ok := fields[name].(string)
		text[name], valid = value, valid && ok
	}
	digest, given := fields["connection_key_hash"]
	keyHash, isText := digest.(string)
	boot, isBoot := parseUUID(text["boot_id"])
	if !valid || given && !isText || !filepath.IsAbs(text["directory"]) || !isBoot {
		return nil, fail("INVALID_REQUEST")
	}
	if fields["enabled"] != true {
		return nil, fail("INTEGRATION_DISABLED")
	}
	if !slices.Contains(harnesses, text["harness"]) || given && !digestPattern.MatchString(keyHash) {
		return nil, fail("INVALID_REQUEST")
	}
	origin, err := validOrigin(text["server_origin"])
	if err != nil {
		return nil, err
	}
	if !tokenPattern.MatchString(text["host_token"]) && !keyPattern.MatchString(text["host_token"]) {
		return nil, fail("UNAUTHENTICATED")
	}
	if !validNative(text["native_session_id"]) {
		return nil, fail("INVALID_REQUEST")
	}
	secret := make([]byte, 32)
	rand.Read(secret)
	directory := filepath.Clean(text["directory"])
	saved, err := prepareRecord(directory, text["native_session_id"], boot, text["server_origin"], hex.EncodeToString(secret))
	if err != nil {
		return nil, err
	}
	touchRecord(directory, boot) // so that the whole sweep limit is ahead of the lookup
	connection := &client{origin: origin}
	if err := connection.resolve(ctx); err != nil {
		return nil, err
	}
	hash := sha256.Sum256([]byte(saved.Token))
	reply, err := connection.request(ctx, call{
		method: "POST", path: "/v1/sessions", token: text["host_token"], digest: keyHash,
		payload: object{
			"native_session_id": saved.NativeSessionID, "boot_id": boot, "instance_token_hash": hex.EncodeToString(hash[:]),
		},
	})
	if err != nil {
		connection.close()
		return nil, err
	}
	session, ok1 := canonical(reply["session_id"])
	instance, ok2 := canonical(reply["instance_id"])
	room, ok3 := canonical(reply["room_id"])
	host, _ := reply["host"].(string)
	if !ok1 || !ok2 || !ok3 || host == "" || reply["harness"] != text["harness"] ||
		!exact(reply, "session_id", "instance_id", "room_id", "host", "harness") {
		connection.close()
		return nil, fail("REQUEST_UNCERTAIN")
	}
	w.client, w.directory, w.record, w.hostToken = connection, directory, saved, text["host_token"]
	w.session, w.instance, w.room, w.joined = session, instance, room, true
	w.pendingDelay, w.failingSince = 2*time.Second, map[string]time.Time{}
	sweepRecords(directory, boot)
	return object{
		"session_id": session, "instance_id": instance, "room_id": room, "host": host, "harness": text["harness"],
		"instance_file": filepath.Join(directory, boot+".json"),
		"capabilities":  []string{"receipts-cancel", "claim-budget"},
	}, nil
}

// send uses the instance token. The host token never leaves join.
func (w *Worker) send(ctx context.Context, q call) (object, error) {
	q.token = w.record.Token
	return w.client.request(ctx, q)
}

// bound also checks that the reply names this binding.
func (w *Worker) bound(ctx context.Context, q call) (object, error) {
	reply, err := w.send(ctx, q)
	if err != nil {
		return nil, err
	}
	instance, _ := canonical(reply["instance_id"])
	session, _ := canonical(reply["session_id"])
	_, refused := reply["refused"] // only this worker writes that name
	if instance != w.instance || refused || q.method == "GET" && session != w.session {
		switch {
		case q.invalid != "":
			return nil, fail(q.invalid)
		case q.method == "POST":
			return nil, fail("REQUEST_UNCERTAIN")
		}
		return nil, fail("TRANSPORT_UNAVAILABLE")
	}
	return reply, nil
}

func (w *Worker) heartbeat(ctx, caller context.Context, value any) (object, error) {
	state, ok := validHeartbeat(value)
	if !ok {
		return nil, fail("INVALID_REQUEST")
	}
	reply, err := w.bound(ctx, call{
		method: "POST", path: "/v1/instance/heartbeat", payload: state, invalid: "INVALID_RESPONSE",
	})
	if err == nil {
		at, _ := reply["heartbeat_at"].(string)
		if at == "" || reply["native_state"] != state["native_state"] || reply["stopped"] != state["stopped"] ||
			reply["plan_mode"] != state["plan_mode"] {
			err = fail("INVALID_RESPONSE")
		}
	}
	if err != nil {
		return w.outage(caller, "heartbeat", err, heartbeatOutage)
	}
	delete(w.failingSince, "heartbeat")
	touchRecord(w.directory, w.record.BootID)
	if !sameState(state, w.published) {
		w.pendingAt, w.pendingDelay = time.Time{}, 2*time.Second
	}
	w.published = state
	return reply, nil
}

// sameState compares flat values; an absent field and a null one differ.
func sameState(a, b object) bool {
	if len(a) != len(b) {
		return false
	}
	for name, value := range a {
		if other, ok := b[name]; !ok || other != value {
			return false
		}
	}
	return true
}

func (w *Worker) pending(ctx, caller context.Context, fields object) (object, error) {
	if time.Now().Before(w.pendingAt) {
		return object{"messages": []any{}}, nil
	}
	sizing, ok := flag(fields, "bodies")
	if !ok {
		return nil, fail("INVALID_REQUEST")
	}
	result, err := soft(w.candidates(ctx, sizing))
	if err != nil {
		return w.outage(caller, "pending", err, pendingOutage)
	}
	delete(w.failingSince, "pending")
	if ids, ok := result["messages"].([]any); ok && len(ids) == 0 {
		w.pendingAt = time.Now().Add(w.pendingDelay)
		w.pendingDelay = min(8*time.Second, w.pendingDelay*2)
	} else if ok {
		w.pendingAt, w.pendingDelay = time.Time{}, 2*time.Second
	}
	return result, nil
}

func flag(fields object, name string) (value, ok bool) {
	given, present := fields[name]
	if !present {
		return false, true
	}
	value, ok = given.(bool)
	return value, ok
}

func (w *Worker) candidates(ctx context.Context, sizing bool) (object, error) {
	reply, err := w.bound(ctx, call{
		method: "GET", path: "/v1/instance/deliveries/pending", invalid: "INVALID_RESPONSE",
	})
	if err != nil {
		return nil, err
	}
	invalid := fail("INVALID_RESPONSE")
	ids, ok := reply["messages"].([]any)
	if !ok || len(ids) > claimLimit {
		return nil, invalid
	}
	seen := map[string]bool{}
	for _, value := range ids {
		id, ok := canonical(value)
		if !ok || seen[id] {
			return nil, invalid
		}
		seen[id] = true
	}
	_, hasSizes := reply["sizes"]
	_, hasRetry := reply["retry"]
	if !sizing || len(ids) == 0 || !hasSizes && !hasRetry {
		return object{"messages": ids}, nil
	}
	sizes, ok := reply["sizes"].(object)
	retry, isFlag := reply["retry"].(bool)
	if !ok || !isFlag || len(sizes) != len(ids) {
		return nil, invalid
	}
	for id, value := range sizes {
		if size, ok := Integer(value); !ok || size < 0 || !seen[id] {
			return nil, invalid
		}
	}
	return object{"messages": ids, "sizes": sizes, "retry": retry}, nil
}

// noAnswer: the try got no status, or a 5xx. It may have committed, and nothing says that it did not.
func noAnswer(err error) bool {
	var known *Error
	return errors.As(err, &known) && known.Unanswered && slices.Contains(heartbeatOutage, known.Code)
}

func interrupted(err error) bool {
	var known *Error
	return errors.As(err, &known) && known.Code == "CLI_INTERRUPTED"
}

// settle sends the same attempt and result again while it got no answer and has time left: the server answers a
// repeat with the recorded outcome, so a repeat can neither settle twice nor change the record.
func (w *Worker) settle(ctx context.Context, attempt, outcome string, reason any, deadline time.Time) (object, error) {
	for {
		reply, err := w.send(ctx, call{
			method: "POST", path: "/v1/instance/deliveries/" + attempt + "/result", deadline: deadline,
			payload: object{"outcome": outcome, "reason": reason},
		})
		if err == nil {
			instance, _ := canonical(reply["instance_id"])
			id, _ := canonical(reply["id"])
			recorded, hasReason := reply["reason"]
			_, refused := reply["refused"]
			if instance != w.instance || id != attempt || refused || !hasReason || recorded != reason ||
				reply["outcome"] != outcome {
				return nil, fail("REQUEST_UNCERTAIN")
			}
			return object{"attempt_id": attempt, "outcome": outcome, "reason": reason}, nil
		}
		if interrupted(err) {
			return nil, fail("REQUEST_UNCERTAIN")
		}
		if ctx.Err() != nil || !noAnswer(err) || !time.Now().Add(settlePause).Before(deadline) {
			return nil, err
		}
		select {
		case <-ctx.Done():
			return nil, fail("REQUEST_UNCERTAIN")
		case <-time.After(settlePause):
		}
		if !time.Now().Before(deadline) {
			return nil, err
		}
	}
}

func (w *Worker) abandoned() bool { return w.Abandoned != nil && w.Abandoned() }

// claim repeats once, with the same key, inside the parent's budget. A repeat that finds the first try committed
// brings no permission to dispatch, so that attempt is deferred and the ledger offers its messages again.
func (w *Worker) claim(ctx context.Context, fields object) (object, error) {
	budget, limited := time.Duration(0), false
	if value, given := fields["budget_ms"]; given {
		count, ok := Integer(value)
		if !ok || count < 0 {
			return nil, fail("INVALID_REQUEST")
		}
		budget, limited = time.Duration(min(count, RequestTime.Milliseconds()))*time.Millisecond, true
	}
	text, _ := fields["key"].(string)
	key, isKey := parseUUID(text)
	ids, isList := idList(fields["messages"], claimLimit)
	bodies, isFlag := flag(fields, "bodies")
	if !isKey || !isList || !isFlag {
		return nil, fail("INVALID_REQUEST")
	}
	end := time.Now().Add(budget)
	if last := alarm(ctx); last.Before(end) {
		end = last
	}
	retryBy := end.Add(-claimSettle)
	granted, err := w.grant(ctx, key, ids, bodies, time.Time{}, 0)
	if err == nil || !limited || ctx.Err() != nil || !noAnswer(err) || time.Until(retryBy) < claimRetry || w.abandoned() {
		return granted, err
	}
	granted, err = w.grant(ctx, key, ids, bodies, retryBy, claimSubmit)
	if err != nil {
		if interrupted(err) || noAnswer(err) {
			return nil, fail("REQUEST_UNCERTAIN") // the first try may have committed
		}
		return nil, err
	}
	if granted["dispatch"] == true && !w.abandoned() {
		return granted, nil
	}
	if _, err := w.settle(ctx, granted["attempt_id"].(string), "deferred", "unknown", end); err != nil {
		return nil, err
	}
	return nil, fail("DELIVERY_BACKOFF")
}

func (w *Worker) grant(
	ctx context.Context, key string, ids []string, bodies bool, deadline time.Time, submit time.Duration,
) (object, error) {
	reply, err := w.send(ctx, call{
		method: "POST", path: "/v1/instance/deliveries/claim", key: key, payload: object{"messages": ids},
		deadline: deadline, submit: submit,
	})
	if err != nil {
		return nil, err
	}
	invalid := fail("REQUEST_UNCERTAIN")
	attempt, _ := reply["attempt"].(object)
	instance, _ := canonical(attempt["instance_id"])
	id, ok1 := canonical(attempt["id"])
	admitted, ok2 := moment(attempt["admitted_at"])
	expires, ok3 := moment(attempt["expires_at"])
	dispatch, ok4 := reply["dispatch"].(bool)
	messages, ok5 := reply["messages"].([]any)
	_, refused := reply["refused"]
	reserved := expires.Sub(admitted)
	if !ok1 || !ok2 || !ok3 || !ok4 || !ok5 || refused || instance != w.instance ||
		reserved <= 0 || reserved > 30*time.Second {
		return nil, invalid
	}
	outcome, hasOutcome := attempt["outcome"]
	if dispatch && (!hasOutcome || outcome != nil || len(messages) != len(ids)) || !dispatch && len(messages) > 0 {
		return nil, invalid
	}
	metadata, seen := []any{}, []string{}
	for _, value := range messages {
		row, _ := value.(object)
		// Named fields only: no body or upstream extra crosses unless it is asked for.
		item, ok := message(row)
		if ok && bodies {
			ok = addBody(item, row, ipcBodyWireBytes/len(messages))
		}
		if !ok {
			return nil, invalid
		}
		metadata, seen = append(metadata, item), append(seen, item["id"].(string))
	}
	slices.Sort(seen)
	if dispatch && !slices.Equal(seen, ids) {
		return nil, invalid
	}
	granted := object{
		"dispatch": dispatch, "attempt_id": id, "messages": metadata,
		"reservation_ms": float64(reserved.Microseconds()) / 1000,
	}
	if bodies {
		granted["admitted_at"] = isoformat(admitted.UTC())
	}
	return granted, nil
}

func message(row object) (object, bool) {
	id, ok1 := canonical(row["id"])
	room, ok2 := canonical(row["room_id"])
	kind, _ := row["kind"].(string)
	text, _ := row["history_after"].(string)
	cursor, ok3 := decimal(text)
	return object{"id": id, "room_id": room, "history_after": cursor, "kind": kind},
		ok1 && ok2 && ok3 && slices.Contains([]string{"question", "consultation", "reply"}, kind)
}

func addBody(item, row object, wire int) bool {
	body, _ := row["body"].(string)
	sender, _ := row["sender"].(object)
	session, given := sender["session_id"] // null for an operator or browser publication
	principal, ok1 := canonical(sender["principal_id"])
	thread, ok2 := canonical(row["thread_id"])
	created, ok3 := moment(row["created_at"])
	_, ok4 := canonical(session)
	if body == "" || !given || session != nil && !ok4 || !ok1 || !ok2 || !ok3 {
		return false
	}
	item["body"], item["body_truncated"] = boundedBody(body, wire)
	item["sender_session_id"], item["sender_principal_id"] = session, principal
	item["thread_id"], item["created_at"] = thread, isoformat(created.UTC())
	return true
}

func (w *Worker) receipts(ctx context.Context, deadline time.Time) (object, error) {
	reply, err := w.bound(ctx, call{
		method: "GET", path: "/v1/instance/receipts/feed", invalid: "INVALID_RESPONSE", deadline: deadline,
	})
	if err != nil {
		return nil, err
	}
	rows, ok1 := reply["receipts"].([]any)
	muted, ok2 := reply["muted"].(bool)
	if !ok1 || !ok2 || len(rows) > receiptLimit {
		return nil, fail("INVALID_RESPONSE")
	}
	items, seen := []any{}, map[string]bool{}
	for _, value := range rows {
		row, _ := value.(object)
		id, ok1 := canonical(row["id"])
		about, ok2 := canonical(row["message_id"])
		recipient, ok3 := canonical(row["recipient_session_id"])
		created, ok4 := moment(row["created_at"])
		state, _ := row["state"].(string)
		harness, _ := row["recipient_harness"].(string)
		host, _ := row["recipient_host"].(string)
		if !ok1 || !ok2 || !ok3 || !ok4 || seen[id] || state != "handed" && state != "acked" ||
			!principalPattern.MatchString(harness) || !principalPattern.MatchString(host) {
			return nil, fail("INVALID_RESPONSE")
		}
		seen[id] = true
		items = append(items, object{
			"id": id, "message_id": about, "state": state, "recipient_session_id": recipient,
			"recipient_harness": harness, "recipient_host": host, "created_at": isoformat(created),
		})
	}
	return object{"receipts": items, "muted": muted}, nil
}

func (w *Worker) delivered(ctx context.Context, asked []string, deadline time.Time) (object, error) {
	reply, err := w.bound(ctx, call{
		method: "POST", path: "/v1/instance/receipts/feed/delivered", payload: object{"receipts": asked},
		deadline: deadline,
	})
	if err != nil {
		return nil, err
	}
	marked, ok := reply["delivered"].([]any)
	seen := map[string]bool{}
	for _, value := range marked {
		id, valid := canonical(value)
		ok = ok && valid && !seen[id] && slices.Contains(asked, id)
		seen[id] = true
	}
	if !ok {
		return nil, fail("REQUEST_UNCERTAIN")
	}
	return object{"delivered": marked}, nil
}

// end drops the record first, so that nothing local can open the binding while the request is in flight.
func (w *Worker) end(ctx context.Context) (object, error) {
	discardRecord(w.directory, w.record.BootID)
	reply, err := w.bound(ctx, call{method: "POST", path: "/v1/instance/end", payload: object{}})
	w.client.close()
	w.ended = err == nil
	return reply, err
}

// Encode renders one reply line without the binding's credentials, in any letter case. The host token is forgotten
// with the first line, which is the join reply.
func (w *Worker) Encode(frame map[string]any) ([]byte, error) {
	line, err := encodeASCII(frame)
	if err != nil {
		return nil, fail("INVALID_RESPONSE")
	}
	w.mutex.Lock()
	secrets := []string{w.hostToken, w.record.Token}
	w.hostToken = ""
	w.mutex.Unlock()
	for _, secret := range secrets {
		if secret != "" {
			line = regexp.MustCompile("(?i)"+regexp.QuoteMeta(secret)).ReplaceAllLiteral(line, []byte("[REDACTED]"))
		}
	}
	if len(line)+1 > MaxFrame {
		return nil, fail("INVALID_RESPONSE")
	}
	return append(line, '\n'), nil
}
