package worker

import (
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	session  = "00000000-0000-4000-8000-000000000001"
	instance = "00000000-0000-4000-8000-000000000002"
	room     = "00000000-0000-4000-8000-000000000003"
	attempt  = "00000000-0000-4000-8000-000000000004"
	message1 = "00000000-0000-4000-8000-000000000005"
	boot     = "00000000-0000-4000-8000-000000000006"
)

// fake answers the join itself, and every other path from the script: the first entry of a path is used up first.
type fake struct {
	sync.Mutex
	script map[string][]any // an object, a status with an empty body, or a func
	seen   []string
	keys   []string
}

func (f *fake) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	io.ReadAll(r.Body)
	if r.URL.Path == "/v1/sessions" {
		respond(w, object{"session_id": session, "instance_id": instance, "room_id": room, "host": "synthetic", "harness": "claude"})
		return
	}
	f.Lock()
	f.seen = append(f.seen, r.URL.Path)
	if key := r.Header.Get("Idempotency-Key"); key != "" {
		f.keys = append(f.keys, key)
	}
	steps := f.script[r.URL.Path]
	var step any = object{}
	if len(steps) > 0 {
		step = steps[0]
		if len(steps) > 1 {
			f.script[r.URL.Path] = steps[1:]
		}
	}
	f.Unlock()
	switch step := step.(type) {
	case int:
		w.WriteHeader(step)
	case func(*http.Request):
		step(r)
		panic(http.ErrAbortHandler)
	case object:
		full := object{"session_id": session, "instance_id": instance}
		for name, value := range step {
			full[name] = value
		}
		respond(w, full)
	}
}

func respond(w http.ResponseWriter, value object) {
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(value)
}

func (f *fake) count(path string) int {
	f.Lock()
	defer f.Unlock()
	return len(slices.DeleteFunc(slices.Clone(f.seen), func(seen string) bool { return seen != path }))
}

const (
	claimPath  = "/v1/instance/deliveries/claim"
	settlePath = "/v1/instance/deliveries/" + attempt + "/result"
	beatPath   = "/v1/instance/heartbeat"
	feedPath   = "/v1/instance/receipts/feed"
)

func joined(t *testing.T, script map[string][]any, start func(http.Handler) *httptest.Server) (*Worker, *fake) {
	t.Helper()
	server := &fake{script: script}
	listener := start(server)
	listener.Config.ErrorLog = log.New(io.Discard, "", 0)
	t.Cleanup(listener.Close)
	directory := filepath.Join(t.TempDir(), "binding")
	if err := os.Mkdir(directory, 0o700); err != nil {
		t.Fatal(err)
	}
	w := &Worker{}
	if _, err := w.Do(t.Context(), object{
		"op": "join", "enabled": true, "directory": directory, "native_session_id": "native", "boot_id": boot,
		"server_origin": listener.URL, "host_token": strings.Repeat("a", 64), "harness": "claude",
	}); err != nil {
		t.Fatal(err)
	}
	return w, server
}

func granted(dispatch bool) object {
	at := time.Now().UTC()
	messages := []any{}
	if dispatch {
		messages = append(messages, object{"id": message1, "room_id": room, "history_after": "7", "kind": "question"})
	}
	return object{"dispatch": dispatch, "messages": messages, "attempt": object{
		"id": attempt, "instance_id": instance, "outcome": nil,
		"admitted_at": at.Format(time.RFC3339Nano), "expires_at": at.Add(25 * time.Second).Format(time.RFC3339Nano),
	}}
}

func claiming(budget any) object {
	frame := object{"op": "claim", "key": boot, "messages": []any{message1}}
	if budget != nil {
		frame["budget_ms"] = budget
	}
	return frame
}

func code(err error) string {
	var known *Error
	if errors.As(err, &known) {
		return known.Code
	}
	return ""
}

func TestClaimWithNoAnswerIsSentOnceMoreInsideItsBudget(t *testing.T) {
	w, server := joined(t, map[string][]any{claimPath: {502, granted(true)}}, httptest.NewServer)
	result, err := w.Do(t.Context(), claiming(8000))
	if err != nil || result.(object)["dispatch"] != true {
		t.Fatal(result, err)
	}
	if len(server.keys) != 2 || server.keys[0] != server.keys[1] {
		t.Fatal(server.keys)
	}
}

func TestClaimWithoutTimeForARepeatIsSentOnce(t *testing.T) {
	for _, budget := range []any{nil, 0, 4400} {
		w, server := joined(t, map[string][]any{claimPath: {502, granted(true)}}, httptest.NewServer)
		if _, err := w.Do(t.Context(), claiming(budget)); code(err) != "REQUEST_UNCERTAIN" || server.count(claimPath) != 1 {
			t.Fatal(budget, err, server.seen)
		}
	}
}

func TestClaimThatHadCommittedIsDeferred(t *testing.T) {
	recorded := object{"id": attempt, "outcome": "deferred", "reason": "unknown"}
	w, server := joined(t, map[string][]any{claimPath: {502, granted(false)}, settlePath: {recorded}}, httptest.NewServer)
	result, err := w.Do(t.Context(), claiming(8000))
	if err != nil || result.(object)["refused"] != "DELIVERY_BACKOFF" || server.count(settlePath) != 1 {
		t.Fatal(result, err, server.seen)
	}
}

func TestClaimIsNotRepeatedForAParentThatLeft(t *testing.T) {
	w, server := joined(t, map[string][]any{claimPath: {502, granted(true)}}, httptest.NewServer)
	w.Abandoned = func() bool { return true }
	if _, err := w.Do(t.Context(), claiming(8000)); err == nil || server.count(claimPath) != 1 {
		t.Fatal(err, server.seen)
	}
}

func TestEmptyPendingIsAnsweredFromTheBackoff(t *testing.T) {
	path := "/v1/instance/deliveries/pending"
	state := object{"native_state": "idle", "stopped": false, "plan_mode": false}
	beat := object{"native_state": "idle", "stopped": false, "plan_mode": false, "heartbeat_at": "x"}
	w, server := joined(t, map[string][]any{path: {object{"messages": []any{}}}, beatPath: {beat}}, httptest.NewServer)
	ask := func(frame object, want int) {
		t.Helper()
		if _, err := w.Do(t.Context(), frame); err != nil || server.count(path) != want {
			t.Fatal(err, server.seen)
		}
	}
	ask(object{"op": "pending"}, 1)
	ask(object{"op": "pending"}, 1)
	ask(object{"op": "heartbeat", "state": state}, 1) // the first state is a change, so it resets the backoff
	ask(object{"op": "pending"}, 2)
	ask(object{"op": "heartbeat", "state": state}, 2)
	ask(object{"op": "pending"}, 2)
	w.pendingAt = time.Now()
	ask(object{"op": "pending"}, 3)
	if w.pendingDelay != 8*time.Second {
		t.Fatal(w.pendingDelay)
	}
}

func TestAnOutageIsFatalOnceItLastsAsLongAsTheLease(t *testing.T) {
	w, _ := joined(t, map[string][]any{beatPath: {502}}, httptest.NewServer)
	frame := object{"op": "heartbeat", "state": object{"native_state": "idle", "stopped": false, "plan_mode": false}}
	result, err := w.Do(t.Context(), frame)
	if err != nil || result.(object)["refused"] != "REQUEST_UNCERTAIN" {
		t.Fatal(result, err)
	}
	w.failingSince["heartbeat"] = time.Now().Add(-leaseTime)
	if _, err := w.Do(t.Context(), frame); code(err) != "REQUEST_UNCERTAIN" {
		t.Fatal(err)
	}
}

func TestReceiptsEndAtTheirDeadlineOrACancelAndTheWorkerServesOn(t *testing.T) {
	hold := func(r *http.Request) { <-r.Context().Done() }
	w, _ := joined(t, map[string][]any{feedPath: {hold}}, httptest.NewServer)
	refused := func(ctx context.Context, under time.Duration) {
		t.Helper()
		started := time.Now()
		result, err := w.Do(ctx, object{"op": "receipts"})
		if err != nil || result.(object)["refused"] != "CLI_INTERRUPTED" || time.Since(started) > under {
			t.Fatal(result, err, time.Since(started))
		}
	}
	refused(t.Context(), 3*time.Second)
	ctx, cancel := context.WithCancelCause(t.Context())
	time.AfterFunc(100*time.Millisecond, func() { cancel(ErrCancelled) })
	refused(ctx, time.Second)
	if _, err := w.Do(t.Context(), object{"op": "status"}); err != nil {
		t.Fatal(err)
	}
	// Any other end of the context ends the worker.
	ctx, stop := context.WithCancel(t.Context())
	time.AfterFunc(100*time.Millisecond, stop)
	if _, err := w.Do(ctx, object{"op": "receipts"}); err == nil {
		t.Fatal("a stop was taken for a cancel")
	}
}

func TestOneConnectionIsKeptAndAClosedOneIsReplaced(t *testing.T) {
	for name, start := range map[string]func(http.Handler) *httptest.Server{
		"http": httptest.NewServer,
		"https": func(handler http.Handler) *httptest.Server {
			server := httptest.NewTLSServer(handler)
			roots := filepath.Join(t.TempDir(), "roots.pem")
			os.WriteFile(roots, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0o600)
			os.Setenv("SSL_CERT_FILE", roots) // read once by this process, at the first verification
			return server
		},
	} {
		t.Run(name, func(t *testing.T) {
			var listener *httptest.Server
			w, _ := joined(t, nil, func(handler http.Handler) *httptest.Server {
				listener = start(handler)
				return listener
			})
			ask := func(dials int) {
				t.Helper()
				if _, err := w.Do(t.Context(), object{"op": "status"}); err != nil || w.client.dials != dials {
					t.Fatal(err, w.client.dials)
				}
			}
			ask(1)
			ask(1)
			listener.CloseClientConnections()
			time.Sleep(50 * time.Millisecond)
			ask(2)
			w.client.idleSince = time.Now().Add(-reuseLimit)
			ask(3)
			if err := w.Close(t.Context()); err != nil {
				t.Fatal(err)
			}
			if left, _ := os.ReadDir(w.directory); len(left) != 0 {
				t.Fatal(left)
			}
		})
	}
}

func TestEncodeEscapesAndRedacts(t *testing.T) {
	w := &Worker{hostToken: "secret"}
	line, err := w.Encode(object{"a": "x<ż\U0001F600SECRET"})
	if err != nil || string(line) != `{"a":"x<\u017c\ud83d\ude00[REDACTED]"}`+"\n" {
		t.Fatal(string(line), err)
	}
}

func TestBoundedBodyCutsAtACodePoint(t *testing.T) {
	if text, cut := boundedBody(strings.Repeat("ż", 3000), 1<<20); !cut || len(text) != 4096 {
		t.Fatal(len(text), cut)
	}
	if text, cut := boundedBody("\U0001F600\U0001F600", 13); !cut || text != "\U0001F600" {
		t.Fatal(text, cut)
	}
}
