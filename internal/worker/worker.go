package worker

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	jsonv1 "encoding/json"
	"errors"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/mikomiel/sessionyard/internal/local"
)

const (
	requestTime = 20 * time.Second // for one request, its reply to the parent included
	receiptTime = 2 * time.Second

	leaseTime         = 90 * time.Second // of an instance on the server
	pendingDelay      = 2 * time.Second
	pendingDelayLimit = 8 * time.Second

	settlePause  = 500 * time.Millisecond
	settleMargin = time.Second // the tries end this long before the time of the request

	claimRetry  = 3500 * time.Millisecond // a repeat of a claim starts only with this much time
	claimSubmit = stepTime                // and is sent only while this much is left
	claimSettle = time.Second             // kept back for the settlement that may follow it
	leftSettle  = time.Second             // for the settlement of a parent that left

	noticeBody = 4096      // UTF-8 bytes of one body
	bodyWire   = 96 * 1024 // of a frame, for all bodies of a claim as escaped JSON
)

var (
	capabilities = []any{"receipts-cancel", "claim-budget"}

	roleField = regexp.MustCompile(`^[a-z][a-z0-9_]{0,31}$`) // a sender role that a notice header can show

	pendingOutage   = []codeError{"TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE"}
	heartbeatOutage = append(slices.Clone(pendingOutage), "REQUEST_UNCERTAIN")
	// The definite answers of the delivery ledger. The parent gets them as a result, and the worker goes on.
	refusals = []codeError{
		"DELIVERY_DISABLED", "DELIVERY_BLOCKED", "DELIVERY_IN_FLIGHT", "DELIVERY_BATCH_CONFLICT", "DELIVERY_CLOSED",
		"DELIVERY_EXHAUSTED", "DELIVERY_BACKOFF", "DELIVERY_INELIGIBLE", "CONSULTATION_LIMIT", "WAKE_LIMIT",
		"NOT_FOUND", "MESSAGE_EXPIRED",
	}
)

// object is a decoded JSON object. The redactor takes no other type, so each result is built from decoded types.
type object = map[string]any

// worker runs the operations of one instance, one at a time. An error of an operation ends the worker; a
// refusal that it survives is the result {"refused": code}.
type worker struct {
	parentLeft func() bool
	cancels    cancels

	// Set by the join.
	send                     func(context.Context, call) (map[string]any, error)
	directory, bootID, token string
	sessionID, instanceID    string
	redactor                 *redactor
	joined, ended            bool
	noWakeReady              bool // set after an older server refuses wake_ready with 422
	pendingAt                time.Time
	pendingDelay             time.Duration
	published                object
	failingSince             map[string]time.Time
	unshown, granted         string // attempts, see arrived
}

func refused(code codeError) object { return object{"refused": string(code)} }

// has reports whether an object has all required names, and no others than the optional ones.
func has(fields object, required []string, optional ...string) bool {
	count := 0
	for _, name := range required {
		if _, present := fields[name]; !present {
			return false
		}
		count++
	}
	for _, name := range optional {
		if _, present := fields[name]; present {
			count++
		}
	}
	return count == len(fields)
}

// flag returns an optional boolean member, which is false when it is absent.
func flag(fields object, name string) (value, ok bool) {
	given, present := fields[name]
	if !present {
		return false, true
	}
	value, ok = given.(bool)
	return value, ok
}

// wholeNumber returns a number that is written without a fraction and an exponent. One that is too large becomes the
// largest.
func wholeNumber(value any) (int64, bool) {
	number, ok := value.(jsonv1.Number)
	if !ok {
		return 0, false
	}
	whole, err := strconv.ParseInt(string(number), 10, 64)
	return whole, err == nil || errors.Is(err, strconv.ErrRange)
}

func canonical(value any) (string, bool) {
	text, ok := value.(string)
	return text, ok && canonicalUUID(text)
}

// run answers one frame after the join. ctx ends with the time of the request, and is cancelled only by a stop.
func (w *worker) run(ctx context.Context, frame object) (object, error) {
	switch operation, _ := frame["op"].(string); {
	case operation == "heartbeat" && has(frame, []string{"id", "op", "state"}):
		return w.heartbeat(ctx, frame["state"])
	case operation == "pending" && has(frame, []string{"id", "op"}, "bodies"):
		return w.pending(ctx, frame)
	case operation == "status" && has(frame, []string{"id", "op"}):
		return w.status(ctx)
	case operation == "claim" && has(frame, []string{"id", "op", "key", "messages"}, "bodies", "budget_ms"):
		result, err := soften(w.claim(ctx, frame))
		if err == nil {
			delete(w.failingSince, "status") // see status
		}
		if result["dispatch"] == true {
			w.unshown, _ = result["attempt_id"].(string)
		}
		return result, err
	case operation == "settle" && has(frame, []string{"id", "op", "attempt", "result"}):
		text, _ := frame["attempt"].(string)
		attempt, ok := parseFrameUUID(text)
		result, _ := frame["result"].(object)
		outcome, _ := result["outcome"].(string)
		if !ok || !has(result, []string{"outcome"}, "reason") || !validResult(outcome, result["reason"]) {
			return nil, codeError("INVALID_REQUEST")
		}
		return soften(w.settle(ctx, attempt, outcome, result["reason"], settleBy(ctx)))
	case operation == "receipts" && has(frame, []string{"id", "op"}):
		return w.receipt(ctx, w.receipts)
	case operation == "receipts_delivered" && has(frame, []string{"id", "op", "receipts"}):
		values, _ := frame["receipts"].([]any)
		ids, ok := parseIDs(values, receiptFeedLimit)
		if !ok {
			return nil, codeError("INVALID_REQUEST")
		}
		return w.receipt(ctx, func(ctx context.Context, deadline time.Time) (object, error) {
			return w.receiptsDelivered(ctx, ids, deadline)
		})
	}
	return nil, codeError("INVALID_REQUEST")
}

// settleBy is the end of the tries of a settlement.
func settleBy(ctx context.Context) time.Time {
	deadline, _ := ctx.Deadline() // every request has one
	return deadline.Add(-settleMargin)
}

// soften makes a refusal of the delivery ledger a result. An end of the worker there would disable chat for the whole
// session over an ordinary race.
func soften(result object, err error) (object, error) {
	if code, ok := errors.AsType[codeError](err); ok && slices.Contains(refusals, code) {
		return refused(code), nil
	}
	return result, err
}

// outage tolerates the failures of one operation for less than the lease of the server, until it succeeds again.
func (w *worker) outage(ctx context.Context, operation string, err error, codes []codeError) (object, error) {
	code, _ := errors.AsType[codeError](err)
	if errors.Is(ctx.Err(), context.Canceled) || !slices.Contains(codes, code) {
		return nil, err // a stop also looks like a failed transport
	}
	since, failing := w.failingSince[operation]
	if !failing {
		since = time.Now()
		w.failingSince[operation] = since
	}
	if time.Since(since) >= leaseTime {
		return nil, err
	}
	return refused(code), nil
}

// receipt runs a request that is only advisory: it has a short time limit, a cancel ends it, and each failure is a
// refusal. The parent asks again at its next poll. Only a stop or the end of ctx still ends the worker.
func (w *worker) receipt(ctx context.Context, ask func(context.Context, time.Time) (object, error)) (object, error) {
	limited, cancel := context.WithCancel(ctx)
	defer cancel()
	var result object
	var err error
	if w.cancels.open(cancel) {
		result, err = ask(limited, time.Now().Add(receiptTime))
	}
	cancelled := w.cancels.close()
	if ended := ctx.Err(); ended != nil {
		if err == nil {
			err = ended
		}
		return nil, err
	}
	if cancelled {
		return refused("CLI_INTERRUPTED"), nil
	}
	if code, ok := errors.AsType[codeError](err); ok {
		return refused(code), nil
	}
	return result, err
}

// join writes the record of the instance, looks the server up once and registers. A join that fails keeps its record,
// for a retry of the same boot or for a later sweep.
//
// Node cannot read an access list. So on a system where the mode does not show one, the package must name the config file
// that it has read, and the join checks that file first.
func (w *worker) join(ctx context.Context, frame object) (object, error) {
	text := func(name string) string {
		value, _ := frame[name].(string)
		return value
	}
	required := []string{"id", "op", "enabled", "directory", "native_session_id", "boot_id", "server_origin", "host_token", "harness"}
	bootID, isBoot := parseFrameUUID(text("boot_id"))
	keyDigest, hasDigest := frame["connection_key_hash"]
	_, isText := keyDigest.(string)
	optional := []string{"connection_key_hash", "repositories"}
	if local.HasAccessLists {
		optional = append(optional, "config_file")
	}
	if !has(frame, required, optional...) || text("op") != "join" || hasDigest && !isText ||
		!strings.HasPrefix(text("directory"), "/") || !isBoot {
		return nil, codeError("INVALID_REQUEST")
	}
	var repositories map[string][]string
	if raw, present := frame["repositories"]; present {
		parsed, ok := validRepositories(raw)
		if !ok {
			return nil, codeError("INVALID_REQUEST")
		}
		repositories = parsed
	}
	if frame["enabled"] != true {
		return nil, codeError("INTEGRATION_DISABLED")
	}
	for _, name := range []string{"harness", "server_origin", "host_token"} {
		if _, isText := frame[name].(string); !isText {
			return nil, codeError("INVALID_REQUEST")
		}
	}
	if !harnessPattern.MatchString(text("harness")) || hasDigest && !hex64Pattern.MatchString(text("connection_key_hash")) {
		return nil, codeError("INVALID_REQUEST")
	}
	if !validOrigin(text("server_origin")) {
		return nil, codeError("INVALID_ORIGIN")
	}
	if !hex64Pattern.MatchString(text("host_token")) {
		return nil, codeError("UNAUTHENTICATED")
	}
	if config := text("config_file"); local.HasAccessLists &&
		(!strings.HasPrefix(config, "/") || local.CheckConfigFile(config) != nil) {
		return nil, codeError("CONFIG_FILE_UNSAFE")
	}
	directory := plainPath(text("directory"))
	secret, err := prepareRecord(directory, text("native_session_id"), bootID, text("server_origin"))
	if err != nil {
		return nil, err
	}
	touchRecord(directory, bootID) // so that the whole age limit of a sweep is ahead of the lookup
	server, err := resolveOrigin(ctx, secret.ServerOrigin)
	if err != nil {
		return nil, err
	}
	hash := sha256.Sum256([]byte(secret.Token))
	reply, err := server.request(ctx, call{
		path: "/v1/sessions", token: text("host_token"), joinNames: true, keyDigest: text("connection_key_hash"),
		payload: joinPayload(secret.NativeSessionID, bootID, hex.EncodeToString(hash[:]), repositories),
	})
	if err != nil && len(repositories) > 0 {
		if code, ok := errors.AsType[codeError](err); ok && code == "INVALID_REQUEST" {
			// A server of an earlier release refuses repositories with 422 (Registration extra="forbid").
			// Retry once without repositories.
			reply, err = server.request(ctx, call{
				path: "/v1/sessions", token: text("host_token"), joinNames: true, keyDigest: text("connection_key_hash"),
				payload: joinPayload(secret.NativeSessionID, bootID, hex.EncodeToString(hash[:]), nil),
			})
		}
	}
	if err != nil {
		return nil, err
	}
	sessionID, isSession := canonical(reply["session_id"])
	instanceID, isInstance := canonical(reply["instance_id"])
	_, isRoom := canonical(reply["room_id"])
	host, _ := reply["host"].(string)
	if !isSession || !isInstance || !isRoom || !principalPattern.MatchString(host) || reply["harness"] != text("harness") ||
		!validNames(reply) {
		return nil, codeError("REQUEST_UNCERTAIN")
	}
	w.send, w.directory, w.bootID, w.token = server.request, directory, bootID, secret.Token
	w.sessionID, w.instanceID = sessionID, instanceID
	// Both stay for the life of the worker, so that no later reply can reflect one of them.
	w.redactor = newRedactor(text("host_token"), secret.Token)
	w.joined, w.pendingDelay, w.failingSince = true, pendingDelay, map[string]time.Time{}
	result := maps.Clone(reply)
	result["instance_file"], result["capabilities"] = strings.TrimSuffix(directory, "/")+"/"+bootID+".json", capabilities
	return result, nil
}

func joinPayload(nativeSessionID, bootID, tokenHash string, repositories map[string][]string) object {
	payload := object{"native_session_id": nativeSessionID, "boot_id": bootID, "instance_token_hash": tokenHash}
	if len(repositories) > 0 {
		payload["repositories"] = repositories
	}
	return payload
}

// plainPath is the text that pathlib gives an absolute path. It keeps "..", because the part before it can be a link, and
// exactly two leading slashes.
func plainPath(directory string) string {
	parts := slices.DeleteFunc(strings.Split(directory, "/"), func(part string) bool { return part == "" || part == "." })
	root := "/"
	if strings.HasPrefix(directory, "//") && !strings.HasPrefix(directory, "///") {
		root = "//"
	}
	return root + strings.Join(parts, "/")
}

// validNames checks which members a registration has, and the names in it: a service sends all four or none. It does
// not restrict their characters, so whoever displays a name must escape it.
func validNames(reply object) bool {
	base := []string{"session_id", "instance_id", "room_id", "host", "harness"}
	if has(reply, base) {
		return true
	}
	slug, _ := reply["room_slug"].(string)
	room, _ := reply["room_label"].(string)
	session, _ := reply["session_label"].(string)
	_, isText := reply["session_title"].(string)
	return has(reply, append(base, "room_slug", "room_label", "session_label", "session_title")) &&
		principalPattern.MatchString(slug) && room != "" && session != "" && (isText || reply["session_title"] == nil)
}

// request sends a request of this instance and checks that the reply names it.
func (w *worker) request(ctx context.Context, q call) (object, error) {
	q.token = w.token
	reply, err := w.send(ctx, q)
	if err != nil {
		return nil, err
	}
	_, claimsRefusal := reply["refused"] // only this worker writes that name
	if reply["instance_id"] == w.instanceID && !claimsRefusal && (q.payload != nil || reply["session_id"] == w.sessionID) {
		return reply, nil
	}
	switch {
	case q.invalid != "":
		return nil, q.invalid
	case q.payload != nil:
		return nil, codeError("REQUEST_UNCERTAIN")
	}
	return nil, codeError("TRANSPORT_UNAVAILABLE")
}

func stripWakeReady(state object) object {
	plain := maps.Clone(state)
	delete(plain, "wake_ready")
	return plain
}

func (w *worker) sendHeartbeat(ctx context.Context, payload object) (object, error) {
	reply, err := w.request(ctx, call{path: "/v1/instance/heartbeat", payload: payload, invalid: "INVALID_RESPONSE"})
	if err == nil {
		// The server returns the stored row. One without a time, or with another state, confirms nothing.
		at, _ := reply["heartbeat_at"].(string)
		if at == "" || reply["native_state"] != payload["native_state"] || reply["stopped"] != payload["stopped"] ||
			reply["plan_mode"] != payload["plan_mode"] {
			err = codeError("INVALID_RESPONSE")
		} else if sent, hasWake := payload["wake_ready"]; hasWake {
			if got, present := reply["wake_ready"]; !present || got != sent {
				err = codeError("INVALID_RESPONSE")
			}
		}
	}
	return reply, err
}

func (w *worker) heartbeat(ctx context.Context, value any) (object, error) {
	state, ok := value.(object)
	if !ok || !validHeartbeat(state) {
		return nil, codeError("INVALID_REQUEST")
	}
	_, hasWake := state["wake_ready"]
	payload := state
	if w.noWakeReady && hasWake {
		payload = stripWakeReady(state)
	}
	reply, err := w.sendHeartbeat(ctx, payload)
	if err == codeError("INVALID_REQUEST") && hasWake && !w.noWakeReady {
		// A server of an earlier release rejects wake_ready with 422 (Heartbeat extra="forbid").
		// Retry once without wake_ready and cache the fallback if that plain heartbeat succeeds.
		plainReply, plainErr := w.sendHeartbeat(ctx, stripWakeReady(state))
		if plainErr == nil {
			w.noWakeReady = true
		}
		reply, err = plainReply, plainErr
	}
	if err != nil {
		return w.outage(ctx, "heartbeat", err, heartbeatOutage)
	}
	delete(w.failingSince, "heartbeat")
	touchRecord(w.directory, w.bootID)
	if !maps.Equal(state, w.published) { // an absent member and a null one differ
		w.pendingAt, w.pendingDelay = time.Time{}, pendingDelay
	}
	w.published = state
	return reply, nil
}

// status is what a parent asks between a granted claim and the notice. One without an answer read nothing and changed nothing,
// so it is refused as a pending read is, and the parent settles the attempt as deferred. It comes only after a grant, so an
// answered claim ends its streak too: brief outages that lie far apart are not a long one.
func (w *worker) status(ctx context.Context) (object, error) {
	reply, err := w.request(ctx, call{path: "/v1/instance/status", invalid: "INVALID_RESPONSE"})
	if err != nil {
		return w.outage(ctx, "status", err, pendingOutage)
	}
	delete(w.failingSince, "status")
	return reply, nil
}

// pending asks for the messages that wait. After an empty answer it repeats that answer for 2, 4 and then 8 seconds
// without a request.
func (w *worker) pending(ctx context.Context, frame object) (object, error) {
	if time.Now().Before(w.pendingAt) {
		return object{"messages": []any{}}, nil
	}
	sizing, ok := flag(frame, "bodies")
	if !ok {
		return nil, codeError("INVALID_REQUEST")
	}
	result, err := soften(w.candidates(ctx, sizing))
	if err != nil {
		return w.outage(ctx, "pending", err, pendingOutage)
	}
	delete(w.failingSince, "pending") // a refusal also proves that the server answered
	if messages, ok := result["messages"].([]any); ok && len(messages) == 0 {
		w.pendingAt = time.Now().Add(w.pendingDelay)
		w.pendingDelay = min(pendingDelayLimit, w.pendingDelay*2)
	} else if ok {
		w.pendingAt, w.pendingDelay = time.Time{}, pendingDelay
	}
	return result, nil
}

// candidates returns the IDs of the messages that wait, and with sizing the sizes and the retry flag, if the server
// sent them.
func (w *worker) candidates(ctx context.Context, sizing bool) (object, error) {
	reply, err := w.request(ctx, call{path: "/v1/instance/deliveries/pending", invalid: "INVALID_RESPONSE"})
	if err != nil {
		return nil, err
	}
	messages, ok := reply["messages"].([]any)
	if !ok || len(messages) > claimLimit {
		return nil, codeError("INVALID_RESPONSE")
	}
	seen := map[string]bool{}
	for _, value := range messages {
		id, ok := canonical(value)
		if !ok || seen[id] {
			return nil, codeError("INVALID_RESPONSE")
		}
		seen[id] = true
	}
	_, hasSizes := reply["sizes"]
	_, hasRetry := reply["retry"]
	if !sizing || len(messages) == 0 || !hasSizes && !hasRetry {
		return object{"messages": messages}, nil
	}
	sizes, isObject := reply["sizes"].(object)
	retry, isFlag := reply["retry"].(bool)
	if !isObject || !isFlag || len(sizes) != len(messages) {
		return nil, codeError("INVALID_RESPONSE")
	}
	for id, value := range sizes {
		if size, ok := wholeNumber(value); !ok || size < 0 || !seen[id] {
			return nil, codeError("INVALID_RESPONSE")
		}
	}
	return object{"messages": messages, "sizes": sizes, "retry": retry}, nil
}

// unanswered reports that a request got no status, or a 5xx: it may have been applied.
func unanswered(err error) bool {
	_, ok := errors.AsType[unansweredError](err)
	return ok
}

// settle sends the same attempt and result again while it gets no answer and has time left. The server answers a repeat
// with the recorded outcome, or with DELIVERY_CLOSED, so a repeat can neither settle twice nor change the record. Any
// answer is final, also one that is not valid.
func (w *worker) settle(ctx context.Context, attempt, outcome string, reason any, deadline time.Time) (object, error) {
	for {
		reply, err := w.send(ctx, w.settlement(attempt, outcome, reason, deadline))
		if err == nil {
			recorded, hasReason := reply["reason"]
			_, claimsRefusal := reply["refused"]
			if claimsRefusal || reply["instance_id"] != w.instanceID || reply["id"] != attempt || reply["outcome"] != outcome ||
				!hasReason || recorded != reason {
				return nil, codeError("REQUEST_UNCERTAIN")
			}
			return object{"attempt_id": attempt, "outcome": outcome, "reason": reason}, nil
		}
		if err == codeError("CLI_INTERRUPTED") { // the deadline cut the try, which may have been sent
			return nil, codeError("REQUEST_UNCERTAIN")
		}
		if ctx.Err() != nil || !unanswered(err) || time.Until(deadline) <= settlePause {
			return nil, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(settlePause):
		}
		if time.Until(deadline) <= 0 { // the pause took too long
			return nil, err
		}
	}
}

func (w *worker) settlement(attempt, outcome string, reason any, deadline time.Time) call {
	return call{
		path: "/v1/instance/deliveries/" + attempt + "/result", token: w.token, deadline: deadline,
		payload: object{"outcome": outcome, "reason": reason},
	}
}

// claim asks for the permission to start one native turn. With `budget_ms`, the time in which the parent can still use
// an answer, a claim that got no answer is sent once more with the same key, so the ledger makes no second attempt.
//
// When the first try was applied, the repeat gives no permission, because the ledger gives it only once. Nobody has
// that attempt, so it is settled as deferred, and the parent gets DELIVERY_BACKOFF: the ledger offers the messages
// again. The same holds for a permission that a repeat brings for a parent that left.
func (w *worker) claim(ctx context.Context, frame object) (object, error) {
	budget := requestTime
	given, limited := frame["budget_ms"]
	if limited {
		count, ok := wholeNumber(given)
		if !ok || count < 0 {
			return nil, codeError("INVALID_REQUEST")
		}
		budget = time.Duration(min(count, requestTime.Milliseconds())) * time.Millisecond
	}
	text, _ := frame["key"].(string)
	key, isKey := parseFrameUUID(text)
	values, _ := frame["messages"].([]any)
	messages, isList := parseIDs(values, claimLimit)
	bodies, isFlag := flag(frame, "bodies")
	if !isKey || !isList || !isFlag {
		return nil, codeError("INVALID_REQUEST")
	}
	end := time.Now().Add(budget)
	if last := settleBy(ctx); last.Before(end) {
		end = last
	}
	retryBy := end.Add(-claimSettle)
	granted, err := w.grant(ctx, call{idempotencyKey: key}, messages, bodies)
	if err == nil || !limited || ctx.Err() != nil || !unanswered(err) || time.Until(retryBy) < claimRetry || w.parentLeft() {
		return granted, err
	}
	granted, err = w.grant(ctx, call{idempotencyKey: key, deadline: retryBy, submit: claimSubmit}, messages, bodies)
	if err == codeError("CLI_INTERRUPTED") || unanswered(err) {
		return nil, codeError("REQUEST_UNCERTAIN") // the first try may have been applied, whatever the repeat met
	}
	if err != nil {
		return nil, err
	}
	if granted["dispatch"] == true && !w.parentLeft() {
		return granted, nil
	}
	attempt, _ := granted["attempt_id"].(string)
	if _, err := w.settle(ctx, attempt, "deferred", "unknown", end); err != nil {
		return nil, err
	}
	return nil, codeError("DELIVERY_BACKOFF")
}

// grant sends one claim and checks its reply. The result has only named members: no body and nothing else of the server
// goes to the parent unless it asks for it.
func (w *worker) grant(ctx context.Context, q call, wanted []string, bodies bool) (object, error) {
	ids := make([]any, len(wanted))
	for i, id := range wanted {
		ids[i] = id
	}
	q.path, q.token, q.payload = "/v1/instance/deliveries/claim", w.token, object{"messages": ids}
	reply, err := w.send(ctx, q)
	if err != nil {
		return nil, err
	}
	attempt, _ := reply["attempt"].(object)
	attemptID, isID := canonical(attempt["id"])
	admittedText, _ := attempt["admitted_at"].(string)
	expiresText, _ := attempt["expires_at"].(string)
	admitted, isAdmitted := parseMoment(admittedText)
	expires, isExpires := parseMoment(expiresText)
	dispatch, isFlag := reply["dispatch"].(bool)
	rows, isList := reply["messages"].([]any)
	outcome, hasOutcome := attempt["outcome"]
	_, claimsRefusal := reply["refused"]
	reservation := expires.Sub(admitted)
	expected := 0
	if dispatch {
		expected = len(wanted)
	}
	if !isID || !isAdmitted || !isExpires || !isFlag || !isList || claimsRefusal || attempt["instance_id"] != w.instanceID ||
		reservation <= 0 || reservation > 30*time.Second || len(rows) != expected || dispatch && (!hasOutcome || outcome != nil) {
		return nil, codeError("REQUEST_UNCERTAIN")
	}
	messages, seen := make([]any, len(rows)), make([]string, len(rows))
	for i, row := range rows {
		fields, _ := row.(object)
		message, ok := claimedMessage(fields)
		if ok && bodies {
			ok = addBody(message, fields, bodyWire/len(rows))
		}
		if !ok {
			return nil, codeError("REQUEST_UNCERTAIN")
		}
		messages[i] = message
		seen[i], _ = message["id"].(string)
	}
	slices.Sort(seen)
	if dispatch && !slices.Equal(seen, wanted) {
		return nil, codeError("REQUEST_UNCERTAIN")
	}
	granted := object{
		"dispatch": dispatch, "attempt_id": attemptID, "messages": messages,
		"reservation_ms": float64(reservation.Microseconds()) / 1e6 * 1000, // rounded as Python does
	}
	if bodies {
		granted["admitted_at"] = formatMoment(admitted.UTC())
	}
	return granted, nil
}

func claimedMessage(row object) (object, bool) {
	id, isID := canonical(row["id"])
	room, isRoom := canonical(row["room_id"])
	text, _ := row["history_after"].(string)
	after, isCursor := parseCursor(text)
	kind, _ := row["kind"].(string)
	return object{"id": id, "room_id": room, "history_after": after, "kind": kind},
		isID && isRoom && isCursor && slices.Contains([]string{"question", "consultation", "reply"}, kind)
}

func addBody(message, row object, wire int) bool {
	body, _ := row["body"].(string)
	sender, _ := row["sender"].(object)
	session, hasSession := sender["session_id"] // null when an operator or a browser published the message
	_, isSession := canonical(session)
	principal, isPrincipal := canonical(sender["principal_id"])
	thread, isThread := canonical(row["thread_id"])
	createdText, _ := row["created_at"].(string)
	created, isCreated := parseMoment(createdText)
	if body == "" || !hasSession || session != nil && !isSession || !isPrincipal || !isThread || !isCreated {
		return false
	}
	message["body"], message["body_truncated"] = boundBody(body, wire)
	message["sender_session_id"], message["sender_principal_id"] = session, principal
	message["thread_id"], message["created_at"] = thread, formatMoment(created.UTC())
	// Absent without a stored role, and from an older server. A role that a notice cannot show does not refuse the claim.
	if role, _ := sender["role"].(string); roleField.MatchString(role) {
		message["sender_role"] = role
	}
	return true
}

// boundBody cuts a body between two characters, so that it fits the limit of a notice and its share of the frame.
func boundBody(body string, wire int) (text string, cut bool) {
	for i, char := range body {
		wire -= escapedLen(char)
		if i+utf8.RuneLen(char) > noticeBody || wire < 0 {
			return body[:i], true
		}
	}
	return body, false
}

// escapedLen is the length of a character in a JSON string that is ASCII.
func escapedLen(char rune) int {
	switch {
	case strings.ContainsRune("\"\\\b\f\n\r\t", char):
		return len(`\n`)
	case char > 0xFFFF:
		return len(`\ud83d\ude00`)
	case char < ' ' || char > '~':
		return len(`\u00e9`)
	}
	return 1
}

// receipts returns the receipts of the messages that this session sent, and its mute flag. It marks none.
func (w *worker) receipts(ctx context.Context, deadline time.Time) (object, error) {
	reply, err := w.request(ctx, call{path: "/v1/instance/receipts/feed", invalid: "INVALID_RESPONSE", deadline: deadline})
	if err != nil {
		return nil, err
	}
	rows, isList := reply["receipts"].([]any)
	muted, isFlag := reply["muted"].(bool)
	if !isList || !isFlag || len(rows) > receiptFeedLimit {
		return nil, codeError("INVALID_RESPONSE")
	}
	receipts, seen := make([]any, len(rows)), map[string]bool{}
	for i, row := range rows {
		fields, _ := row.(object)
		receipt, ok := receiptOf(fields)
		id, _ := receipt["id"].(string)
		if !ok || seen[id] {
			return nil, codeError("INVALID_RESPONSE")
		}
		receipts[i], seen[id] = receipt, true
	}
	return object{"receipts": receipts, "muted": muted}, nil
}

func receiptOf(row object) (object, bool) {
	id, isID := canonical(row["id"])
	message, isMessage := canonical(row["message_id"])
	recipient, isRecipient := canonical(row["recipient_session_id"])
	state, _ := row["state"].(string)
	harness, _ := row["recipient_harness"].(string)
	host, _ := row["recipient_host"].(string)
	text, _ := row["created_at"].(string)
	created, isCreated := parseMoment(text)
	if !isID || !isMessage || !isRecipient || !isCreated || state != "handed" && state != "acked" ||
		!principalPattern.MatchString(harness) || !principalPattern.MatchString(host) {
		return nil, false
	}
	return object{
		"id": id, "message_id": message, "state": state, "recipient_session_id": recipient,
		"recipient_harness": harness, "recipient_host": host, "created_at": formatMoment(created),
	}, true
}

// receiptsDelivered marks receipts that the parent has shown. A repeat is safe.
func (w *worker) receiptsDelivered(ctx context.Context, ids []string, deadline time.Time) (object, error) {
	asked := make([]any, len(ids))
	for i, id := range ids {
		asked[i] = id
	}
	reply, err := w.request(ctx, call{
		path: "/v1/instance/receipts/feed/delivered", payload: object{"receipts": asked}, deadline: deadline,
	})
	if err != nil {
		return nil, err
	}
	delivered, ok := reply["delivered"].([]any)
	seen := map[any]bool{}
	for _, value := range delivered {
		id, isID := canonical(value)
		ok = ok && isID && !seen[id] && slices.Contains(ids, id)
		seen[id] = true
	}
	if !ok {
		return nil, codeError("REQUEST_UNCERTAIN")
	}
	return object{"delivered": delivered}, nil
}

// arrived and delivered keep track of a grant that no parent can have shown (#599). It is unshown until its answer goes to the
// parent, and again while a status runs that comes next, because a parent shows nothing before it has that answer. At any other
// time the messages can have been shown, and another offer could show them twice.
func (w *worker) arrived(operation string) {
	w.unshown = ""
	if operation == "status" {
		w.unshown = w.granted
	}
	w.granted = ""
}

// delivered is called before the first byte of an answer goes out.
func (w *worker) delivered(operation string) {
	if operation == "claim" {
		w.granted = w.unshown
	}
	w.unshown = ""
}

// abandoned says that the parent has left a grant that it cannot have shown. A parent that is still there learns of the failure
// that ends the worker, and settles nothing twice.
func (w *worker) abandoned() bool { return w.unshown != "" && w.parentLeft() }

// leave ends the instance of a parent that has this much time left before it kills the worker. A grant that is unshown is first
// settled as deferred, so that the server offers its messages again: the end alone would make it uncertain. That is one try in a
// part of the time, and its failure changes nothing.
func (w *worker) leave(ctx context.Context, left time.Duration) error {
	abandoned := w.abandoned()
	discardRecord(w.directory, w.bootID) // first and once, as in end: a retry of the join can write a new record from here on
	if abandoned {
		_, _ = w.send(ctx, w.settlement(w.unshown, "deferred", "unknown", time.Now().Add(min(leftSettle, left/2))))
		w.unshown = ""
	}
	_, err := w.sendEnd(ctx)
	return err
}

// end drops the record and then ends the instance, with a time limit of its own. After the removal nothing new can find
// the credential, also when the request fails; the lease of the server then ends the instance.
func (w *worker) end(ctx context.Context) (object, error) {
	discardRecord(w.directory, w.bootID)
	return w.sendEnd(ctx)
}

func (w *worker) sendEnd(ctx context.Context) (object, error) {
	limited, cancel := context.WithTimeout(ctx, requestTime)
	defer cancel()
	reply, err := w.request(limited, call{path: "/v1/instance/end", payload: object{}})
	w.ended = err == nil
	return reply, err
}
