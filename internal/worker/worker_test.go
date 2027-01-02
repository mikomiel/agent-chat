package worker

import (
	"bufio"
	"context"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"maps"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

const (
	sessionID  = "00000000-0000-4000-8000-000000000001"
	instanceID = "00000000-0000-4000-8000-000000000002"
	attemptID  = "00000000-0000-4000-8000-000000000003"
	messageID  = "00000000-0000-4000-8000-000000000004"

	binding = `"session_id":"` + sessionID + `","instance_id":"` + instanceID + `"`
	settled = `{"instance_id":"` + instanceID + `","id":"` + attemptID + `","outcome":"deferred","reason":"unknown"}`
	empty   = `{` + binding + `,"messages":[]}`

	heartbeatFrame = `{"id":1,"op":"heartbeat","state":{"native_state":"idle","stopped":false,"plan_mode":false}}`
	heartbeatReply = `{` + binding + `,"native_state":"idle","stopped":false,"plan_mode":false,"heartbeat_at":"x"}`
	pendingFrame   = `{"id":1,"op":"pending"}`
	statusFrame    = `{"id":1,"op":"status"}`
	claimFrame     = `{"id":1,"op":"claim","key":"` + boot + `","messages":["` + messageID + `"]}`
	settleFrame    = `{"id":1,"op":"settle","attempt":"` + attemptID + `","result":{"outcome":"deferred","reason":"unknown"}}`
)

// noAnswer is a failure after which the request may have been applied.
var noAnswer = unansweredError{"REQUEST_UNCERTAIN"}

func grantReply(dispatch bool) string {
	outcome, messages := `"deferred"`, `[]`
	if dispatch {
		outcome = `null`
		messages = `[{"id":"` + messageID + `","room_id":"` + sessionID + `","history_after":"1","kind":"reply"}]`
	}
	return fmt.Sprintf(`{"attempt":{"id":%q,"instance_id":%q,"outcome":%s,"admitted_at":"2026-01-02T03:04:05Z",`+
		`"expires_at":"2026-01-02T03:04:35Z"},"dispatch":%t,"messages":%s}`, attemptID, instanceID, outcome, dispatch, messages)
}

func decoded(t *testing.T, text string) object {
	t.Helper()
	value, err := decodeObject([]byte(text))
	if err != nil {
		t.Fatalf("%s: %v", text, err)
	}
	return value
}

// step is the answer to one request: a JSON reply or a failure, after some time.
type step struct {
	after time.Duration
	reply string
	err   error
}

// joinedWorker answers its requests with these steps, in their order. sent gets the last part of each path and the time
// of the request. A request ends as in the client: with ctx, or at its deadline.
func joinedWorker(t *testing.T, steps ...step) (w *worker, sent *[]string) {
	start := time.Now()
	sent = new([]string)
	w = &worker{
		parentLeft: func() bool { return false }, sessionID: sessionID, instanceID: instanceID, token: token, joined: true,
		directory: "/nonexistent", bootID: boot, redactor: newRedactor(token),
		pendingDelay: pendingDelay, failingSince: map[string]time.Time{},
	}
	w.send = func(ctx context.Context, q call) (map[string]any, error) {
		*sent = append(*sent, q.path[strings.LastIndex(q.path, "/")+1:]+" "+time.Since(start).String())
		if len(steps) == 0 {
			t.Fatalf("no answer for %s", q.path)
		}
		next := steps[0]
		steps = steps[1:]
		left := q.left()
		if left < q.submit {
			return nil, codeError("CLI_INTERRUPTED")
		}
		select {
		case <-time.After(min(left, next.after)):
			if left < next.after {
				return nil, codeError("CLI_INTERRUPTED")
			}
		case <-ctx.Done():
			return nil, noAnswer
		}
		if next.err != nil {
			return nil, next.err
		}
		return decoded(t, next.reply), nil
	}
	return w, sent
}

// ask runs one frame with the time limit of a request.
func ask(t *testing.T, w *worker, frame string) string {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), requestTime)
	defer cancel()
	return show(t)(w.run(ctx, decoded(t, frame)))
}

// show is a result as JSON, or the code of a failure.
func show(t *testing.T) func(object, error) string {
	return func(result object, err error) string {
		t.Helper()
		if err != nil {
			return "failed: " + err.Error()
		}
		text, err := json.Marshal(result, json.Deterministic(true))
		if err != nil {
			t.Fatal(err)
		}
		return string(text)
	}
}

func equal(t *testing.T, name string, got, want any) {
	t.Helper()
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Errorf("%s: got %v, want %v", name, got, want)
	}
}

// The limits that the parts of the product share. The other side of each is a package's worker module or hook, or the client.
func TestWorkerParity(t *testing.T) {
	core := readSource(t, "integrations", "shared", "worker-core.js")
	hook := readSource(t, "integrations", "claude-code", "lib", "hook.js")
	receiver := readSource(t, "integrations", "claude-code", "lib", "receiver.js")
	client := readPython(t, "instance_client.py")
	milliseconds := func(source, name string) time.Duration {
		value, err := strconv.Atoi(strings.ReplaceAll(matchOne(t, source, `(?m)^const `+name+` = ([\d_]+)\b`), "_", ""))
		if err != nil {
			t.Fatal(err)
		}
		return time.Duration(value) * time.Millisecond
	}
	equal(t, "request", requestTime, milliseconds(core, "WORKER_MS"))
	equal(t, "frame", strconv.Itoa(maxFrame>>10), matchOne(t, core, `(?m)^const MAX_FRAME = (\d+) \* 1024$`))
	equal(t, "capabilities", capabilities, []string{
		matchOne(t, core, `(?m)^const CANCEL_CAPABILITY = "(.+)"$`), matchOne(t, core, `(?m)^const BUDGET_CAPABILITY = "(.+)"$`),
	})
	equal(t, "lease", strconv.Itoa(int(leaseTime.Seconds())), matchOne(t, readPython(t, "contract.py"), `(?m)^LEASE_SECONDS = (\d+)$`))
	equal(t, "body", noticeBody, matchOne(t, client, `(?m)^NOTICE_BODY_BYTES = (\d+)$`))
	equal(t, "bodies", strconv.Itoa(bodyWire>>10), matchOne(t, client, `(?m)^IPC_BODY_WIRE_BYTES = (\d+) \* 1024$`))
	// A receipts request holds the one request of the worker for its whole deadline. The hook behind it then still needs the
	// time of a claim, and a second for its own pending read.
	if most := milliseconds(hook, "PATIENCE_MS") - milliseconds(receiver, "CLAIM_MARGIN_MS") - time.Second; receiptTime > most {
		t.Errorf("receipts: %v is more than the %v that a hook can wait", receiptTime, most)
	}
}

func TestPendingBackoff(t *testing.T) {
	second := func(at float64) time.Duration { return time.Duration(at * float64(time.Second)) }
	run := func(t *testing.T, w *worker, start time.Time, at float64, frame, want string) {
		time.Sleep(time.Until(start.Add(second(at))))
		equal(t, fmt.Sprint(at), ask(t, w, frame), want)
	}
	const none = `{"messages":[]}`
	t.Run("2, 4, 8 and 8 seconds", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			start := time.Now()
			w, sent := joinedWorker(t, slices.Repeat([]step{{reply: empty}}, 5)...)
			for _, at := range []float64{0, 1.99, 2, 3.99, 5.99, 6, 7, 13.99, 14, 15.99, 21.99, 22} {
				run(t, w, start, at, pendingFrame, none)
			}
			equal(t, "requests", *sent, "[pending 0s pending 2s pending 6s pending 14s pending 22s]")
		})
	})
	t.Run("messages and a changed heartbeat start it again", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			start := time.Now()
			some := `{` + binding + `,"messages":["` + messageID + `"]}`
			w, sent := joinedWorker(t, step{reply: heartbeatReply}, step{reply: empty}, step{reply: heartbeatReply},
				step{reply: empty}, step{reply: some}, step{reply: empty}, step{reply: strings.Replace(heartbeatReply, "idle", "busy", 1)},
				step{reply: empty})
			run(t, w, start, 0, heartbeatFrame, show(t)(decoded(t, heartbeatReply), nil))
			run(t, w, start, 0, pendingFrame, none)
			run(t, w, start, 1, heartbeatFrame, show(t)(decoded(t, heartbeatReply), nil)) // the same state
			run(t, w, start, 1, pendingFrame, none)
			run(t, w, start, 2, pendingFrame, none)
			run(t, w, start, 6, pendingFrame, `{"messages":["`+messageID+`"]}`)
			run(t, w, start, 6, pendingFrame, none)
			busy := strings.Replace(heartbeatReply, "idle", "busy", 1)
			run(t, w, start, 7, strings.Replace(heartbeatFrame, "idle", "busy", 1), show(t)(decoded(t, busy), nil))
			run(t, w, start, 7, pendingFrame, none)
			equal(t, "requests", *sent,
				"[heartbeat 0s pending 0s heartbeat 1s pending 2s pending 6s pending 6s heartbeat 7s pending 7s]")
		})
	})
	t.Run("a refusal is no empty answer", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			w, sent := joinedWorker(t, step{err: codeError("DELIVERY_DISABLED")}, step{reply: empty})
			equal(t, "first", ask(t, w, pendingFrame), `{"refused":"DELIVERY_DISABLED"}`)
			equal(t, "second", ask(t, w, pendingFrame), none)
			equal(t, "requests", len(*sent), 2)
		})
	})
}

// An operation may fail for less than the lease, until it succeeds. The other operation does not count.
func TestLeaseStreak(t *testing.T) {
	for _, c := range []struct {
		operation, frame, reply, other, otherReply string
		tolerated, fatal                           []codeError
	}{
		{"pending", pendingFrame, `{` + binding + `,"messages":["` + messageID + `"]}`, heartbeatFrame, heartbeatReply,
			pendingOutage, []codeError{"REQUEST_UNCERTAIN", "UNAUTHENTICATED", "INVALID_RESPONSE"}},
		{"heartbeat", heartbeatFrame, heartbeatReply, pendingFrame, `{` + binding + `,"messages":["` + messageID + `"]}`,
			heartbeatOutage, []codeError{"STALE_INSTANCE", "INVALID_RESPONSE", "NOT_FOUND"}},
		{"status", statusFrame, `{` + binding + `}`, heartbeatFrame, heartbeatReply,
			pendingOutage, []codeError{"REQUEST_UNCERTAIN", "STALE_INSTANCE", "INVALID_RESPONSE"}},
	} {
		for _, code := range c.tolerated {
			t.Run(c.operation+" "+string(code), func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					down, soft := step{err: code}, `{"refused":"`+string(code)+`"}`
					w, _ := joinedWorker(t, down, step{reply: c.reply}, down, step{reply: c.otherReply}, down, down)
					equal(t, "first failure", ask(t, w, c.frame), soft)
					time.Sleep(leaseTime - time.Nanosecond)
					ask(t, w, c.frame) // a success ends the streak
					equal(t, "a new streak", ask(t, w, c.frame), soft)
					ask(t, w, c.other)
					time.Sleep(leaseTime - time.Nanosecond)
					equal(t, "just inside the lease", ask(t, w, c.frame), soft)
					time.Sleep(time.Nanosecond)
					equal(t, "at the lease", ask(t, w, c.frame), "failed: "+string(code))
				})
			})
		}
		for _, code := range c.fatal {
			w, _ := joinedWorker(t, step{err: code})
			equal(t, c.operation, ask(t, w, c.frame), "failed: "+string(code))
		}
	}
}

// A status is asked only after a grant, so brief outages can lie far apart with only claims between them.
func TestAnsweredClaimEndsTheStreakOfStatus(t *testing.T) {
	const soft = `{"refused":"SERVICE_UNAVAILABLE"}`
	down := step{err: codeError("SERVICE_UNAVAILABLE")}
	for name, c := range map[string]struct {
		claim step
		want  string
	}{
		"granted":     {step{reply: grantReply(true)}, soft},
		"refused":     {step{err: codeError("DELIVERY_BACKOFF")}, soft},
		"not claimed": {step{}, "failed: SERVICE_UNAVAILABLE"},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				steps := []step{down, c.claim, down}
				if c.claim == (step{}) {
					steps = []step{down, down}
				}
				w, _ := joinedWorker(t, steps...)
				equal(t, "first failure", ask(t, w, statusFrame), soft)
				time.Sleep(leaseTime)
				if c.claim != (step{}) {
					ask(t, w, claimFrame)
				}
				equal(t, "after the lease", ask(t, w, statusFrame), c.want)
			})
		})
	}
}

// An answer that breaks the protocol is no outage.
func TestStatusOfAnotherBinding(t *testing.T) {
	for _, reply := range []string{
		`{"session_id":"` + sessionID + `","instance_id":"` + messageID + `"}`, `{` + binding + `,"refused":"TRANSPORT_UNAVAILABLE"}`,
	} {
		w, _ := joinedWorker(t, step{reply: reply})
		equal(t, reply, ask(t, w, statusFrame), "failed: INVALID_RESPONSE")
	}
}

func TestStopIsNoOutage(t *testing.T) {
	for _, frame := range []string{pendingFrame, heartbeatFrame, statusFrame, `{"id":1,"op":"receipts"}`} {
		w, _ := joinedWorker(t, step{after: time.Hour})
		ctx, cancel := context.WithCancel(t.Context())
		cancel()
		equal(t, frame, show(t)(w.run(ctx, decoded(t, frame))), "failed: REQUEST_UNCERTAIN")
	}
}

func TestSettleTries(t *testing.T) {
	const result = `{"attempt_id":"` + attemptID + `","outcome":"deferred","reason":"unknown"}`
	lost := step{after: 3 * time.Second, err: noAnswer}
	for _, c := range []struct {
		name, want, sent string
		steps            []step
	}{
		{"the repeat is answered", result, "[result 0s result 3.5s]", []step{lost, {reply: settled}}},
		// 19 s is the end of the tries. The sixth starts at 17.5 s and is cut there.
		{"no answer", "failed: REQUEST_UNCERTAIN",
			"[result 0s result 3.5s result 7s result 10.5s result 14s result 17.5s]", slices.Repeat([]step{lost}, 6)},
		{"no time for a pause", "failed: SERVICE_UNAVAILABLE", "[result 0s]",
			[]step{{after: 18500 * time.Millisecond, err: unansweredError{"SERVICE_UNAVAILABLE"}}}},
		{"any answer is final", "failed: REQUEST_UNCERTAIN", "[result 0s]", []step{{err: noAnswer.codeError}}},
		{"refusal", `{"refused":"DELIVERY_CLOSED"}`, "[result 0s result 3.5s]", []step{lost, {err: codeError("DELIVERY_CLOSED")}}},
		{"another attempt", "failed: REQUEST_UNCERTAIN", "[result 0s]",
			[]step{{reply: strings.Replace(settled, attemptID, messageID, 1)}}},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, sent := joinedWorker(t, c.steps...)
				equal(t, "result", ask(t, w, settleFrame), c.want)
				equal(t, "requests", *sent, c.sent)
			})
		})
	}
}

func TestClaimBudget(t *testing.T) {
	const (
		uncertain = "failed: REQUEST_UNCERTAIN"
		backoff   = `{"refused":"DELIVERY_BACKOFF"}`
	)
	granted := show(t)(object{"dispatch": true, "attempt_id": attemptID, "reservation_ms": 30000, "messages": []any{
		object{"id": messageID, "room_id": sessionID, "history_after": "1", "kind": "reply"},
	}}, nil)
	grant, replayed := step{reply: grantReply(true)}, step{reply: grantReply(false)}
	lost := func(after time.Duration) step { return step{after: after, err: noAnswer} }
	never := func(int) bool { return false }
	for _, c := range []struct {
		name, budget string
		steps        []step
		left         func(asked int) bool // the parent left, by the number of the question
		want, sent   string
	}{
		{"no budget", "", []step{lost(0)}, never, uncertain, "[claim 0s]"},
		// 4.5 s are the 3.5 s for the repeat and the 1 s for its settlement.
		{"budget just too small", `,"budget_ms":4499`, []step{lost(0)}, never, uncertain, "[claim 0s]"},
		{"smallest budget", `,"budget_ms":4500`, []step{lost(0), grant}, never, granted, "[claim 0s claim 0s]"},
		{"budget used by the first try", `,"budget_ms":7499`, []step{lost(3 * time.Second)}, never, uncertain, "[claim 0s]"},
		{"budget left after the first try", `,"budget_ms":7500`, []step{lost(3 * time.Second), grant}, never, granted, "[claim 0s claim 3s]"},
		{"budget above the limit of a request", `,"budget_ms":99999999999999999999`, []step{lost(14500 * time.Millisecond), grant}, never,
			granted, "[claim 0s claim 14.5s]"},
		{"limit of a request", `,"budget_ms":20000`, []step{lost(14501 * time.Millisecond)}, never, uncertain, "[claim 0s]"},
		{"any answer is final", `,"budget_ms":8000`, []step{{err: noAnswer.codeError}}, never, uncertain, "[claim 0s]"},
		{"refusal of the repeat", `,"budget_ms":8000`, []step{lost(0), {err: codeError("WAKE_LIMIT")}}, never,
			`{"refused":"WAKE_LIMIT"}`, "[claim 0s claim 0s]"},
		{"the repeat is cut where the settlement starts", `,"budget_ms":4500`, []step{lost(0), {after: time.Hour}}, never,
			uncertain, "[claim 0s claim 0s]"},
		{"the first try was applied", `,"budget_ms":8000`, []step{lost(0), replayed, {reply: settled}}, never, backoff,
			"[claim 0s claim 0s result 0s]"},
		{"its settlement is refused", `,"budget_ms":8000`, []step{lost(0), replayed, {err: codeError("DELIVERY_CLOSED")}}, never,
			`{"refused":"DELIVERY_CLOSED"}`, "[claim 0s claim 0s result 0s]"},
		{"its settlement ends with the budget", `,"budget_ms":4500`,
			[]step{lost(0), {after: 3400 * time.Millisecond, reply: grantReply(false)}, {after: time.Hour}}, never, uncertain,
			"[claim 0s claim 0s result 3.4s]"},
		{"the parent left before the repeat", `,"budget_ms":8000`, []step{lost(0)}, func(int) bool { return true }, uncertain, "[claim 0s]"},
		{"the parent left during the repeat", `,"budget_ms":8000`, []step{lost(0), grant, {reply: settled}},
			func(asked int) bool { return asked > 1 }, backoff, "[claim 0s claim 0s result 0s]"},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, sent := joinedWorker(t, c.steps...)
				asked := 0
				w.parentLeft = func() bool { asked++; return c.left(asked) }
				send, claims := w.send, 0
				w.send = func(ctx context.Context, q call) (map[string]any, error) {
					if q.idempotencyKey != "" {
						claims++
						equal(t, "submit limit", q.submit, []time.Duration{0, claimSubmit}[claims-1])
					}
					return send(ctx, q)
				}
				frame := `{"id":1,"op":"claim","key":"` + boot + `","messages":["` + messageID + `"]` + c.budget + `}`
				equal(t, "result", ask(t, w, frame), c.want)
				equal(t, "requests", *sent, c.sent)
			})
		})
	}
}

// The states of SIGUSR1. The conformance suite sends the real signal.
func TestCancel(t *testing.T) {
	const (
		receiptsFrame = `{"id":1,"op":"receipts"}`
		fed           = `{` + binding + `,"receipts":[],"muted":true}`
		cancelled     = `{"refused":"CLI_INTERRUPTED"}`
		answered      = `{"muted":true,"receipts":[]}`
	)
	begin := func(t *testing.T, w *worker, frame string) string {
		w.cancels.begin(strings.Contains(frame, "receipts"))
		return ask(t, w, frame)
	}
	synctest.Test(t, func(t *testing.T) {
		held, status := step{after: time.Hour}, `{"id":1,"op":"status"}`
		w, sent := joinedWorker(t, held, step{reply: fed}, step{reply: `{` + binding + `}`}, step{reply: fed}, held)
		start := time.Now()
		go func() {
			time.Sleep(time.Second)
			w.cancels.signal()
			w.cancels.signal() // a second one changes nothing
		}()
		equal(t, "running", begin(t, w, receiptsFrame), cancelled)
		equal(t, "ended after", time.Since(start), time.Second)
		w.cancels.signal()
		equal(t, "late", begin(t, w, receiptsFrame), answered)
		w.cancels.signal() // late too, and another request comes next
		begin(t, w, status)
		w.cancels.signal()
		w.cancels.signal()
		equal(t, "remembered", begin(t, w, receiptsFrame), cancelled)
		equal(t, "remembered once", begin(t, w, receiptsFrame), answered)
		start = time.Now()
		equal(t, "deadline", begin(t, w, receiptsFrame), cancelled)
		equal(t, "deadline after", time.Since(start), receiptTime)
		equal(t, "requests", len(*sent), 5)
	})
	w, _ := joinedWorker(t, step{reply: `{` + binding + `}`}, step{reply: fed})
	w.cancels.signal()
	begin(t, w, `{"id":1,"op":"status"}`)
	equal(t, "forgotten", begin(t, w, receiptsFrame), answered)
}

// count passes a mark on without a wait, also one that nobody asked for.
func TestCountMarks(t *testing.T) {
	c := cancels{marked: make(chan struct{}, 1)}
	signals := make(chan os.Signal, 3)
	signals <- markSignal
	signals <- markSignal
	signals <- cancelSignal
	close(signals)
	c.count(signals)
	if len(c.marked) != 1 || !c.latched {
		t.Errorf("%d marks, latched: %v", len(c.marked), c.latched)
	}
}

// Each frame has its own 20 s, also for its reply, and the worker waits 90 s for the next one.
func TestServeLimits(t *testing.T) {
	const (
		status = `{"id":0,"op":"status"}` + "\n"
		timeUp = "context deadline exceeded"
	)
	reply := step{reply: `{` + binding + `}`}
	for _, c := range []struct {
		name     string
		steps    []step
		parent   func(io.WriteCloser)
		replies  int // that the parent reads
		sequence int
		want     string
		after    time.Duration
	}{
		{"no first frame", nil, func(io.WriteCloser) {}, 0, 0, timeUp, requestTime},
		{"part of the first frame", nil, func(p io.WriteCloser) { io.WriteString(p, "{") }, 0, 0, timeUp, requestTime},
		{"idle", []step{reply}, func(p io.WriteCloser) {
			time.Sleep(19 * time.Second)
			io.WriteString(p, status)
		}, 1, 1, timeUp, 19*time.Second + idleTime},
		{"the parent does not read", []step{reply}, func(p io.WriteCloser) {
			time.Sleep(19 * time.Second)
			io.WriteString(p, status)
		}, 0, 0, timeUp, requestTime},
		{"the parent stops reading later", []step{reply, reply}, func(p io.WriteCloser) {
			io.WriteString(p, status)
			time.Sleep(50 * time.Second)
			io.WriteString(p, `{"id":1,"op":"status"}`+"\n")
		}, 1, 1, timeUp, 50*time.Second + requestTime},
		{"a frame at the end of the idle time", []step{reply, reply}, func(p io.WriteCloser) {
			io.WriteString(p, status)
			time.Sleep(89 * time.Second)
			io.WriteString(p, `{"id":1,"op":"status","extra":1}`+"\n")
		}, 1, 1, "INVALID_REQUEST", 89 * time.Second},
		{"a tolerated outage that uses the whole limit", []step{reply, {after: time.Hour}}, func(p io.WriteCloser) {
			io.WriteString(p, status)
			time.Sleep(time.Minute)
			io.WriteString(p, heartbeatFrame+"\n")
			time.Sleep(30 * time.Second)
			p.Close()
		}, 2, 2, "", 90 * time.Second},
		{"closed", []step{reply}, func(p io.WriteCloser) {
			io.WriteString(p, status)
			p.Close()
		}, 1, 1, "", 0},
		{"wrong number", nil, func(p io.WriteCloser) { io.WriteString(p, `{"id":1,"op":"status"}`+"\n") }, 0, 0,
			"INVALID_REQUEST", 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, _ := joinedWorker(t, c.steps...)
				input, toWorker := io.Pipe()
				fromWorker, output := io.Pipe()
				var parent sync.WaitGroup
				parent.Go(func() { c.parent(toWorker) })
				replies := 0
				parent.Go(func() {
					for lines := bufio.NewScanner(fromWorker); replies < c.replies && lines.Scan(); {
						replies++
					}
				})
				start := time.Now()
				sequence, err := w.serve(t.Context(), bufio.NewReaderSize(input, maxFrame), output)
				took, text := time.Since(start), ""
				if err != nil {
					text = err.Error()
				}
				errors.Join(input.Close(), fromWorker.Close()) // ends every goroutine; they have no error to give
				parent.Wait()
				equal(t, "sequence", sequence, c.sequence)
				equal(t, "end", text, c.want)
				equal(t, "after", took, c.after)
				equal(t, "replies", replies, c.replies)
			})
		})
	}
}

func TestReadFrame(t *testing.T) {
	padded := func(size int) string { return `{"id":1}` + strings.Repeat(" ", size-len(`{"id":1}`)-1) + "\n" }
	const invalid = "INVALID_REQUEST"
	for _, c := range []struct{ name, input, want string }{
		{"one", "{\"id\":1}\n", ""},
		{"largest", padded(maxFrame), ""},
		{"too large", padded(maxFrame + 1), invalid},
		{"end", "", "EOF"},
		{"cut", `{"id":1}`, invalid},
		{"empty line", "\n", invalid},
		{"list", "[]\n", invalid},
		{"not UTF-8", "{\"a\":\"\xff\"}\n", invalid},
		{"half a surrogate pair", `{"a":"\ud800"}` + "\n", invalid},
	} {
		_, err := readFrame(bufio.NewReaderSize(strings.NewReader(c.input), maxFrame))
		got := ""
		if err != nil {
			got = err.Error()
		}
		equal(t, c.name, got, c.want)
	}
}

// The expected text is that of json.dumps.
func TestEncode(t *testing.T) {
	line, err := encode(object{"a": []any{"\u017c\x7f\U0001f600<&>\u2028\n\x01", nil, true}})
	if err != nil {
		t.Fatal(err)
	}
	equal(t, "line", string(line), `{"a": ["\u017c\u007f\ud83d\ude00<&>\u2028\n\u0001", null, true]}`+"\n")
	overhead := len("{\"a\": \"\"}\n")
	if line, err := encode(object{"a": strings.Repeat("x", maxFrame-overhead)}); err != nil || len(line) != maxFrame {
		t.Errorf("largest frame: %d bytes, %v", len(line), err)
	}
	if _, err := encode(object{"a": strings.Repeat("x", maxFrame-overhead+1)}); err != codeError("INVALID_RESPONSE") {
		t.Errorf("a frame over the limit: %v", err)
	}
}

func TestBoundBody(t *testing.T) {
	for _, c := range []struct {
		name, body string
		wire, keep int // keep: the bytes that stay
	}{
		{"whole", strings.Repeat("a", noticeBody), bodyWire, noticeBody},
		{"too long", strings.Repeat("a", noticeBody+1), bodyWire, noticeBody},
		{"between characters", strings.Repeat("a", noticeBody-1) + "\u017c", bodyWire, noticeBody - 1},
		{"escaped characters", strings.Repeat("\u017c", 10), 6 * 3, 2 * 3},
		{"pairs", strings.Repeat("\U0001f600", 10), 12*2 + 11, 4 * 2},
		{"short escapes", strings.Repeat("\n", 10), 5, 2},
		{"delete", strings.Repeat("\x7f", 10), 13, 2},
	} {
		text, cut := boundBody(c.body, c.wire)
		if text != c.body[:c.keep] || cut != (c.keep < len(c.body)) {
			t.Errorf("%s: %d bytes, cut: %v, want %d bytes", c.name, len(text), cut, c.keep)
		}
	}
}

func TestHeartbeatWakeReadyAndOldServerFallback(t *testing.T) {
	const (
		wakeTrueFrame  = `{"id":1,"op":"heartbeat","state":{"native_state":"idle","stopped":false,"plan_mode":false,"wake_ready":true}}`
		wakeFalseFrame = `{"id":2,"op":"heartbeat","state":{"native_state":"idle","stopped":false,"plan_mode":false,"wake_ready":false}}`
		wakeTrueReply  = `{` + binding + `,"native_state":"idle","stopped":false,"plan_mode":false,"wake_ready":true,"heartbeat_at":"x"}`
	)
	t.Run("echoes wake_ready on new server", func(t *testing.T) {
		w, _ := joinedWorker(t, step{reply: wakeTrueReply})
		equal(t, "reply", ask(t, w, wakeTrueFrame), show(t)(decoded(t, wakeTrueReply), nil))
	})
	t.Run("refuses missing or mismatched wake_ready echo", func(t *testing.T) {
		for _, reply := range []string{
			heartbeatReply,
			strings.Replace(wakeTrueReply, `"wake_ready":true`, `"wake_ready":false`, 1),
		} {
			w, _ := joinedWorker(t, step{reply: reply})
			equal(t, reply, ask(t, w, wakeTrueFrame), "failed: INVALID_RESPONSE")
		}
	})
	t.Run("retries once without wake_ready on 422 from an older server and caches fallback", func(t *testing.T) {
		var payloads []object
		w, _ := joinedWorker(t)
		w.send = func(_ context.Context, q call) (map[string]any, error) {
			payloads = append(payloads, maps.Clone(q.payload))
			if _, hasWake := q.payload["wake_ready"]; hasWake {
				return nil, codeError("INVALID_REQUEST")
			}
			return decoded(t, heartbeatReply), nil
		}
		equal(t, "first", ask(t, w, wakeTrueFrame), show(t)(decoded(t, heartbeatReply), nil))
		equal(t, "second", ask(t, w, wakeFalseFrame), show(t)(decoded(t, heartbeatReply), nil))
		equal(t, "calls", len(payloads), 3)
		if _, has := payloads[0]["wake_ready"]; !has {
			t.Error("first attempt did not send wake_ready")
		}
		if _, has := payloads[1]["wake_ready"]; has {
			t.Error("fallback attempt still sent wake_ready")
		}
		if _, has := payloads[2]["wake_ready"]; has {
			t.Error("cached fallback still sent wake_ready")
		}
	})
}

func TestPlainPath(t *testing.T) {
	for given, want := range map[string]string{"/": "/", "/a//b/./c/": "/a/b/c", "/a/../b": "/a/../b",
		"//a//b": "//a/b", "///a": "/a", "//": "//"} {
		equal(t, given, plainPath(given), want)
	}
}

// No frame and no reply may crash the worker, or give the parent a refusal that the server wrote.
func FuzzRun(f *testing.F) {
	for _, frame := range []string{heartbeatFrame, pendingFrame, settleFrame, `{"id":1,"op":"receipts"}`,
		`{"id":1,"op":"pending","bodies":true}`, `{"id":1,"op":"receipts_delivered","receipts":["` + messageID + `"]}`,
		`{"id":1,"op":"claim","key":"` + boot + `","messages":["` + messageID + `"],"bodies":true}`} {
		for _, reply := range []string{heartbeatReply, empty, settled, grantReply(true), `{` + binding + `,"refused":"NOT_FOUND"}`} {
			f.Add([]byte(frame), []byte(reply))
		}
	}
	f.Fuzz(func(t *testing.T, frame, reply []byte) {
		request, err := decodeObject(frame)
		answer, invalid := decodeObject(reply)
		if err != nil || invalid != nil {
			return
		}
		w, _ := joinedWorker(t)
		w.send = func(context.Context, call) (map[string]any, error) { return answer, nil }
		ctx, cancel := context.WithTimeout(t.Context(), requestTime)
		defer cancel()
		result, err := w.run(ctx, request)
		if err != nil {
			return
		}
		if code, refused := result["refused"]; refused && code != "INVALID_RESPONSE" && code != "REQUEST_UNCERTAIN" {
			t.Errorf("refused: %v", code)
		}
		if _, err := encode(object{"result": w.redactor.redact(result)}); err != nil {
			t.Errorf("%v", err)
		}
	})
}
