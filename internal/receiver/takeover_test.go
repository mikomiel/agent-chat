package receiver

import (
	"context"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
	core "github.com/mikomiel/sessionyard/internal/worker"
)

const (
	oldBoot  = "aaaaaaaa-0000-4000-8000-000000000001"
	nextBoot = "aaaaaaaa-0000-4000-8000-000000000002"
)

func TestInProcessParity(t *testing.T) {
	src := readShared(t, "worker-core.js")
	if want := texts(t, src, find(t, src, `(?s)const SAFE_CODES = new Set\((.+?)\)`)); !slices.Equal(safeCodes, want) {
		t.Errorf("safeCodes: Go has %q, JavaScript has %q", safeCodes, want)
	}
	if want := number(t, src, `(?m)^const WORKER_MS = ([0-9_]+) `) + number(t, src, `(?m)^const REQUEST_MS = WORKER_MS \+ ([0-9_]+) `); float64(operationLimit.Milliseconds()) != want {
		t.Errorf("operationLimit: JavaScript has %v", want)
	}
}

func TestWorkerFailure(t *testing.T) {
	for want, err := range map[string]error{
		"join:CHAT_WORKER_REFUSED:BINDING_CONFLICT": core.Refusal("BINDING_CONFLICT"),
		"join:CHAT_WORKER_REFUSED":                  core.Refusal("LOGIN_RATE_LIMITED"), // no safe code
		"join:CHAT_REQUEST_UNCERTAIN":               core.ErrStopped,
		"join:CHAT_WORKER_CLOSED":                   core.ErrClosed,
	} {
		if got := describeFailure(workerFailure("join", err)); got != want {
			t.Errorf("got %q, want %q", got, want)
		}
	}
}

// A join answer with another type there still joins, as in the JavaScript.
func TestCapabilities(t *testing.T) {
	for raw, want := range map[string][]string{
		`["claim-budget","receipts-cancel"]`: {"claim-budget", "receipts-cancel"},
		`"receipts-cancel"`:                  nil,
		`{"receipts-cancel":true}`:           nil,
		`null`:                               nil,
		`5`:                                  nil,
		`[1e999,["receipts-cancel"],null,"other"]`: {"other"},
	} {
		var joined joinedSession
		if err := json.Unmarshal([]byte(`{"host":"h","capabilities":`+raw+`}`), &joined, local.LikeNode); err != nil {
			t.Errorf("%s: %v", raw, err)
		}
		if !slices.Equal(joined.Capabilities, want) || joined.Host != "h" {
			t.Errorf("%s: got %q", raw, joined.Capabilities)
		}
	}
}

// stateOf is a private directory with the paths of one session.
func stateOf(t *testing.T) (dir, socket string) {
	t.Helper()
	dir = t.TempDir()
	if err := os.Chmod(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	return dir, filepath.Join(dir, "claude-1.sock")
}

func TestPointer(t *testing.T) {
	dir, socket := stateOf(t)
	l := mustListen(t, socket, "own")
	p := &newProcess(socket, dir, "native").pointer
	for _, bootID := range []string{oldBoot, nextBoot} { // a join and a rejoin
		if err := p.write(t.Context(), bootID); err != nil {
			t.Fatal(err)
		}
		want := fmt.Sprintf("%d %s %s\n", os.Getpid(), processStartTime(os.Getpid()), bootID)
		if got, err := readPointer(p.path); err != nil || got != want {
			t.Errorf("the pointer is %q, %v", got, err)
		}
		wantNames(t, dir, "claude-1.boot", "claude-1.sock")
	}
	p.release(l)
	wantNames(t, dir)
	if err := p.write(t.Context(), oldBoot); !errors.Is(err, errReleased) {
		t.Errorf("a write after the release: %v", err)
	}
	wantNames(t, dir)
}

// The path of the socket went, so a successor has bound and written its own pointer.
func TestPointerOfSuccessor(t *testing.T) {
	dir, socket := stateOf(t)
	l := mustListen(t, socket, "own")
	old, next := newProcess(socket, dir, "native"), newProcess(socket, dir, "native")
	if err := old.pointer.write(t.Context(), oldBoot); err != nil {
		t.Fatal(err)
	}
	os.Remove(socket)
	successor := mustListen(t, socket, "successor")
	if err := next.pointer.write(t.Context(), nextBoot); err != nil {
		t.Fatal(err)
	}
	old.pointer.release(l)
	wantNames(t, dir, "claude-1.boot", "claude-1.sock")
	if got, _ := readPointer(next.pointer.path); got != next.pointer.line {
		t.Errorf("the pointer is %q", got)
	}
	next.pointer.release(successor)
	wantNames(t, dir)
}

func TestPointerWaitsForLock(t *testing.T) {
	dir, socket := stateOf(t)
	held := fmt.Sprintf("%d - successor", os.Getpid())
	synctest.Test(t, func(t *testing.T) {
		p := &newProcess(socket, dir, "native").pointer
		write(t, p.lock, held)
		start := time.Now()
		if err := p.write(t.Context(), oldBoot); !errors.Is(err, errReceiverRunning) || time.Since(start) != pointerWait {
			t.Errorf("got %v after %v", err, time.Since(start))
		}
		time.AfterFunc(time.Second, func() { os.Remove(p.lock) })
		if err := p.write(t.Context(), oldBoot); err != nil {
			t.Error(err)
		}
		// Without the lock the pointer stays at the end.
		write(t, p.lock, held)
		listening, _, err := publish(socket+"2", socket)
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan struct{})
		close(done)
		p.release(&listener{path: socket, socket: listening, done: done})
		listening.Close()
	})
	wantNames(t, dir, "claude-1.boot", "claude-1.sock", "claude-1.sock.bind")
}

// oldServer counts the ends that it gets, and answers with the status.
type oldServer struct {
	*httptest.Server
	status int
	ends   int
}

func newOldServer(t *testing.T) *oldServer {
	s := &oldServer{status: http.StatusOK}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.ends++
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(s.status)
		fmt.Fprint(w, `{"error":{"code":"UNAUTHENTICATED"}}`)
	}))
	t.Cleanup(s.Close)
	return s
}

// record writes the binding record of an instance.
func (s *oldServer) record(t *testing.T, dir, bootID, native string) {
	write(t, filepath.Join(dir, bootID+".json"), fmt.Sprintf(
		`{"native_session_id":%q,"boot_id":%q,"token":%q,"server_origin":%q}`, native, bootID, strings.Repeat("b", 64), s.URL))
}

// The end is sent before each join until it is confirmed, and the record goes with the own first join.
func TestTakeover(t *testing.T) {
	dir, socket := stateOf(t)
	s := newOldServer(t)
	s.status = http.StatusUnauthorized // the registration has not committed yet
	s.record(t, dir, oldBoot, "native")
	write(t, pointerPath(socket), fmt.Sprintf("%d 1 %s\n", deadPID(t), oldBoot))
	take := &newProcess(socket, dir, "native").takeover
	for _, c := range []struct{ status, ends int }{{401, 1}, {401, 2}, {200, 3}, {200, 3}} {
		s.status = c.status
		take.end(t.Context())
		if s.ends != c.ends {
			t.Errorf("%d ends, want %d", s.ends, c.ends)
		}
		wantNames(t, dir, oldBoot+".json", "claude-1.boot")
	}
	take.finish()
	wantNames(t, dir, "claude-1.boot")

	// A rejoin takes nothing over, whatever the pointer names now.
	s.record(t, dir, nextBoot, "native")
	write(t, pointerPath(socket), fmt.Sprintf("%d 1 %s\n", deadPID(t), nextBoot))
	take.end(t.Context())
	take.finish()
	if s.ends != 3 {
		t.Error("a rejoin ended an instance")
	}
	wantNames(t, dir, nextBoot+".json", "claude-1.boot")
}

func TestTakeoverWithoutAnswer(t *testing.T) {
	dir, socket := stateOf(t)
	s := newOldServer(t)
	hold := make(chan struct{})
	s.Config.Handler = http.HandlerFunc(func(http.ResponseWriter, *http.Request) { <-hold })
	defer close(hold)
	s.record(t, dir, oldBoot, "native")
	write(t, pointerPath(socket), fmt.Sprintf("%d 1 %s\n", deadPID(t), oldBoot))
	take := &newProcess(socket, dir, "native").takeover
	start := time.Now()
	take.end(t.Context())
	if took := time.Since(start); take.ended || took < lastEnd || took > lastEnd+2*time.Second {
		t.Errorf("ended: %v after %v", take.ended, took)
	}
}

func TestNoTakeover(t *testing.T) {
	own := fmt.Sprint(os.Getpid(), " ", processStartTime(os.Getpid()))
	reused := fmt.Sprint(os.Getpid(), " 1")
	dead := strconv.Itoa(deadPID(t)) + " 1"
	for _, c := range []struct {
		name   string
		holder string
		native string
		change func(path string) error // of the pointer
		ends   int
	}{
		{"gone", dead, "native", nil, 1},
		{"pid used again", reused, "native", nil, 1},
		{"alive", own, "native", nil, 0},
		{"alive, start unknown", fmt.Sprint(os.Getpid(), " -"), "native", nil, 0},
		{"another session", dead, "other", nil, 0},
		{"another mode", dead, "native", func(path string) error { return os.Chmod(path, 0o640) }, 0},
		{"set-uid bit", dead, "native", func(path string) error { return os.Chmod(path, 0o600|os.ModeSetuid) }, 0},
		{"link", dead, "native", func(path string) error {
			return errors.Join(os.Rename(path, path+"2"), os.Symlink(path+"2", path))
		}, 0},
		{"second name", dead, "native", func(path string) error { return os.Link(path, path+"2") }, 0},
		{"start is no number", fmt.Sprint(os.Getpid(), " x"), "native", nil, 0},
		{"no pid", "0 1", "native", nil, 0},
		{"more fields", dead + " 1", "native", nil, 0},
		{"no pointer", dead, "native", os.Remove, 0},
		{"directory", dead, "native", func(path string) error { return errors.Join(os.Remove(path), os.Mkdir(path, 0o600)) }, 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			dir, socket := stateOf(t)
			s := newOldServer(t)
			s.record(t, dir, oldBoot, c.native)
			path := pointerPath(socket)
			write(t, path, c.holder+" "+oldBoot+"\n")
			if c.change != nil {
				if err := c.change(path); err != nil {
					t.Fatal(err)
				}
			}
			take := &newProcess(socket, dir, "native").takeover
			take.end(t.Context())
			if s.ends != c.ends {
				t.Errorf("%d ends, want %d", s.ends, c.ends)
			}
			take.finish()
			_, err := os.Lstat(filepath.Join(dir, oldBoot+".json"))
			if removed := errors.Is(err, os.ErrNotExist); removed != (c.ends == 1) {
				t.Errorf("the old record is removed: %v", removed)
			}
		})
	}
}

// A step that returns in time changes nothing. After the limit the process has 3 s for a last end.
func TestOperationLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newProcess("/nonexistent/s.sock", "/nonexistent", "native")
		p.endInstance() // nothing has joined
		p.watch(func() { time.Sleep(operationLimit - 1) })
		time.Sleep(time.Hour)
		if len(p.stuck) != 0 {
			t.Fatal("a step that returned counts as stuck")
		}
		returns := make(chan struct{})
		start := time.Now()
		go p.watch(func() { <-returns })
		<-p.stuck
		p.end = func(ctx context.Context) error { <-ctx.Done(); return ctx.Err() }
		p.endInstance()
		if took := time.Since(start); took != operationLimit+lastEnd {
			t.Errorf("the exit comes after %v", took)
		}
		close(returns)
	})
}

// A freeze of the process, as SIGSTOP or a paused container makes it, also makes the timer late. The step then gets some time
// to return. One that really blocks still ends the process, and without a freeze at the limit.
func TestOperationLimitAfterFreeze(t *testing.T) {
	for _, c := range []struct {
		name          string
		frozen, takes time.Duration // takes: how long the step runs; 0 is for ever
		stuck         time.Duration // 0: it is not
	}{
		{"the step returns after the thaw", 2 * time.Second, operationLimit + thawTime - 1, 0},
		{"the step blocks", 2 * time.Second, 0, operationLimit + thawTime},
		{"a timer that is only a little late", lateTimer, 0, operationLimit},
		{"no freeze", 0, operationLimit + 1, operationLimit},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				p := newProcess("/nonexistent/s.sock", "/nonexistent", "native")
				p.since = func(began time.Time) time.Duration { return time.Since(began) + c.frozen }
				returns, start := make(chan struct{}), time.Now()
				var step sync.WaitGroup
				step.Go(func() {
					p.watch(func() {
						if c.takes > 0 {
							time.Sleep(c.takes)
						} else {
							<-returns
						}
					})
				})
				var after time.Duration
				select {
				case <-p.stuck:
					after = time.Since(start)
				case <-time.After(time.Hour):
				}
				close(returns)
				step.Wait()
				if after != c.stuck {
					t.Errorf("the process ends after %v, want %v", after, c.stuck)
				}
			})
		})
	}
}

// The server commits a registration and its answer is lost. Only a join with the same identifier and token can adopt it, so
// each one repeats them. This runs the real worker, on one processor as the hooks start it.
func TestJoinWithoutAnswerIsRepeated(t *testing.T) {
	defer runtime.GOMAXPROCS(runtime.GOMAXPROCS(1))
	const ids = `"session_id":"00000000-0000-4000-8000-000000000001","instance_id":"00000000-0000-4000-8000-000000000002"`
	dir, socket := stateOf(t)
	type registration struct {
		Boot string `json:"boot_id"`
		Hash string `json:"instance_token_hash"`
	}
	registered := make(chan registration, 4)
	count := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		reply := `{` + ids + `}`
		switch r.URL.Path {
		case "/v1/sessions":
			var sent registration
			if err := json.Unmarshal(body, &sent); err != nil || sent.Boot == "" || sent.Hash == "" {
				t.Errorf("a join without its names: %v", err)
			}
			registered <- sent
			switch count++; count {
			case 1, 3:
				panic(http.ErrAbortHandler) // it closes the connection
			case 2:
				w.WriteHeader(http.StatusBadGateway)
				return
			}
			reply = `{` + ids + `,"room_id":"` + testRoom + `","host":"synthetic","harness":"claude"}`
		case "/v1/instance/heartbeat":
			reply = strings.TrimSuffix(string(body), "}") + `,"heartbeat_at":"x",` + ids + `}`
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, reply)
	}))
	defer server.Close()
	p := newProcess(socket, dir, "native")
	h := newHost()
	h.watch, h.release = p.watch, func() {}
	h.start = func(bootID string) (worker, error) {
		return p.start(joinRequest{directory: dir, serverOrigin: server.URL, hostToken: strings.Repeat("a", 64), sessionID: "native", bootID: bootID})
	}
	h.timer = func(d time.Duration) (<-chan time.Time, func() bool) { // no wait of minutes here
		quick := time.NewTimer(d / 1000)
		return quick.C, quick.Stop
	}
	r := newReceiver(settings{directory: dir, python: "/p", toolRoute: "cli", sessionID: "native", owner: os.Getpid()}, h)
	r.mu.Lock()
	r.start()
	r.mu.Unlock()
	var joins []registration
	for range cap(registered) {
		select {
		case join := <-registered:
			joins = append(joins, join)
		case <-time.After(10 * time.Second):
			t.Fatalf("%d joins came", len(joins))
		}
	}
	r.mu.Lock()
	r.shutdown(nil)
	r.mu.Unlock()
	<-r.exited
	r.tasks.Wait()
	for n, join := range joins {
		if join != joins[0] {
			t.Errorf("join %d is %v, and the first one was %v", n+1, join, joins[0])
		}
	}
}

func TestAbandon(t *testing.T) {
	dir, socket := stateOf(t)
	l := mustListen(t, socket, "own")
	write(t, socket+".bind", fmt.Sprintf("%d - other", os.Getpid()))
	l.abandon()
	<-l.done
	wantNames(t, dir, "claude-1.sock", "claude-1.sock.bind")
	os.Remove(socket + ".bind")
	mustListen(t, socket, "successor").close(nil)
}
