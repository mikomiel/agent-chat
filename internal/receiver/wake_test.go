package receiver

import (
	"bufio"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/jsontext"
	"errors"
	"fmt"
	"io/fs"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"testing/synctest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// The first tests in this file are the waiter cases of integrations/antigravity/test/receiver.test.js, and the others are
// those of wake.test.js. idle_test.go of the command has the waiter.

const armed = `{"ok":true,"arm":"start the waiter"}`

// wakeTest gives the test a receiver that has a place for the wake, after its first turn.
func wakeTest(t *testing.T, name string, change func(*settings), prepare func(*rig), test func(t *testing.T, r *rig)) {
	t.Helper()
	agyTest(t, name, change, prepare, func(t *testing.T, r *rig) {
		r.locked(func() { r.wake.request = "start the waiter" })
		r.op(agyTurn)
		test(t, r)
	})
}

// waiterPeer is the waiter end of one connection.
type waiterPeer struct {
	t    *testing.T
	conn net.Conn
	got  chan string // each line
}

type brokenEnd struct{ pipeEnd }

func (brokenEnd) Write([]byte) (int, error) { return 0, errors.New("broken") }

func (r *rig) waits(works bool) *waiterPeer {
	near, far := net.Pipe()
	var end duplex = pipeEnd{near}
	if !works {
		end = brokenEnd{pipeEnd{near}}
	}
	w := &waiterPeer{r.t, far, make(chan string, maxQueued)}
	go func() {
		for lines := bufio.NewScanner(far); lines.Scan(); {
			w.got <- lines.Text()
		}
	}()
	go func() {
		server := newLink(end)
		defer server.close()
		r.onWaiter(nil, server)
	}()
	r.t.Cleanup(w.leave)
	synctest.Wait()
	return w
}

func (w *waiterPeer) leave() {
	w.conn.Close()
	synctest.Wait()
}

// want checks how many wakes came since the last look, and that nothing else came.
func (w *waiterPeer) want(wakes int) {
	w.t.Helper()
	if got := len(w.got); got != wakes {
		w.t.Errorf("the waiter got %d wakes, want %d", got, wakes)
	}
	for len(w.got) > 0 {
		if line := <-w.got; line != `"wake"` {
			w.t.Errorf("the waiter got %s", line)
		}
	}
}

func TestWaiterRequest(t *testing.T) {
	wakeTest(t, "once, and again after a wake or a request that was not written", nil, nil, func(t *testing.T, r *rig) {
		r.advance(reconnectTime)
		r.wantReply(agyStop, armed)
		r.wantReply(agyStop, ok)
		w := r.waits(true)
		r.queue(msg(1))
		r.advance(wakePollEvery)
		w.want(1)
		w.leave()
		if got := r.ask(agyStop, "").sent(); len(got) != 1 || got[0] != armed {
			t.Errorf("after the wake the hook got %q", got)
		}
		h := r.dial(agyStop, "")
		h.want(ok) // no answer to the last request is not a refusal
		r.locked(func() { r.wake.asked = false })
		h = r.dial(agyStop, "")
		h.want(armed)
		h.receipt("refused")
		<-h.done
		r.wantReply(agyStop, armed)
	})
	for name, act := range map[string]func(r *rig) string{
		"Plan Mode": func(r *rig) string { r.op(agyPlan); return agyStop },
		"cancelled": func(*rig) string { return agyCancel },
		"delivery off": func(r *rig) string {
			r.answer("pending", func(object) string { return `{"refused":"DELIVERY_DISABLED"}` })
			r.op(agyTurn)
			return agyStop
		},
		"connected":   func(r *rig) string { r.waits(true); return agyStop },
		"without one": func(r *rig) string { r.locked(func() { r.wake.request = "" }); return agyStop },
	} {
		wakeTest(t, name, nil, nil, func(t *testing.T, r *rig) {
			r.advance(reconnectTime)
			r.wantReply(act(r), ok)
		})
	}
	wakeTest(t, "before a join", nil, func(r *rig) {
		gate := make(chan struct{})
		r.joinGate = func(int) <-chan struct{} { return gate }
	}, func(t *testing.T, r *rig) {
		r.advance(reconnectTime)
		r.wantReply(agyStop, ok)
	})
	wakeTest(t, "a newer turn", nil, nil, func(t *testing.T, r *rig) {
		r.advance(reconnectTime)
		gate := make(chan struct{})
		r.set(func() { r.hold = gate })
		stop, turn := r.dial(agyStop, "written"), r.dial(agyTurn, "written")
		close(gate)
		<-stop.done
		<-turn.done
		synctest.Wait() // until the frames are read
		stop.want(ok)
	})
	for name, connects := range map[string]bool{"the earlier waiter connects": true, "no earlier waiter": false} {
		wakeTest(t, name, nil, nil, func(t *testing.T, r *rig) {
			h := r.dial(agyStop, "written")
			r.advance(reconnectTime - 1)
			h.want()
			if connects {
				r.waits(true)
			}
			r.advance(1)
			h.want(map[bool]string{true: ok, false: armed}[connects])
		})
	}
	wakeTest(t, "a place that opened late", nil, nil, func(t *testing.T, r *rig) {
		r.advance(reconnectTime)
		r.locked(func() { r.wake.opened = r.host.mono() })
		h := r.dial(agyStop, "written")
		r.advance(reconnectTime - 1)
		h.want()
		r.advance(1)
		h.want(armed)
	})
}

func TestAntigravityWake(t *testing.T) {
	wakeTest(t, "once for each message, and a turn claims it", nil, nil, func(t *testing.T, r *rig) {
		w := r.waits(true)
		r.wantReply(agyStop, ok)
		r.queue(msg(1))
		r.advance(10 * wakePollEvery)
		w.want(1)
		r.queue(msg(1), msg(2))
		r.advance(10 * wakePollEvery)
		w.want(1)
		for _, operation := range []string{"claim", "status", "settle"} {
			r.wantSent(operation, 0)
		}
		r.op(agyTurn).notice(msg(1), msg(2))
	})
	wakeTest(t, "not in a turn or in Plan Mode, and a wake that failed is sent to the next waiter", nil, nil, func(t *testing.T, r *rig) {
		r.answer("claim", func(object) string { return `{"dispatch":false}` })
		r.queue(msg(1))
		broken := r.waits(false)
		for _, request := range []string{agyTurn, agyPlan, agyTurn} {
			r.op(request)
			r.forget()
			r.advance(5 * wakePollEvery)
			r.wantSent("pending", 0)
		}
		r.wantReply(agyStop, ok)
		r.advance(wakePollEvery)
		broken.leave()
		next := r.waits(true)
		r.advance(wakePollEvery)
		next.want(1)
	})
	wakeTest(t, "not when a turn began during the read", nil, nil, func(t *testing.T, r *rig) {
		r.answer("claim", func(object) string { return `{"dispatch":false}` })
		w := r.waits(true)
		r.wantReply(agyStop, ok)
		r.queue(msg(1))
		release := r.holds("pending")
		r.advance(wakePollEvery)
		r.dial(agyTurn, "written")
		release()
		w.want(0)
	})
	wakeTest(t, "one read at a time", nil, nil, func(t *testing.T, r *rig) {
		r.waits(true)
		r.wantReply(agyStop, ok)
		r.forget()
		release := r.holds("pending")
		r.advance(5 * wakePollEvery)
		release()
		r.wantSent("pending", 1)
	})
	wakeTest(t, "only the newest waiter", nil, nil, func(t *testing.T, r *rig) {
		older, newer := r.waits(true), r.waits(true)
		r.wantReply(agyStop, ok)
		r.queue(msg(1))
		r.advance(wakePollEvery)
		older.want(0)
		newer.want(1)
		newer.leave()
		r.queue(msg(2))
		r.advance(wakePollEvery)
		older.want(1)
		older.leave()
		r.forget()
		r.advance(5 * wakePollEvery)
		r.wantSent("pending", 0) // nobody waits
	})
	wakeTest(t, "again when the server cannot offer that message any more", func(s *settings) { s.idleRelease = 0 }, nil, func(t *testing.T, r *rig) {
		w := r.waits(true)
		r.wantReply(agyStop, ok)
		r.queue(msg(1))
		r.advance(offerMaxAge)
		w.want(1)
		r.advance(2 * wakePollEvery)
		w.want(1)
	})
	wakeTest(t, "it counts as a use of the session", func(s *settings) { s.idleRelease = 10 * time.Minute }, nil, func(t *testing.T, r *rig) {
		w := r.waits(true)
		r.wantReply(agyStop, ok)
		r.advance(590 * time.Second)
		r.queue(msg(1))
		r.advance(time.Minute)
		w.want(1)
		r.wantEnded(false)
		r.advance(10 * time.Minute) // the polls after it do not count
		r.wantEnded(true)
	})
	wakeTest(t, "a lease that is gone", nil, nil, func(t *testing.T, r *rig) {
		r.waits(true)
		r.wantReply(agyStop, ok)
		r.answer("pending", func(object) string { return `{"refused":"STALE_INSTANCE"}` })
		r.advance(wakePollEvery)
		r.want(1, 1)
	})
	wakeTest(t, "heartbeat reports wake_ready on waiter connect and disconnect", nil, nil, func(t *testing.T, r *rig) {
		r.wantReply(agyStop, armed)
		if got := r.lastBeat(); got.NativeState != nativeIdle || got.WakeReady {
			t.Fatalf("idle without waiter reported %+v", got)
		}
		first := r.waits(true)
		if got := r.lastBeat(); got.NativeState != nativeIdle || !got.WakeReady {
			t.Fatalf("idle with first waiter reported %+v", got)
		}
		second := r.waits(true)
		first.leave()
		if got := r.lastBeat(); !got.WakeReady {
			t.Fatalf("second waiter still connected, got %+v", got)
		}
		second.leave()
		if got := r.lastBeat(); got.NativeState != nativeIdle || got.WakeReady {
			t.Fatalf("after last waiter left, got %+v", got)
		}
	})
}

// newSource is a place in new directories. The path of the temp directory has a space and a quote.
func newSource(t *testing.T) wakeSource {
	t.Helper()
	root, err := os.MkdirTemp("", "wake") // the directory of the test is too long for a socket
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(root) })
	s := wakeSource{
		session: "session-1", state: filepath.Join(root, "s"), temporary: filepath.Join(root, "t w'"),
		program: filepath.Join(root, "program"), script: filepath.Join(root, "script"),
		runs: func(string) bool { return true },
	}
	for _, directory := range []string{s.state, s.temporary} {
		if err := os.Mkdir(directory, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	write(t, s.program, strings.Repeat("program ", 20_000)) // longer than one block of a comparison
	write(t, s.script, "script")
	return s
}

func mustOpen(t *testing.T, s wakeSource) *wakePlace {
	t.Helper()
	place, err := openPlace(s, func(jsontext.Value, *link) {})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(place.close)
	return place
}

func TestWakePlace(t *testing.T) {
	s := newSource(t)
	other := s
	other.session = "session-2"
	first, second := mustOpen(t, s), mustOpen(t, other)
	if first.directory != second.directory || !regexp.MustCompile(`/agent-chat-[0-9a-f]{12}$`).MatchString(first.directory) {
		t.Errorf("the directories are %q and %q", first.directory, second.directory)
	}
	wantNames(t, s.state, "wake.id")
	command := fmt.Sprintf("%s idle %s", quote(filepath.Join(first.directory, waiterProgram)), quote(first.listener.path))
	if !strings.Contains(first.request, "`"+command+"`") || !strings.Contains(command, `t w'\''/`) {
		t.Errorf("the request is %q", first.request)
	}
	first.close()
	wantNames(t, first.directory, filepath.Base(second.listener.path), waiterProgram) // another session uses it
	write(t, filepath.Join(first.directory, waiterScript), "of a Node receiver")
	second.close()
	wantNames(t, s.temporary)
	if third := mustOpen(t, s); third.directory != first.directory || third.request != first.request {
		t.Errorf("the next receiver has another place: %q", third.request)
	}
}

// linuxWake skips a test of the whole openWake: the native receiver runs only on Linux, and without it the waiter is the script
// of the package, which is not beside a test program.
func linuxWake(t *testing.T) {
	t.Helper()
	if runtime.GOOS != "linux" {
		t.Skip("the native receiver runs only on Linux")
	}
}

// The receiver before this one still has the place, because its end is not complete.
func TestWakePlaceOfEarlierReceiver(t *testing.T) {
	linuxWake(t)
	s := newSource(t)
	t.Setenv("TMPDIR", s.temporary)
	earlier := mustOpen(t, s)
	r := newReceiver(settings{directory: s.state, sessionID: s.session}, newHost())
	const later = 3 * placePause
	time.AfterFunc(later, earlier.close)
	r.openWake()
	t.Cleanup(func() { r.wake.place.close() })
	if r.wake.place == nil || r.wake.request != r.wake.place.request {
		t.Fatalf("it has no place, and the request %q", r.wake.request)
	}
	if r.wake.opened < later {
		t.Errorf("the place opened after %v", r.wake.opened)
	}

	next := newReceiver(settings{directory: s.state, sessionID: s.session}, newHost())
	next.closed = true
	next.openWake()
	if took := next.host.mono(); took >= placeWait || next.wake.place != nil {
		t.Errorf("a receiver that ends tried for %v", took)
	}
}

// TestAntigravityRun has the real clocks, the real sockets and a config file.
func TestAntigravityRun(t *testing.T) {
	linuxWake(t)
	s := newSource(t)
	config := filepath.Join(filepath.Dir(s.state), "config.json")
	write(t, config, `{"chatEnabled":true,"directory":"`+s.state+`","serverOrigin":"https://chat.example","hostToken":"synthetic-host-token","python":"/usr/bin/python3"}`)
	t.Setenv("AGENT_CHAT_ANTIGRAVITY_CONFIG", config)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "")
	t.Setenv("AGENT_CHAT_CONNECTION_KEY_DIGEST", "")
	t.Setenv("TMPDIR", s.temporary)
	r := &rig{t: t}
	ended := make(chan error, 1)
	go func() {
		ended <- run(local.Antigravity, []string{s.session, fmt.Sprint(os.Getpid())}, func(q joinRequest) (worker, error) {
			r.receiver = newReceiver(settings{directory: q.directory}, newHost()) // the double needs only its directory
			r.set(func() { r.boots = append(r.boots, q.bootID) })
			return &doubleWorker{r: r, id: q.bootID, ended: make(chan struct{})}, nil
		})
	}()
	found := func(pattern string) string {
		t.Helper()
		for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond) {
			if paths, err := filepath.Glob(pattern); err == nil && len(paths) == 1 {
				return paths[0]
			}
		}
		t.Fatalf("no %s", pattern)
		return ""
	}
	found(filepath.Join(s.temporary, "agent-chat-*", "*.sock"))
	turn := dial(t, found(filepath.Join(s.state, "antigravity-*.sock")))
	say(t, turn, map[string]any{"op": "turn", "owner_pid": os.Getpid(), "setup_hash": "other"})
	hear(t, turn, retired)
	select {
	case err := <-ended:
		if err != nil {
			t.Error(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the receiver did not end")
	}
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(time.Millisecond) {
		if entries, err := os.ReadDir(s.temporary); err == nil && len(entries) == 0 {
			return
		}
	}
	t.Error("the place of the wake is still there")
}

func TestWakePlaceStays(t *testing.T) {
	for name, prepare := range map[string]func(s wakeSource, p *wakePlace){
		"another file": func(_ wakeSource, p *wakePlace) { write(t, filepath.Join(p.directory, "other"), "") },
		"a held lock": func(s wakeSource, _ *wakePlace) {
			write(t, filepath.Join(s.state, "wake.lock"), fmt.Sprintf("%d - t", os.Getpid()))
		},
	} {
		s := newSource(t)
		p := mustOpen(t, s)
		prepare(s, p)
		p.close()
		if _, err := os.Stat(filepath.Join(p.directory, waiterProgram)); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// A new file for each receiver would give each waiter that runs its own copy in memory. A command in the sandbox can replace
// the copy, and the next receiver puts it back.
func TestWaiterCopy(t *testing.T) {
	overwrite := func(path, text string) error { return os.WriteFile(path, []byte(text), 0) }
	for name, c := range map[string]struct {
		change func(path, program string) error
		kept   bool
	}{
		"the same":     {func(string, string) error { return nil }, true},
		"no file":      {func(path, _ string) error { return os.Remove(path) }, false},
		"another byte": {func(path, program string) error { return overwrite(path, program[:len(program)-1]+"X") }, false},
		"a byte less":  {func(path, program string) error { return overwrite(path, program[:len(program)-1]) }, false},
		"a byte more":  {func(path, program string) error { return overwrite(path, program+"X") }, false},
		"another mode": {func(path, _ string) error { return os.Chmod(path, 0o755) }, false},
		"a second name": {func(path, _ string) error {
			return os.Link(path, filepath.Join(filepath.Dir(path), "second"))
		}, false},
		"a link": {func(path, _ string) error {
			return errors.Join(os.Rename(path, path+"2"), os.Symlink(path+"2", path))
		}, false},
		"a FIFO": {func(path, _ string) error { return errors.Join(os.Remove(path), syscall.Mkfifo(path, 0o700)) }, false},
	} {
		t.Run(name, func(t *testing.T) {
			s := newSource(t)
			raw, err := os.ReadFile(s.program)
			if err != nil {
				t.Fatal(err)
			}
			other := s
			other.session = "session-2" // it keeps the directory
			path := filepath.Join(mustOpen(t, other).directory, waiterProgram)
			before, err := os.Lstat(path)
			if err != nil {
				t.Fatal(err)
			}
			if err := c.change(path, string(raw)); err != nil {
				t.Fatal(err)
			}
			mustOpen(t, s)
			after, err := os.Lstat(path)
			if err != nil {
				t.Fatal(err)
			}
			now, err := os.ReadFile(path)
			if err != nil || string(now) != string(raw) || after.Mode() != 0o700 {
				t.Errorf("the copy has %d bytes and the mode %v, %v", len(now), after.Mode(), err)
			}
			if kept := os.SameFile(before, after) && after.ModTime().Equal(before.ModTime()); kept != c.kept {
				t.Errorf("the file was kept: %v", kept)
			}
		})
	}
}

func TestPutWaiterMaxDisconnected(t *testing.T) {
	s := newSource(t)
	socket := filepath.Join(s.temporary, "id.sock")
	for _, c := range []struct {
		name       string
		runs       bool
		max        int64
		wantSuffix string
	}{
		{"native disabled", true, 0, ""},
		{"native enabled", true, 30, " 30"},
		{"node disabled", false, 0, ""},
		{"node enabled", false, 30, " 30"},
	} {
		src := s
		src.runs = func(string) bool { return c.runs }
		command, err := src.putWaiter(s.temporary, "id", socket, c.max)
		if err != nil {
			t.Fatal(err)
		}
		var want string
		if c.runs {
			want = fmt.Sprintf("%s idle %s", quote(filepath.Join(s.temporary, waiterProgram)), quote(socket))
		} else {
			want = fmt.Sprintf("node %s %s", quote(filepath.Join(s.temporary, waiterScript)), quote("id"))
		}
		if want += c.wantSuffix; command != want {
			t.Errorf("%s: %q, want %q", c.name, command, want)
		}
	}
	withLimit := s
	withLimit.maxDisconnected = 45
	p := mustOpen(t, withLimit)
	command := fmt.Sprintf("%s idle %s 45", quote(filepath.Join(p.directory, waiterProgram)), quote(p.listener.path))
	if !strings.Contains(p.request, "`"+command+"`") {
		t.Errorf("the request is %q", p.request)
	}
}

func TestWakePlaceConsumesExpired(t *testing.T) {
	s := newSource(t)
	directory, err := wakeDirectory(s.temporary, s.state)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256([]byte(s.session))
	socket := filepath.Join(directory, hex.EncodeToString(sum[:])[:12]+".sock")
	write(t, socket+".expired", "")
	p, err := openPlace(s, func(jsontext.Value, *link) {})
	if err != nil {
		t.Fatal(err)
	}
	defer p.close()
	if !p.expired {
		t.Error("the place did not report the expired waiter")
	}
	if _, err := os.Lstat(socket + ".expired"); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the marker stays: %v", err)
	}
}

func TestWakePlaceClosePreservesExpired(t *testing.T) {
	s := newSource(t)
	p := mustOpen(t, s)
	directory, socket := p.directory, p.listener.path
	write(t, socket+".expired", "")
	p.close()
	wantNames(t, directory, filepath.Base(socket+".expired"), waiterProgram)
	next := mustOpen(t, s)
	if !next.expired {
		t.Error("the next place did not report the preserved expired waiter")
	}
	if _, err := os.Lstat(socket + ".expired"); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the marker stays: %v", err)
	}
}

func TestWakePlacePreservesTTLHandoffAcrossClose(t *testing.T) {
	for name, writeBefore := range map[string]bool{"expiry before close": true, "release before expiry": false} {
		t.Run(name, func(t *testing.T) {
			s := newSource(t)
			s.maxDisconnected = 45
			p := mustOpen(t, s)
			p.armed()
			directory, socket := p.directory, p.listener.path
			if writeBefore {
				write(t, socket+".expired", "")
			}
			p.close()
			if info, err := os.Lstat(directory); err != nil || !info.IsDir() || info.Mode().Perm() != 0o700 {
				t.Fatalf("the wake directory after close is %v, %v", info, err)
			}
			if !writeBefore {
				write(t, socket+".expired", "")
			}
			if info, err := os.Lstat(socket + ".expired"); err != nil || !info.Mode().IsRegular() || info.Size() != 0 {
				t.Fatalf("the marker is %v, %v", info, err)
			}
			next := mustOpen(t, s)
			if !next.expired {
				t.Error("the next place did not report the expired waiter")
			}
			if _, err := os.Lstat(socket + ".expired"); !errors.Is(err, fs.ErrNotExist) {
				t.Errorf("the marker stays: %v", err)
			}
			if _, err := os.Lstat(ttlMarker(socket)); !errors.Is(err, fs.ErrNotExist) {
				t.Errorf("the TTL handoff stays after consumption: %v", err)
			}
			next.close()
			if _, err := os.Lstat(directory); !errors.Is(err, fs.ErrNotExist) {
				t.Errorf("the directory stays after the consumed close: %v", err)
			}
		})
	}
}

func TestWakePlaceAbandonedTTLHandoffExpires(t *testing.T) {
	s := newSource(t)
	s.maxDisconnected = 30
	p := mustOpen(t, s)
	p.armed()
	directory, socket := p.directory, p.listener.path
	p.close()
	if _, err := os.Lstat(directory); err != nil {
		t.Fatalf("a fresh arm lease did not keep the directory: %v", err)
	}
	if _, err := os.Lstat(ttlMarker(socket)); err != nil {
		t.Fatalf("the TTL lease is gone: %v", err)
	}
	write(t, ttlMarker(socket), "0\n")
	next := mustOpen(t, s)
	if _, err := os.Lstat(ttlMarker(socket)); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("an expired arm lease stays after reopen: %v", err)
	}
	next.close()
	if _, err := os.Lstat(directory); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the directory stays after the expired arm close: %v", err)
	}
}

func TestWakePlaceRemovesTTLHandoffWhenDisabled(t *testing.T) {
	s := newSource(t)
	s.maxDisconnected = 45
	p := mustOpen(t, s)
	p.armed()
	directory, socket := p.directory, p.listener.path
	p.close()
	if _, err := os.Lstat(directory); err != nil {
		t.Fatalf("the wake directory after close: %v", err)
	}
	disabled := s
	disabled.maxDisconnected = 0
	next := mustOpen(t, disabled)
	if _, err := os.Lstat(ttlMarker(socket)); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the TTL handoff stays after disablement: %v", err)
	}
	next.close()
	if _, err := os.Lstat(directory); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("the directory stays after disablement close: %v", err)
	}
}

func TestConsumeExpiredChecks(t *testing.T) {
	for name, prepare := range map[string]struct {
		make    func(t *testing.T, path string)
		consume bool
	}{
		"empty":     {func(t *testing.T, path string) { write(t, path, "") }, true},
		"content":   {func(t *testing.T, path string) { write(t, path, "x") }, false},
		"symlink":   {func(t *testing.T, path string) { os.Symlink("nowhere", path) }, false},
		"hard link": {func(t *testing.T, path string) { write(t, path, ""); os.Link(path, path+".2") }, false},
		"directory": {func(t *testing.T, path string) { os.Mkdir(path, 0o700) }, false},
	} {
		t.Run(name, func(t *testing.T) {
			directory := t.TempDir()
			socket := filepath.Join(directory, "s")
			path := socket + ".expired"
			prepare.make(t, path)
			if got := consumeExpired(socket); got != prepare.consume {
				t.Errorf("consume is %v, want %v", got, prepare.consume)
			}
		})
	}
}

func TestNodeWaiterWithoutPrograms(t *testing.T) {
	s := newSource(t)
	s.runs = func(string) bool { return false }
	p := mustOpen(t, s)
	path := filepath.Join(p.directory, waiterScript)
	id := strings.TrimSuffix(filepath.Base(p.listener.path), ".sock")
	if want := "`node " + quote(path) + " " + quote(id) + "`"; !strings.Contains(p.request, want) {
		t.Errorf("the request is %q", p.request)
	}
	if text, err := os.ReadFile(path); string(text) != "script" {
		t.Errorf("the copy is %q, %v", text, err)
	}
	p.close()
	wantNames(t, s.temporary)
}

func TestNoWakePlace(t *testing.T) {
	for name, prepare := range map[string]func(t *testing.T, s *wakeSource) error{
		"a temp directory that others can write to": func(_ *testing.T, s *wakeSource) error { return os.Chmod(s.temporary, 0o777) },
		"a relative temp directory":                 func(_ *testing.T, s *wakeSource) error { s.temporary = "t"; return nil },
		"a long path": func(_ *testing.T, s *wakeSource) error {
			s.temporary = filepath.Join(s.temporary, strings.Repeat("x", 100))
			return os.Mkdir(s.temporary, 0o700)
		},
		"a directory that is open to others": func(t *testing.T, s *wakeSource) error {
			return os.Chmod(mustOpen(t, *s).directory, 0o755)
		},
		"a link in place of the directory": func(t *testing.T, s *wakeSource) error {
			p := mustOpen(t, *s)
			p.close()
			return errors.Join(os.Mkdir(s.temporary+"2", 0o700), os.Symlink(s.temporary+"2", p.directory))
		},
		"no program": func(_ *testing.T, s *wakeSource) error { return os.Remove(s.program) },
		"a name file for others": func(t *testing.T, s *wakeSource) error {
			mustOpen(t, *s).close()
			return os.Chmod(filepath.Join(s.state, "wake.id"), 0o644)
		},
		"a name file with two names": func(t *testing.T, s *wakeSource) error {
			mustOpen(t, *s).close()
			return os.Link(filepath.Join(s.state, "wake.id"), filepath.Join(s.state, "2"))
		},
		"a name file that is a link": func(_ *testing.T, s *wakeSource) error {
			return os.Symlink(s.program, filepath.Join(s.state, "wake.id"))
		},
		"a name file that is too long": func(t *testing.T, s *wakeSource) error {
			write(t, filepath.Join(s.state, "wake.id"), strings.Repeat("a", maxTokenBytes+1))
			return nil
		},
	} {
		t.Run(name, func(t *testing.T) {
			s := newSource(t)
			if err := prepare(t, &s); err != nil {
				t.Fatal(err)
			}
			if p, err := openPlace(s, func(jsontext.Value, *link) {}); err == nil {
				p.close()
				t.Error("it has a place")
			}
			if _, err := os.Lstat(filepath.Join(s.state, "wake.lock")); !errors.Is(err, fs.ErrNotExist) {
				t.Errorf("the lock: %v", err)
			}
		})
	}
}

func TestWakePlaceRecovers(t *testing.T) {
	old := time.Now().Add(-wakeLockStale - time.Second)
	for name, c := range map[string]struct {
		file, text string
		old        bool
	}{
		"an empty name file":             {"wake.id", "", false},
		"another text in the name file":  {"wake.id", "not a name\n", false},
		"a lock of a process that ended": {"wake.lock", fmt.Sprintf("%d - t\n", deadPID(t)), false},
		"an old empty lock":              {"wake.lock", "", true},
		"an old lock with another text":  {"wake.lock", "not a holder", true},
	} {
		t.Run(name, func(t *testing.T) {
			s := newSource(t)
			path := filepath.Join(s.state, c.file)
			write(t, path, c.text)
			if c.old {
				if err := os.Chtimes(path, old, old); err != nil {
					t.Fatal(err)
				}
			}
			mustOpen(t, s)
			wantNames(t, s.state, "wake.id")
		})
	}
	path := filepath.Join(t.TempDir(), "wake.lock")
	write(t, path, "")
	if err := takeWakeLock(path); !errors.Is(err, errReceiverRunning) {
		t.Errorf("it replaced a new lock without a holder: %v", err)
	}
	write(t, path, fmt.Sprintf("%d - t\n", os.Getpid()))
	if err := os.Chtimes(path, old, old); err != nil {
		t.Fatal(err)
	}
	if err := takeWakeLock(path); !errors.Is(err, errReceiverRunning) {
		t.Errorf("it replaced an old lock of a process that runs: %v", err)
	}
}

func TestWakeParity(t *testing.T) {
	src, wakeJS := readShared(t, "../antigravity/lib/receiver.js"), readShared(t, "../antigravity/lib/wake.js")
	for _, c := range []struct {
		name, src string
		got       float64
	}{
		{"POLL_MS", src, float64(wakePollEvery.Milliseconds())},
		{"RECONNECT_MS", src, float64(reconnectTime.Milliseconds())},
		{"OFFER_MAX_AGE_MS", src, float64(offerMaxAge.Milliseconds())},
		{"LOCK_WAIT_MS", wakeJS, float64(wakeLockWait.Milliseconds())},
		{"LOCK_STALE_MS", wakeJS, float64(wakeLockStale.Milliseconds())},
		{"MAX_TOKEN_BYTES", wakeJS, maxTokenBytes},
	} {
		if want := number(t, c.src, `(?m)^const `+c.name+` = ([0-9_]+)n?(?: //.*)?$`); c.got != want {
			t.Errorf("%s: Go has %v, JavaScript has %v", c.name, c.got, want)
		}
	}
	if want := number(t, src, `link\.next\(([0-9_]+)\), "refused"\)`); float64(refusalWait.Milliseconds()) != want {
		t.Errorf("refusalWait: JavaScript has %v ms", want)
	}
	if want := find(t, wakeJS, `const TOKEN_RE = /(.+)/`); wakeToken.String() != want {
		t.Errorf("wakeToken: JavaScript has %s", want)
	}
	for _, text := range []string{
		`"wake.id"`, `"wake.lock"`, "`agent-chat-${fresh}`",
		"`${process.pid} ${processStartTime(process.pid) ?? \"-\"} ${randomUUID()}\\n`",
		"`${createHash(\"sha256\").update(conversationId).digest(\"hex\").slice(0, 12)}.sock`",
		"`node ${quote(script)} ${quote(basename(socket, \".sock\"))}`",
	} {
		if !strings.Contains(wakeJS, text) {
			t.Errorf("wake.js has no %s", text)
		}
	}
	var parts []string
	for _, line := range regexp.MustCompile("(?m)^  [\"`](.+)[\"`],$").FindAllStringSubmatch(readShared(t, "../antigravity/lib/channel.js"), -1) {
		parts = append(parts, strings.NewReplacer("\\`", "`", "${command}", "COMMAND").Replace(line[1]))
	}
	if want := strings.Join(parts, " "); armText("COMMAND") != want {
		t.Errorf("the request is %q in JavaScript", want)
	}
}
