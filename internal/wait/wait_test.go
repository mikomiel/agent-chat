//go:build linux

package wait

import (
	"bufio"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"testing/synctest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// talk runs converse against a receiver that answers with the line, in two parts. It returns the exit code and the
// outcome in the receipt, or "" without a receipt.
func talk(notice io.Writer, line string) (code int, outcome string) {
	ours, theirs := net.Pipe()
	defer theirs.Close()
	receipt := make(chan string, 1)
	go func() {
		defer close(receipt)
		reader := bufio.NewReader(theirs)
		_, _ = reader.ReadBytes('\n')
		_, _ = io.WriteString(theirs, line[:len(line)/2])
		_, _ = io.WriteString(theirs, line[len(line)/2:])
		var done struct{ Op, Outcome string }
		if raw, err := reader.ReadBytes('\n'); err == nil && json.Unmarshal(raw, &done, json.MatchCaseInsensitiveNames(true)) == nil && done.Op == "done" {
			receipt <- done.Outcome
		}
	}()
	code = converse(ours, request{HoldMS: 10_000}, notice, os.Getppid)
	ours.Close()
	return code, <-receipt
}

func TestReply(t *testing.T) {
	now, err := local.SinceMS()
	if err != nil {
		t.Fatal(err)
	}
	longest, long := strings.Repeat("x", 10_000), strings.Repeat("x", 10_001)
	padded := func(length int) string {
		const start, end = `{"context":"hi","pad":"`, `"}`
		return start + strings.Repeat("x", length-len(start)-len(end)) + end
	}
	for name, c := range map[string]struct{ line, notice, outcome string }{
		"notice":                     {`{"context":"za\u017c \ud83d\ude00\n"}`, "zaż 😀\n", "written"},
		"longest notice":             {`{"context":"` + longest + `"}`, longest, "written"},
		"long notice":                {`{"context":"` + long + `"}`, "", "refused"},
		"long in bytes":              {`{"context":"` + strings.Repeat("ż", 5_001) + `"}`, "", "refused"},
		"in time":                    {fmt.Sprintf(`{"context":"hi","write_by":%f}`, now+60_000), "hi", "written"},
		"too late":                   {fmt.Sprintf(`{"context":"hi","write_by":%f}`, now-1), "", "refused"},
		"write_by a string":          {`{"context":"hi","write_by":"1"}`, "", "refused"},
		"write_by null":              {`{"context":"hi","write_by":null}`, "", "refused"},
		"write_by bool":              {`{"context":"hi","write_by":true}`, "", "refused"},
		"write_by object":            {`{"context":"hi","write_by":{}}`, "", "refused"},
		"write_by overflow":          {`{"context":"hi","write_by":1e309}`, "", "refused"},
		"write_by negative overflow": {`{"context":"hi","write_by":-1e309}`, "", "refused"},
		"longest line":               {padded(65_536), "hi", "written"},
		"long line":                  {padded(65_537), "", ""},
		"cancelled":                  {`{"cancelled":true}`, "", ""},
		"retired":                    {`{"retired":true,"context":"hi"}`, "", ""},
		"empty context":              {`{"context":""}`, "", ""},
		"context a number":           {`{"context":5}`, "", ""},
		"other case":                 {`{"Context":"hi"}`, "", ""},
		"array":                      {`[1]`, "", ""},
		"not JSON":                   {`{`, "", ""},
	} {
		var notice strings.Builder
		code, outcome := talk(&notice, c.line+"\n")
		if code == 2 != (c.outcome == "written") || code != 0 && code != 2 || notice.String() != c.notice || outcome != c.outcome {
			t.Errorf("%s: got code %d, %.40q, receipt %q; want %.40q, %q", name, code, notice.String(), outcome, c.notice, c.outcome)
		}
	}
}

type broken struct{}

func (broken) Write([]byte) (int, error) { return 0, errors.New("closed") }

func TestFailedNotice(t *testing.T) {
	if code, outcome := talk(broken{}, `{"context":"hi"}`+"\n"); code != 0 || outcome != "failed" {
		t.Errorf("got code %d, receipt %q", code, outcome)
	}
}

func TestLeavesWithoutReply(t *testing.T) {
	const never = time.Hour
	for name, c := range map[string]struct{ orphaned, closed, want time.Duration }{
		"hold ends":         {never, never, 12 * time.Second},
		"parent is gone":    {6 * time.Second, never, 10 * time.Second},
		"connection closes": {never, 3 * time.Second, 3 * time.Second},
	} {
		synctest.Test(t, func(t *testing.T) {
			ours, theirs := net.Pipe()
			defer ours.Close()
			go io.Copy(io.Discard, theirs)
			defer time.AfterFunc(c.closed, func() { theirs.Close() }).Stop()
			began := time.Now()
			parent := func() int {
				if time.Since(began) >= c.orphaned {
					return 1
				}
				return 100
			}
			var notice strings.Builder
			code := converse(ours, request{HoldMS: 12_000}, &notice, parent)
			if took := time.Since(began); code != 0 || notice.Len() != 0 || took != c.want {
				t.Errorf("%s: got code %d, %q after %v, want %v", name, code, notice.String(), took, c.want)
			}
		})
	}
}

// configured makes a state directory and a config that names it, with a hold of 60 seconds. It does not use t.TempDir,
// because that path can exceed the limit of a socket path.
func configured(t *testing.T) string {
	t.Helper()
	directory, err := os.MkdirTemp("/tmp", "acw-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(directory) })
	path := filepath.Join(directory, "chat.json")
	text := `{"serverOrigin":"https://chat.example","hostToken":"synthetic","python":"/usr/bin/python3","chatEnabled":true,` +
		`"idleWakeHoldSeconds":60,"directory":"` + directory + `"}`
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", path)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "")
	t.Setenv("AGENT_CHAT_CONNECTION_KEY", "")
	return directory
}

// From stdin to the receiver's socket: which payloads wait, and the request that the receiver gets.
func TestHold(t *testing.T) {
	directory := configured(t)
	path, err := local.SocketPath(directory, "m")
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	requests := make(chan string, 1)
	go func() {
		conn, err := listener.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		line, _ := bufio.NewReader(conn).ReadString('\n')
		requests <- line
		_, _ = io.WriteString(conn, `{"context":"hi"}`+"\n")
	}()

	parent := func() int { return 7 }
	var notice strings.Builder
	for _, payload := range []string{
		`{"session_id":"m","agent_id":"a"}`, `{"session_id":"m","agent_id":null}`, `{"session_id":""}`, `{"session_id":5}`,
		`{"Session_id":"m"}`, `{"session_id":"m"`, `{"session_id":"m"} x`, `["m"]`, `null`, ``, `{"session_id":"other"}`,
		`{"session_id":"m"}` + strings.Repeat(" ", 32<<20),
	} {
		if code := hold(strings.NewReader(payload), &notice, parent); code != 0 || notice.Len() != 0 {
			t.Errorf("%.60q: got code %d, %q", payload, code, notice.String())
		}
	}
	if code := hold(strings.NewReader(`{"session_id":"m","prompt":"\ud800"}`), &notice, parent); code != 2 || notice.String() != "hi" {
		t.Errorf("got code %d, %q", code, notice.String())
	}
	var got request
	if err := json.Unmarshal([]byte(<-requests), &got, json.RejectUnknownMembers(true)); err != nil {
		t.Fatal(err)
	}
	now, err := local.SinceMS()
	if age := now - got.StartedAt; err != nil || age < 0 || age > 30_000 {
		t.Errorf("started_at is %v ms old, %v", age, err)
	}
	got.StartedAt = 0
	setup, err := local.Load().SetupHash(directory, "")
	if err != nil {
		t.Fatal(err)
	}
	if want := (request{Op: "wait", HoldMS: 60_000, OwnerPID: 7, SetupHash: setup}); got != want {
		t.Errorf("got %+v, want %+v", got, want)
	}
}

// Claude Code would wake the model with the trace of a crash that ends with code 2.
func TestCrashIsQuiet(t *testing.T) {
	if os.Getenv("AGENT_CHAT_TEST_CRASH") == "1" {
		if _, err := containCrash(); err != nil {
			t.Fatal(err)
		}
		if dumpable, _, errno := syscall.RawSyscall(syscall.SYS_PRCTL, syscall.PR_GET_DUMPABLE, 0, 0); errno != 0 || dumpable != 0 {
			t.Fatal(dumpable, errno)
		}
		go panic("a synthetic crash")
		select {}
	}
	child := exec.Command(os.Args[0], "-test.run=^TestCrashIsQuiet$")
	child.Env = append(os.Environ(), "AGENT_CHAT_TEST_CRASH=1")
	var stderr strings.Builder
	child.Stderr = &stderr
	_ = child.Run()
	status := child.ProcessState.Sys().(syscall.WaitStatus)
	if status.Signal() != syscall.SIGABRT || status.CoreDump() || stderr.Len() != 0 {
		t.Errorf("got %v with %q on stderr", child.ProcessState, stderr.String())
	}
}

type writeDeadlineSpy struct {
	net.Conn
	deadlines int
}

func (c *writeDeadlineSpy) SetWriteDeadline(t time.Time) error {
	c.deadlines++
	return c.Conn.SetWriteDeadline(t)
}

func TestSendSetsWriteDeadline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ours, theirs := net.Pipe()
		defer ours.Close()
		defer theirs.Close()
		spy := &writeDeadlineSpy{Conn: ours}
		start := time.Now()
		err := send(spy, map[string]string{"op": "done", "outcome": "written"})
		if !errors.Is(err, os.ErrDeadlineExceeded) || spy.deadlines != 1 || time.Since(start) != writeTimeout {
			t.Fatalf("got err=%v deadlines=%d elapsed=%v", err, spy.deadlines, time.Since(start))
		}
	})
}

func TestReceiveStopsOnSuspendClock(t *testing.T) {
	ours, theirs := net.Pipe()
	defer ours.Close()
	defer theirs.Close()
	monoEnd := time.Now().UTC().Add(time.Hour)
	for name, tc := range map[string]struct {
		clock func() (float64, error)
		want  error
	}{
		"expired": {func() (float64, error) { return 2000, nil }, os.ErrDeadlineExceeded},
		"error":   {func() (float64, error) { return 0, errors.New("clock down") }, errors.New("clock down")},
	} {
		t.Run(name, func(t *testing.T) {
			_, err := receive(ours, monoEnd, 1000, tc.clock, func() bool { return false })
			if err == nil || err.Error() != tc.want.Error() {
				t.Fatalf("got err=%v, want %v", err, tc.want)
			}
		})
	}
}

func TestHoldRefusesOrphanedParentBeforeDial(t *testing.T) {
	directory := configured(t)
	path, err := local.SocketPath(directory, "m")
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	accepted := make(chan struct{}, 1)
	go func() {
		if conn, err := listener.Accept(); err == nil {
			accepted <- struct{}{}
			conn.Close()
		}
	}()
	calls := 0
	parent := func() int {
		calls++
		if calls == 1 {
			return 100
		}
		return 1
	}
	var notice strings.Builder
	if code := hold(strings.NewReader(`{"session_id":"m"}`), &notice, parent); code != 0 || notice.Len() != 0 {
		t.Fatalf("got code=%d notice=%q", code, notice.String())
	}
	select {
	case <-accepted:
		t.Fatal("orphaned waiter dialed the socket")
	default:
	}
}
