package receiver

import (
	"bytes"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"testing"
	"testing/iotest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

func dial(t *testing.T, path string) *link {
	t.Helper()
	conn, err := net.Dial("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	return newLink(conn.(*net.UnixConn))
}

func say(t *testing.T, l *link, value any) {
	t.Helper()
	if err := l.send(value); err != nil {
		t.Fatal(err)
	}
}

func hear(t *testing.T, l *link, want string) {
	t.Helper()
	if got := l.next(5 * time.Second); string(got) != want {
		t.Fatalf("got frame %q, want %q", got, want)
	}
}

// answers fails unless the listener on the path is the one that gives this name.
func answers(t *testing.T, path, name string) {
	t.Helper()
	l := dial(t, path)
	say(t, l, map[string]int{})
	hear(t, l, `{"name":"`+name+`"}`)
}

func naming(name string) func(jsontext.Value, *link) {
	return func(_ jsontext.Value, l *link) { l.send(map[string]string{"name": name}) }
}

func mustListen(t *testing.T, path, name string) *listener {
	t.Helper()
	l, err := listen(path, naming(name))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { l.close(nil) })
	return l
}

func wantNames(t *testing.T, dir string, want ...string) {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Error(err)
	}
	var got []string
	for _, entry := range entries {
		got = append(got, entry.Name())
	}
	if !slices.Equal(got, want) {
		t.Errorf("the directory holds %q, want %q", got, want)
	}
}

// deadSocket leaves what a killed receiver leaves: a socket file without a listener.
func deadSocket(t *testing.T, path string) {
	t.Helper()
	l, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	l.SetUnlinkOnClose(false)
	l.Close()
}

func write(t *testing.T, path, text string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
}

func deadPID(t *testing.T) int {
	t.Helper()
	cmd := exec.CommandContext(t.Context(), "true")
	if err := cmd.Run(); err != nil {
		t.Fatal(err)
	}
	return cmd.Process.Pid
}

func TestConversation(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "s.sock")
	left := make(chan struct{})
	l, err := listen(path, func(first jsontext.Value, l *link) {
		l.send(first)
		l.send(l.next(5 * time.Second))
		<-l.closed
		close(left)
	})
	if err != nil {
		t.Fatal(err)
	}
	wantNames(t, dir, "s.sock")
	if info, err := os.Lstat(path); err != nil || info.Mode() != fs.ModeSocket|0o600 {
		t.Fatalf("the socket is %v, %v", info, err)
	}
	peer := dial(t, path)
	say(t, peer, map[string]string{"op": "start"})
	hear(t, peer, `{"op":"start"}`)
	say(t, peer, map[string]string{"op": "done"})
	hear(t, peer, `{"op":"done"}`)
	peer.close()
	select {
	case <-left:
	case <-time.After(5 * time.Second):
		t.Fatal("the handler does not see that its peer left")
	}
	l.close(nil)
	l.close(func() { t.Error("a second close runs its step") })
	wantNames(t, dir)
}

func TestNextLimit(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.sock")
	mustListen(t, path, "a")
	peer := dial(t, path)
	if got := peer.next(time.Millisecond); got != nil {
		t.Fatalf("got frame %q", got)
	}
}

func TestFrames(t *testing.T) {
	object := func(size int) string { return `{"p":"` + strings.Repeat("x", size-8) + `"}` }
	for _, c := range []struct {
		name, stream string
		want         int
	}{
		{"two objects", "{}\n{\"a\":1}\n", 2},
		{"white space", " {} \r\n", 1},
		{"a repeated name", `{"a":1,"a":2}` + "\n", 1},
		{"a lone surrogate", `{"a":"\ud800"}` + "\n", 1},
		{"invalid UTF-8", "{\"a\":\"\xff\"}\n", 1},
		{"no newline", "{}", 0},
		{"the longest line", object(maxLine) + "\n{}\n", 2},
		{"a line that is one byte longer", object(maxLine+1) + "\n{}\n", 0},
		{"no JSON after an object", "{}\n{no\n{}\n", 1},
		{"an empty line", "\n{}\n", 0},
		{"an array", "[1]\n{}\n", 0},
		{"null", "null\n{}\n", 0},
		{"two objects on one line", "{}{}\n", 0},
	} {
		t.Run(c.name, func(t *testing.T) {
			for name, stream := range map[string]io.Reader{"whole": strings.NewReader(c.stream), "bytes": iotest.OneByteReader(strings.NewReader(c.stream))} {
				if got := len(slices.Collect(frames(stream))); got != c.want {
					t.Errorf("%s: got %d frames, want %d", name, got, c.want)
				}
			}
		})
	}
}

// A line without an end must not fill the memory: the reader stops at the first byte above the limit.
func TestFramesStopAtLimit(t *testing.T) {
	stream := strings.NewReader(strings.Repeat("x", 4*maxLine))
	for range frames(stream) {
		t.Error("got a frame")
	}
	if read := int(stream.Size()) - stream.Len(); read > maxLine+1024 {
		t.Errorf("read %d bytes", read)
	}
}

func FuzzFrames(f *testing.F) {
	f.Add([]byte("{\"a\":1}\n [] \n"))
	f.Add([]byte("{\"a\":\"\xff\\ud800\"}\n{\"a\":1,\"a\":2}\n{"))
	f.Add([]byte(`{"p":"` + strings.Repeat("x", maxLine-8) + "\"}\n{}\n"))
	f.Fuzz(func(t *testing.T, stream []byte) {
		var want []string
		lines := bytes.Split(stream, []byte("\n"))
		for _, line := range lines[:len(lines)-1] { // the last one has no newline
			var object map[string]jsontext.Value
			if len(line) > maxLine || json.Unmarshal(line, &object, local.LikeNode) != nil || object == nil {
				break
			}
			want = append(want, string(line))
		}
		var got []string
		for frame := range frames(bytes.NewReader(stream)) {
			got = append(got, string(frame))
		}
		if !slices.Equal(got, want) {
			t.Errorf("got %q, want %q", got, want)
		}
	})
}

func TestBadPeer(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.sock")
	l, err := listen(path, func(first jsontext.Value, l *link) { <-l.closed })
	if err != nil {
		t.Fatal(err)
	}
	defer l.close(nil)
	for name, text := range map[string]string{
		"a line that is too long": strings.Repeat("x", 2*maxLine),
		"no object":               "[]\n",
		"a flood":                 strings.Repeat("{}\n", 4*maxQueued),
	} {
		conn, err := net.Dial("unix", path)
		if err != nil {
			t.Fatal(err)
		}
		conn.SetDeadline(time.Now().Add(5 * time.Second))
		conn.Write([]byte(text)) // fails when the listener closes first
		if _, err := conn.Read(make([]byte, 1)); err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
			t.Errorf("%s: the connection stays open: %v", name, err)
		}
		conn.Close()
	}
}

func TestListenOverPath(t *testing.T) {
	for _, c := range []struct {
		name     string
		prepare  func(t *testing.T, path string)
		err      error
		replaced bool
	}{
		{"a free path", func(*testing.T, string) {}, nil, false},
		{"a dead socket", deadSocket, nil, true},
		{"a live listener", func(t *testing.T, path string) { mustListen(t, path, "live") }, errReceiverRunning, false},
		{"a live listener with a missing path", func(t *testing.T, path string) {
			mustListen(t, path, "live")
			os.Remove(path)
		}, nil, false},
		{"a file", func(t *testing.T, path string) { write(t, path, "") }, errSocketUnsafe, false},
		{"a symbolic link to a dead socket", func(t *testing.T, path string) {
			deadSocket(t, path+"2")
			if err := os.Symlink(path+"2", path); err != nil {
				t.Fatal(err)
			}
		}, errSocketUnsafe, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "s.sock")
			c.prepare(t, path)
			before, _ := os.Lstat(path)
			l, err := listen(path, naming("new"))
			if !errors.Is(err, c.err) {
				t.Fatalf("got error %v, want %v", err, c.err)
			}
			if _, err := os.Lstat(path + ".bind"); !errors.Is(err, fs.ErrNotExist) {
				t.Errorf("the bind lock is not released: %v", err)
			}
			if err != nil {
				if after, err := os.Lstat(path); err != nil || !os.SameFile(before, after) {
					t.Error("the path was replaced")
				}
				return
			}
			defer l.close(nil)
			if l.replaced != c.replaced {
				t.Errorf("replaced is %v", l.replaced)
			}
			answers(t, path, "new")
		})
	}
}

// A live receiver whose queue of connections is full refuses with EAGAIN on Linux, which is no proof that it is gone.
func TestFullBacklogIsLive(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("another system reports a full backlog in another way")
	}
	path := filepath.Join(t.TempDir(), "s.sock")
	fd, err := syscall.Socket(syscall.AF_UNIX, syscall.SOCK_STREAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer syscall.Close(fd)
	if err := errors.Join(syscall.Bind(fd, &syscall.SockaddrUnix{Name: path}), syscall.Listen(fd, 0)); err != nil {
		t.Fatal(err)
	}
	dial(t, path)
	if _, err := net.Dial("unix", path); !errors.Is(err, syscall.EAGAIN) {
		t.Fatalf("the backlog is not full: %v", err)
	}
	if _, err := listen(path, naming("new")); !errors.Is(err, errReceiverRunning) {
		t.Fatalf("got error %v", err)
	}
	if _, err := os.Lstat(path); err != nil {
		t.Error(err)
	}
}

func TestSocketPathLimit(t *testing.T) {
	dir := t.TempDir()
	for name, path := range map[string]string{
		"public":  filepath.Join(dir, strings.Repeat("s", local.MaxSocketPath-len(dir))),
		"private": filepath.Join(dir, strings.Repeat("d", local.MaxSocketPath-len(dir)-len("//s")), "s"),
	} {
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			t.Fatal(err)
		}
		if _, err := listen(path, naming("new")); !errors.Is(err, errSocketPath) {
			t.Errorf("%s: got error %v for a path of %d bytes", name, err, len(path))
		}
		if name == "private" {
			wantNames(t, filepath.Dir(path))
		}
	}
}

func TestCloseLeavesSuccessor(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "s.sock")
	old := mustListen(t, path, "old")
	os.Remove(path)
	successor := mustListen(t, path, "successor")
	stepped := false
	old.close(func() { stepped = true })
	if !stepped {
		t.Error("the step does not depend on the path")
	}
	answers(t, path, "successor")
	successor.close(nil)
	wantNames(t, dir)
}

func TestCloseStep(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "s.sock")
	l := mustListen(t, path, "old")
	stepped := false
	l.close(func() {
		stepped = true
		wantNames(t, dir, "s.sock", "s.sock.bind")
		if _, err := listen(path, naming("new")); !errors.Is(err, errReceiverRunning) {
			t.Errorf("a successor got %v during the step", err)
		}
	})
	if !stepped {
		t.Error("the step did not run")
	}
	wantNames(t, dir)
}

func TestCloseWithoutLock(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.sock")
	l := mustListen(t, path, "old")
	held := fmt.Sprintf("%d - successor", os.Getpid())
	write(t, path+".bind", held)
	l.close(func() { t.Error("the step ran without the lock") })
	if got, err := readLock(path + ".bind"); got != held {
		t.Errorf("the lock holds %q, %v", got, err)
	}
	if _, err := net.Dial("unix", path); !errors.Is(err, syscall.ECONNREFUSED) {
		t.Errorf("the path is gone or still answers: %v", err)
	}
}

// The close comes before the listener has accepted a client that is already connected.
func TestCloseServesBacklog(t *testing.T) {
	path := filepath.Join(t.TempDir(), "s.sock")
	socket, own, err := publish(path+"2", path)
	if err != nil {
		t.Fatal(err)
	}
	peer := dial(t, path)
	socket.SetDeadline(time.Unix(1, 0)) // as close does
	l := &listener{path: path, own: own, socket: socket, done: make(chan struct{})}
	l.accept(naming("old"))
	say(t, peer, map[string]int{})
	hear(t, peer, `{"name":"old"}`)
	if _, err := net.Dial("unix", path); !errors.Is(err, syscall.ECONNREFUSED) {
		t.Errorf("the listener still answers: %v", err)
	}
}

func TestBindLock(t *testing.T) {
	self, start := os.Getpid(), processStartTime(os.Getpid())
	dead := fmt.Sprintf("%d - token", deadPID(t))
	for _, c := range []struct {
		name, line string
		taken      bool
	}{
		{"empty", "", false},
		{"no holder line", "not a holder line", false},
		{"a pid alone", "1234", false},
		{"pid 0", "0 - t", false},
		{"no number", "abc - t", false},
		{"a fourth field", dead + " extra", false},
		{"too large", dead + strings.Repeat("x", maxLockBytes), false},
		{"a live holder", fmt.Sprintf("%d %s t", self, start), false},
		{"a live holder without a start time", fmt.Sprintf("%d - t", self), false},
		{"a dead holder", dead, true},
		{"a pid of another process", fmt.Sprintf("%d %s1 t", self, start), start != ""},
	} {
		t.Run(c.name, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, "bind")
			write(t, path, c.line)
			err := takeBindLock(path)
			if want := map[bool]error{false: errReceiverRunning, true: nil}[c.taken]; !errors.Is(err, want) {
				t.Fatalf("got error %v, want %v", err, want)
			}
			wantNames(t, dir, "bind")
			got, err := os.ReadFile(path)
			if err != nil || (string(got) == c.line) == c.taken {
				t.Errorf("the lock holds %q, %v", got, err)
			}
		})
	}
}

func TestBindLockWithoutDirectory(t *testing.T) {
	if err := takeBindLock(filepath.Join(t.TempDir(), "missing", "bind")); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("got error %v", err)
	}
}

// Another contender is between the two names of a takeover, or was killed there.
func TestRetiredNameStandsBack(t *testing.T) {
	path := filepath.Join(t.TempDir(), "bind")
	write(t, path, fmt.Sprintf("%d - token", deadPID(t)))
	seen, err := readLock(path)
	if err != nil {
		t.Fatal(err)
	}
	// The name that JavaScript gives: the start of the SHA-256 digest of the line.
	sum, err := exec.CommandContext(t.Context(), "sha256sum", path).Output()
	if err != nil {
		t.Skip("no sha256sum:", err)
	}
	write(t, path+".retired-"+string(sum[:16]), seen)
	if err := takeBindLock(path); !errors.Is(err, errReceiverRunning) {
		t.Errorf("got error %v", err)
	}
	if now, err := readLock(path); now != seen {
		t.Errorf("the lock holds %q, %v", now, err)
	}
}

func TestRetireWithOldReading(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "bind")
	successor := fmt.Sprintf("%d - successor", os.Getpid())
	write(t, path, successor)
	if !retireLock(path, fmt.Sprintf("%d - old", deadPID(t))) {
		t.Error("the caller must look at the lock again")
	}
	if now, err := readLock(path); now != successor {
		t.Errorf("the lock holds %q, %v", now, err)
	}
	wantNames(t, dir, "bind")
}

func TestSocketParity(t *testing.T) {
	core := readShared(t, "ipc-core.js")
	for _, p := range []struct {
		pattern string
		got     int64
	}{
		{`const MAX_LINE = ([0-9]+) \* 1024`, maxLine / 1024},
		{`const MAX_LOCK_BYTES = ([0-9]+)`, maxLockBytes},
		{`(?s)function takeBindLock.+?attempt < ([0-9]+)`, lockAttempts},
		{`connectImpl\(path, \{ timeoutMs: ([0-9]+) \}\)`, probeTimeout.Milliseconds()},
		{`session\.next\(([0-9]+)\)`, firstTimeout.Milliseconds()},
		{`const MAX_PATH_BYTES = ([0-9]+)`, local.MaxSocketPath},
	} {
		if want := number(t, core+readShared(t, "../claude-code/lib/ipc.js"), p.pattern); float64(p.got) != want {
			t.Errorf("%s: Go has %d, JavaScript has %v", p.pattern, p.got, want)
		}
	}
}
