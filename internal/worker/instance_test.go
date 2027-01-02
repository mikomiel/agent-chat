package worker

import (
	"bufio"
	"context"
	"encoding/json/v2"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

var receiptsReply = `{` + binding + `,"receipts":[],"muted":true}`

// plain are settings for a worker that has joined.
func plain() Settings { return Settings{Watch: func(step func()) { step() }} }

func wantError(t *testing.T, name string, err, want error) {
	t.Helper()
	if !errors.Is(err, want) {
		t.Errorf("%s: got %v, want %v", name, err, want)
	}
}

func TestInstanceLimitParity(t *testing.T) {
	source, err := os.ReadFile("../../integrations/shared/worker-core.js")
	if err != nil {
		t.Fatal(err)
	}
	for pattern, got := range map[string]time.Duration{
		`(?m)^const TERM_MS = (\d+) `: termTime, `(?m)^export const CLOSE_MS = (\d+)$`: closeTime,
	} {
		want, err := time.ParseDuration(matchOne(t, string(source), pattern) + "ms")
		if err != nil || got != want {
			t.Errorf("%s: Go has %v, JavaScript has %v, %v", pattern, got, want, err)
		}
	}
}

// The same replies of the server give the same answers through a pipe and in the process.
func TestInstanceAnswersAsThePipe(t *testing.T) {
	const operation = `{"id":0,"op":`
	large := `{` + binding + `,"text":"` + strings.Repeat("x", maxFrame) + `"}`
	for name, c := range map[string]struct {
		operation, fields string
		step              step
	}{
		"answer":     {"heartbeat", `{"state":{"native_state":"idle","stopped":false,"plan_mode":false}}`, step{reply: heartbeatReply}},
		"refusal":    {"heartbeat", `{"state":{"native_state":"idle","stopped":false,"plan_mode":false}}`, step{err: noAnswer}},
		"failure":    {"status", `{}`, step{err: codeError("STALE_INSTANCE")}},
		"time":       {"status", `{}`, step{after: time.Hour}},
		"reflection": {"status", `{}`, step{reply: `{` + binding + `,"text":"a ` + token + ` b ` + "\u20ac" + `"}`}},
		"too large":  {"status", `{}`, step{reply: large}},
		"bad state":  {"heartbeat", `{"state":{}}`, step{}},
		"unknown":    {"other", `{}`, step{}},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, _ := joinedWorker(t, c.step)
				frame := operation + `"` + c.operation + `"`
				if inner := strings.Trim(c.fields, " "); inner != "{}" {
					frame += "," + inner[1:len(inner)-1]
				}
				read, output := io.Pipe()
				lines := make(chan string, 1)
				go func() {
					line, _ := bufio.NewReaderSize(read, maxFrame).ReadString('\n')
					lines <- line
				}()
				start := time.Now()
				_, err := w.serve(t.Context(), bufio.NewReaderSize(strings.NewReader(frame+"}\n"), maxFrame), output)
				output.Close()
				piped, took := <-lines, time.Since(start)
				if err != nil {
					piped = "failed: " + string(codeOf(err))
				}

				steps := []step{c.step, {reply: `{` + binding + `}`}} // the second one is for the end
				if c.step == (step{}) {
					steps = steps[1:]
				}
				w, _ = joinedWorker(t, steps...)
				p := startWorker(w, plain())
				var fields map[string]any
				if err := json.Unmarshal([]byte(c.fields), &fields); err != nil {
					t.Fatal(err)
				}
				start = time.Now()
				answer, err := p.Request(c.operation, fields)
				own := `{"id": 0, "result": ` + string(answer) + "}\n"
				if refusal, ok := errors.AsType[Refusal](err); ok {
					own = "failed: " + refusal.Error()
				}
				equal(t, "time", time.Since(start), took)
				p.Stop()
				<-p.Closed()
				if err == nil {
					same := decoded(t, own)
					equal(t, "answer", show(t)(same, nil), show(t)(decoded(t, piped), nil))
				} else {
					equal(t, "failure", own, piped)
				}
				if strings.Contains(own, token) {
					t.Error("the answer holds the token")
				}
			})
		})
	}
}

// Stop answers the caller at once. The request has 4 s to end, and the end of the instance comes after it.
func TestInstanceStop(t *testing.T) {
	ended := step{reply: `{` + binding + `}`}
	for _, c := range []struct {
		name   string
		steps  []step
		sent   []string
		closed time.Duration
	}{
		{"request that ends", []step{{after: 2 * time.Second, reply: heartbeatReply}, ended}, []string{"heartbeat 0s", "end 2s"}, 2 * time.Second},
		{"request that hangs", []step{{after: time.Hour}, ended}, []string{"heartbeat 0s", "end 4s"}, termTime},
		{"end that hangs too", []step{{after: time.Hour}, {after: time.Hour}}, []string{"heartbeat 0s", "end 4s"}, closeTime},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, sent := joinedWorker(t, c.steps...)
				p := startWorker(w, plain())
				start, answered := time.Now(), make(chan error, 1)
				go func() {
					_, err := p.Request("heartbeat", map[string]any{"state": map[string]any{"native_state": "idle", "stopped": false, "plan_mode": false}})
					answered <- err
				}()
				synctest.Wait()
				_, err := p.Request("status", struct{}{})
				wantError(t, "a second request", err, ErrBusy)
				p.Stop()
				p.Stop()
				wantError(t, "the request", <-answered, ErrStopped)
				equal(t, "answered after", time.Since(start), time.Duration(0))
				_, err = p.Request("status", struct{}{})
				wantError(t, "after the stop", err, ErrClosed)
				<-p.Closed()
				equal(t, "closed after", time.Since(start), c.closed)
				equal(t, "requests", *sent, c.sent)
			})
		})
	}
}

// The parent leaves with a grant that it did not settle (#599). Only an answer that was not delivered proves that nobody has
// shown the messages, so only then the worker settles the grant, as deferred. Both forms of the worker do the same.
func TestLeaveWithGrant(t *testing.T) {
	grant, muted := step{reply: grantReply(true)}, step{reply: `{` + binding + `,"muted":false}`}
	deferred, ended, hangs := step{reply: settled}, step{reply: `{` + binding + `}`}, step{after: time.Hour}
	slowly := func(s step) step { s.after = 2 * time.Second; return s }
	for _, c := range []struct {
		name   string
		asked  []string
		during bool // it leaves while the last request runs, and else after the answer
		steps  []step
		sent   []string
	}{
		{"during the claim", []string{"claim"}, true, []step{slowly(grant), deferred, ended}, []string{"claim 0s", "result 2s", "end 2s"}},
		{"during the status", []string{"claim", "status"}, true, []step{grant, slowly(muted), deferred, ended},
			[]string{"claim 0s", "status 0s", "result 2s", "end 2s"}},
		{"during a status that fails", []string{"claim", "status"}, true, []step{grant, slowly(step{err: codeError("SERVICE_UNAVAILABLE")}), deferred, ended},
			[]string{"claim 0s", "status 0s", "result 2s", "end 2s"}},
		{"during a status that hangs", []string{"claim", "status"}, true, []step{grant, hangs, deferred, ended},
			[]string{"claim 0s", "status 0s", "result 4s", "end 4s"}},
		{"the settlement hangs", []string{"claim"}, true, []step{slowly(grant), hangs, ended}, []string{"claim 0s", "result 2s", "end 3s"}},
		{"status and settlement hang", []string{"claim", "status"}, true, []step{grant, hangs, hangs, ended},
			[]string{"claim 0s", "status 0s", "result 4s", "end 4.5s"}},
		{"the settlement gets no answer", []string{"claim"}, true, []step{slowly(grant), {err: noAnswer}, ended},
			[]string{"claim 0s", "result 2s", "end 2s"}},
		// From here on the messages can have been shown, or there is no grant.
		{"after the grant", []string{"claim"}, false, []step{grant, ended}, []string{"claim 0s", "end 0s"}},
		{"during a status that is not the next request", []string{"claim", "heartbeat", "status"}, true,
			[]step{grant, {reply: heartbeatReply}, slowly(muted), ended}, []string{"claim 0s", "heartbeat 0s", "status 0s", "end 2s"}},
		{"after the status", []string{"claim", "status"}, false, []step{grant, muted, ended}, []string{"claim 0s", "status 0s", "end 0s"}},
		{"after a refused status", []string{"claim", "status"}, false, []step{grant, {err: codeError("SERVICE_UNAVAILABLE")}, ended},
			[]string{"claim 0s", "status 0s", "end 0s"}},
		{"during a second status", []string{"claim", "status", "status"}, true, []step{grant, muted, slowly(muted), ended},
			[]string{"claim 0s", "status 0s", "status 0s", "end 2s"}},
		{"during another request", []string{"claim", "heartbeat"}, true, []step{grant, slowly(step{reply: heartbeatReply}), ended},
			[]string{"claim 0s", "heartbeat 0s", "end 2s"}},
		{"during the settlement of the parent", []string{"claim", "settle"}, true, []step{grant, slowly(deferred), ended},
			[]string{"claim 0s", "result 0s", "end 2s"}},
		{"no permission", []string{"claim"}, false, []step{{reply: grantReply(false)}, ended}, []string{"claim 0s", "end 0s"}},
		{"during a claim that is refused", []string{"claim"}, true, []step{slowly(step{err: codeError("DELIVERY_BACKOFF")}), ended},
			[]string{"claim 0s", "end 2s"}},
	} {
		frames := make([]string, len(c.asked))
		for i, operation := range c.asked {
			frames[i] = map[string]string{"claim": claimFrame, "status": statusFrame, "heartbeat": heartbeatFrame, "settle": settleFrame}[operation]
		}
		t.Run(c.name+", in the process", func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, sent := joinedWorker(t, c.steps...)
				p := startWorker(w, plain())
				var parent sync.WaitGroup
				for i, frame := range frames {
					fields := decoded(t, frame)
					delete(fields, "id")
					delete(fields, "op")
					if c.during && i == len(frames)-1 {
						parent.Go(func() {
							_, err := p.Request(c.asked[i], fields)
							wantError(t, "the last request", err, ErrStopped)
						})
						synctest.Wait()
					} else if _, err := p.Request(c.asked[i], fields); err != nil {
						t.Fatal(err)
					}
				}
				p.Stop()
				parent.Wait()
				<-p.Closed()
				equal(t, "requests", *sent, c.sent)
			})
		})
		t.Run(c.name+", through the pipe", func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				w, sent := joinedWorker(t, c.steps...)
				input, toWorker := io.Pipe()
				fromWorker, output := io.Pipe()
				stop, terminate := context.WithCancel(t.Context())
				defer terminate()
				var left atomic.Bool
				w.parentLeft = left.Load
				var parent sync.WaitGroup
				var late []byte
				parent.Go(func() {
					lines := bufio.NewReaderSize(fromWorker, maxFrame)
					for i, frame := range frames {
						io.WriteString(toWorker, strings.Replace(frame, `"id":1`, `"id":`+strconv.Itoa(i), 1)+"\n")
						if c.during && i == len(frames)-1 {
							synctest.Wait()
						} else if _, err := lines.ReadString('\n'); err != nil {
							t.Error(err)
						}
					}
					// As stop of worker-core.js. This parent still reads, as a pipe takes a frame that nobody reads.
					left.Store(true)
					toWorker.Close()
					time.AfterFunc(termTime, terminate)
					late, _ = io.ReadAll(lines)
				})
				w.serve(stop, bufio.NewReaderSize(input, maxFrame), output)
				rest := requestTime // as in Run
				if stop.Err() != nil {
					rest = closeTime - termTime
				}
				w.leave(t.Context(), rest)
				output.Close()
				parent.Wait()
				equal(t, "requests", *sent, c.sent)
				if settles := slices.ContainsFunc(c.sent, func(s string) bool { return strings.HasPrefix(s, "result") }); settles && c.asked[len(c.asked)-1] != "settle" {
					equal(t, "answers after the parent left", string(late), "")
				}
			})
		})
	}
}

// The parent is there and learns that its status failed, so the worker settles nothing by itself.
func TestFailedStatusWithGrant(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		steps := []step{{reply: grantReply(true)}, {err: codeError("STALE_INSTANCE")}, {reply: `{` + binding + `}`}}
		want := []string{"claim 0s", "status 0s", "end 0s"}
		w, sent := joinedWorker(t, steps...)
		p := startWorker(w, plain())
		if _, err := p.Request("claim", map[string]any{"key": boot, "messages": []string{messageID}}); err != nil {
			t.Fatal(err)
		}
		_, err := p.Request("status", struct{}{})
		wantError(t, "the status", err, Refusal("STALE_INSTANCE"))
		synctest.Wait() // the worker ends by itself; a parent that stops it before that has left
		p.Stop()
		<-p.Closed()
		equal(t, "requests in the process", *sent, want)

		// The caller leaves when the failure is ready and before it takes it.
		w, sent = joinedWorker(t, steps[0], steps[1], step{reply: settled}, steps[2])
		p = startWorker(w, plain())
		if _, err := p.Request("claim", map[string]any{"key": boot, "messages": []string{messageID}}); err != nil {
			t.Fatal(err)
		}
		send := w.send
		w.send = func(ctx context.Context, q call) (map[string]any, error) {
			if strings.HasSuffix(q.path, "/status") {
				p.Stop()
			}
			return send(ctx, q)
		}
		_, err = p.Request("status", struct{}{})
		wantError(t, "the status of a caller that left", err, ErrStopped)
		<-p.Closed()
		equal(t, "requests of a caller that left", *sent, []string{"claim 0s", "status 0s", "result 0s", "end 0s"})

		w, sent = joinedWorker(t, steps...)
		input := strings.NewReader(strings.Replace(claimFrame, `"id":1`, `"id":0`, 1) + "\n" + statusFrame + "\n")
		_, err = w.serve(t.Context(), bufio.NewReaderSize(input, maxFrame), io.Discard)
		wantError(t, "the status through the pipe", err, codeError("STALE_INSTANCE"))
		w.leave(t.Context(), requestTime)
		equal(t, "requests through the pipe", *sent, want)

		// The parent leaves while the worker still reports the failure.
		w, sent = joinedWorker(t, steps[0], steps[1], step{reply: settled}, steps[2])
		input = strings.NewReader(strings.Replace(claimFrame, `"id":1`, `"id":0`, 1) + "\n" + statusFrame + "\n")
		_, _ = w.serve(t.Context(), bufio.NewReaderSize(input, maxFrame), io.Discard)
		w.parentLeft = func() bool { return true }
		w.leave(t.Context(), requestTime)
		equal(t, "requests of a parent that left after it", *sent, []string{"claim 0s", "status 0s", "result 0s", "end 0s"})
	})
}

// A failure ends the worker and its instance, also without Stop.
func TestInstanceFailure(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w, sent := joinedWorker(t, step{err: codeError("STALE_INSTANCE")}, step{reply: `{` + binding + `}`})
		watched := 0
		p := startWorker(w, Settings{Watch: func(step func()) { watched++; step() }})
		_, err := p.Request("status", struct{}{})
		wantError(t, "the request", err, Refusal("STALE_INSTANCE"))
		_, err = p.Request("status", struct{}{})
		wantError(t, "the next one", err, ErrClosed)
		<-p.Closed()
		equal(t, "requests", *sent, []string{"status 0s", "end 0s"})
		equal(t, "watched steps", watched, 2)
		p.Stop()
	})
}

func TestInstanceReceipts(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		held := step{after: time.Hour}
		w, sent := joinedWorker(t, held, step{reply: receiptsReply}, held, step{after: time.Second, reply: `{` + binding + `}`},
			step{reply: `{` + binding + `}`})
		p := startWorker(w, plain())
		const interrupted, answered = `{"refused":"CLI_INTERRUPTED"}`, `{"muted":true,"receipts":[]}`
		start := time.Now()
		want := func(name string, ctx context.Context, answer string, requests int) {
			t.Helper()
			result, err := p.Receipts(ctx, "receipts", struct{}{})
			if err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			equal(t, name, show(t)(decoded(t, string(result)), nil), answer)
			equal(t, name+", requests", len(*sent), requests)
		}
		later := func() context.Context {
			ctx, cancel := context.WithCancel(t.Context())
			go func() { synctest.Wait(); cancel() }()
			return ctx
		}
		before, cancel := context.WithCancel(t.Context())
		cancel()
		want("cancelled before", before, interrupted, 0)
		want("cancelled while it runs", later(), interrupted, 1)
		read, cancel := context.WithCancel(t.Context())
		want("the next one", read, answered, 2)
		want("cancelled after an answer", later(), interrupted, 3)
		equal(t, "time", time.Since(start), time.Duration(0))

		// The end of an earlier ctx does not reach a later request.
		go func() { synctest.Wait(); cancel() }()
		if _, err := p.Request("status", struct{}{}); err != nil {
			t.Error(err)
		}
		equal(t, "time of the status", time.Since(start), time.Second)
		p.Stop()
		<-p.Closed()
		equal(t, "requests", len(*sent), 5)
	})
}

// A cancel races with each step of a real request. The worker always serves on, and no other request is touched.
func TestInstanceReceiptsRace(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, receiptsReply)
	}))
	defer server.Close()
	client, err := resolveOrigin(t.Context(), server.URL)
	if err != nil {
		t.Fatal(err)
	}
	w, _ := joinedWorker(t)
	w.send = client.request
	p := startWorker(w, plain())
	for i := range 300 {
		ctx, cancel := context.WithCancel(t.Context())
		time.AfterFunc(time.Duration(i)*2*time.Microsecond, cancel)
		if _, err := p.Receipts(ctx, "receipts", struct{}{}); err != nil {
			t.Fatalf("receipts %d: %v", i, err)
		}
		if answer, err := p.Request("status", struct{}{}); err != nil || strings.Contains(string(answer), "refused") {
			t.Fatalf("status %d: %s, %v", i, answer, err)
		}
		cancel()
	}
	p.Stop()
	<-p.Closed()
}

// nameConfigFile adds the private config file that a join names on a system with access lists. No receiver runs in the
// process of its worker there, so Settings has no such field.
func nameConfigFile(t *testing.T, join object) {
	t.Helper()
	if !local.HasAccessLists {
		return
	}
	path := filepath.Join(t.TempDir(), "chat.json")
	if err := os.WriteFile(path, []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	join["config_file"] = path
}

// A real join, over HTTP.
func TestInstanceJoin(t *testing.T) {
	directory := t.TempDir()
	if err := os.Chmod(directory, 0o700); err != nil {
		t.Fatal(err)
	}
	requests := make(chan string, 10)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests <- r.URL.Path + " " + r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{`+binding+`,"room_id":"`+sessionID+`","host":"synthetic","harness":"claude"}`)
	}))
	defer server.Close()
	host := strings.Repeat("a", 64)
	path := filepath.Join(directory, boot+".json")
	var end func(context.Context) error
	refuse := errors.New("no pointer")
	s := Settings{
		Directory: directory, ServerOrigin: server.URL, HostToken: host, NativeSessionID: "native", BootID: boot, Harness: "claude",
		Before: func(ctx context.Context) error {
			if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) > requestTime {
				t.Error("the first step has no limit")
			}
			return refuse
		},
		Joined: func(f func(context.Context) error) { end = f },
		Watch:  func(step func()) { step() },
	}
	p := Start(s)
	nameConfigFile(t, p.join)
	_, err := p.Join()
	wantError(t, "a first step that fails", err, Refusal("REQUEST_UNCERTAIN"))
	<-p.Closed()
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) || len(requests) != 0 || end != nil {
		t.Errorf("the join went on: %v, %d requests", err, len(requests))
	}

	refuse = nil
	p = Start(s)
	nameConfigFile(t, p.join)
	answer, err := p.Join()
	if err != nil {
		t.Fatal(err)
	}
	joined := decoded(t, string(answer))
	equal(t, "file", joined["instance_file"], path)
	equal(t, "capabilities", joined["capabilities"], capabilities)
	equal(t, "request", <-requests, "/v1/sessions Bearer "+host)
	if err := os.RemoveAll(directory); err != nil { // the end in memory uses no file
		t.Fatal(err)
	}
	if err := end(t.Context()); err != nil {
		t.Error(err)
	}
	if got := <-requests; !strings.HasPrefix(got, "/v1/instance/end Bearer ") || strings.Contains(got, host) {
		t.Error("the end has another path or token")
	}
	p.Stop()
	<-p.Closed()
}

func TestOrphan(t *testing.T) {
	directory := t.TempDir()
	if err := os.Chmod(directory, 0o700); err != nil {
		t.Fatal(err)
	}
	var tokens []string
	status := http.StatusUnauthorized
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tokens = append(tokens, r.URL.Path+" "+r.Header.Get("Authorization"))
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		io.WriteString(w, `{"error":{"code":"UNAUTHENTICATED"}}`)
	}))
	defer server.Close()
	made, err := prepareRecord(directory, "native", boot, server.URL)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(directory, boot+".json")
	found, err := FindOrphan(directory, boot, "native")
	if err != nil {
		t.Fatal(err)
	}
	wantError(t, "refused", found.End(t.Context()), codeError("UNAUTHENTICATED"))
	status = http.StatusOK
	if err := found.End(t.Context()); err != nil {
		t.Error(err)
	}
	request := "/v1/instance/end Bearer " + made.Token
	if !slices.Equal(tokens, []string{request, request}) {
		t.Errorf("%d requests, or another token", len(tokens))
	}

	for name, c := range map[string][2]string{
		"another session": {boot, "other"},
		"a path":          {"../" + filepath.Base(directory) + "/" + boot, "native"},
		"no record":       {sessionID, "native"},
	} {
		if _, err := FindOrphan(directory, c[0], c[1]); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	if err := os.Chmod(path, 0o640); err != nil {
		t.Fatal(err)
	}
	if _, err := FindOrphan(directory, boot, "native"); err == nil {
		t.Error("a record that others can read was accepted")
	}
	found.Discard()
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("the record stays: %v", err)
	}
	found.Discard()
}

func TestInstanceJoinForwardsRepositoriesAndFallsBackOnOlderServer(t *testing.T) {
	for _, fallback := range []bool{false, true} {
		name := "forward"
		if fallback {
			name = "fallback"
		}
		t.Run(name, func(t *testing.T) {
			directory := t.TempDir()
			if err := os.Chmod(directory, 0o700); err != nil {
				t.Fatal(err)
			}
			var payloads []map[string]any
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/v1/sessions" {
					http.NotFound(w, r)
					return
				}
				raw, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
				}
				body, err := decodeObject(raw)
				if err != nil {
					t.Error(err)
				}
				payloads = append(payloads, body)
				if _, present := body["repositories"]; present && fallback {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusUnprocessableEntity)
					io.WriteString(w, `{"error":{"code":"INVALID_REQUEST"}}`)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, `{`+binding+`,"room_id":"`+sessionID+`","host":"synthetic","harness":"claude"}`)
			}))
			defer server.Close()
			repositories := map[string][]string{"github": {"acme/widgets"}}
			p := Start(Settings{
				Directory: directory, ServerOrigin: server.URL, HostToken: strings.Repeat("a", 64),
				NativeSessionID: "native", BootID: boot, Harness: "claude", Repositories: repositories,
				Before: func(context.Context) error { return nil },
				Joined: func(func(context.Context) error) {},
				Watch:  func(step func()) { step() },
			})
			nameConfigFile(t, p.join)
			if _, err := p.Join(); err != nil {
				t.Fatal(err)
			}
			p.Stop()
			<-p.Closed()
			wantLen := 1
			if fallback {
				wantLen = 2
			}
			if len(payloads) != wantLen {
				t.Fatalf("got %d requests, want %d", len(payloads), wantLen)
			}
			first, _ := payloads[0]["repositories"].(map[string]any)
			if !reflect.DeepEqual(first, map[string]any{"github": []any{"acme/widgets"}}) {
				t.Errorf("first request repositories = %v", payloads[0]["repositories"])
			}
			if fallback {
				if _, present := payloads[1]["repositories"]; present {
					t.Error("fallback request still sent repositories")
				}
			}
		})
	}
}
