package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
	"uuid"
)

// These tests run the real program against a scripted server, as integrations/claude-code/test/receiver-conformance.test.js
// does for both receivers. Here are the cases of the takeover, which only the native one has.

const (
	native   = "synthetic-session"
	sessions = "00000000-0000-4000-8000-000000000001"
	soon     = 15 * time.Second // for anything that should happen soon
)

type seat struct {
	bootID, hash, id string
	live             bool
}

// chat is the server. As the service does, it refuses a second boot identifier while the first one is live.
type chat struct {
	*httptest.Server

	mu      sync.Mutex
	seats   []*seat
	log     []string      // each registration and end, with the number of its instance or its code
	down    bool          // each request loses its connection
	hold    chan struct{} // holds the next registration before it commits
	changed chan struct{} // closed after each request
}

func startChat(t *testing.T) *chat {
	c := &chat{changed: make(chan struct{})}
	c.Server = httptest.NewServer(http.HandlerFunc(c.answer))
	t.Cleanup(c.Close)
	return c
}

func (c *chat) setDown(down bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.down = down
}

func (c *chat) answer(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	if r.URL.Path == "/v1/sessions" {
		c.mu.Lock()
		hold := c.hold
		c.hold = nil
		if hold != nil {
			c.note("held")
		}
		c.mu.Unlock()
		if hold != nil {
			<-hold
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.down {
		c.note("down " + r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:])
		panic(http.ErrAbortHandler)
	}
	reply, code := c.serve(r, body)
	w.Header().Set("Content-Type", "application/json")
	if code != "" {
		status := map[string]int{"UNAUTHENTICATED": 401, "BINDING_CONFLICT": 409, "STALE_INSTANCE": 409}[code]
		w.WriteHeader(status)
		reply = map[string]any{"error": map[string]string{"code": code}}
	}
	json.MarshalWrite(w, reply)
}

// note wakes until. Call it with the lock.
func (c *chat) note(event string) {
	c.log = append(c.log, event)
	close(c.changed)
	c.changed = make(chan struct{})
}

func (c *chat) serve(r *http.Request, body []byte) (reply map[string]any, code string) {
	operation := r.URL.Path[strings.LastIndex(r.URL.Path, "/")+1:]
	index := -1
	defer func() {
		if operation != "sessions" && operation != "end" {
			return
		}
		if code != "" {
			c.note(operation + " " + code)
		} else {
			c.note(fmt.Sprint(operation, " ", index))
		}
	}()
	if operation == "sessions" {
		var sent struct {
			BootID string `json:"boot_id"`
			Hash   string `json:"instance_token_hash"`
		}
		if json.Unmarshal(body, &sent) != nil {
			return nil, "UNAUTHENTICATED"
		}
		if slices.ContainsFunc(c.seats, func(s *seat) bool { return s.live && s.bootID != sent.BootID }) {
			return nil, "BINDING_CONFLICT"
		}
		index = len(c.seats)
		c.seats = append(c.seats, &seat{sent.BootID, sent.Hash, uuid.NewV4().String(), true})
		return map[string]any{"session_id": sessions, "instance_id": c.seats[index].id, "room_id": sessions, "host": "synthetic", "harness": "claude"}, ""
	}
	hash := sha256.Sum256([]byte(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")))
	index = slices.IndexFunc(c.seats, func(s *seat) bool { return s.hash == hex.EncodeToString(hash[:]) })
	switch {
	case index < 0:
		return nil, "UNAUTHENTICATED"
	case operation == "end":
		c.seats[index].live = false
	case !c.seats[index].live:
		return nil, "STALE_INSTANCE"
	}
	reply = map[string]any{}
	if operation == "heartbeat" {
		if json.Unmarshal(body, &reply) != nil {
			return nil, "UNAUTHENTICATED"
		}
		reply["heartbeat_at"] = "2026-01-01T00:00:00Z"
	}
	reply["session_id"], reply["instance_id"] = sessions, c.seats[index].id
	return reply, ""
}

func (c *chat) events() []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return slices.Clone(c.log)
}

// until waits until the log is this one.
func (c *chat) until(t *testing.T, want ...string) {
	t.Helper()
	limit := time.After(soon)
	for {
		c.mu.Lock()
		log, changed := slices.Clone(c.log), c.changed
		c.mu.Unlock()
		if slices.Equal(log, want) {
			return
		}
		select {
		case <-changed:
		case <-limit:
			t.Fatalf("the server has %q, want %q", log, want)
		}
	}
}

// expire is the end of every lease.
func (c *chat) expire() {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, s := range c.seats {
		s.live = false
	}
}

// home is the private directory and the config of one session.
type home struct {
	t             *testing.T
	state, config string
}

func newHome(t *testing.T, c *chat) home {
	t.Helper()
	root := t.TempDir()
	h := home{t, filepath.Join(root, "s"), filepath.Join(root, "chat.json")}
	config := fmt.Sprintf(`{"chatEnabled":true,"directory":%q,"serverOrigin":%q,"hostToken":%q,"python":"/usr/bin/python3"}`,
		h.state, c.URL, strings.Repeat("a", 64))
	if err := errors.Join(os.Mkdir(h.state, 0o700), os.WriteFile(h.config, []byte(config), 0o600)); err != nil {
		t.Fatal(err)
	}
	return h
}

// start runs a receiver whose owner is this test.
func (h home) start() *exec.Cmd {
	h.t.Helper()
	if runtime.GOOS != "linux" {
		h.t.Skip("the native receiver is for Linux only")
	}
	command, stdout, stderr := program(h.t, nil, "receiver", native, fmt.Sprint(os.Getpid()))
	command.Env = append(command.Env, "AGENT_CHAT_CLAUDE_CONFIG="+h.config)
	if err := command.Start(); err != nil {
		h.t.Fatal(err)
	}
	h.t.Cleanup(func() {
		if command.ProcessState == nil {
			command.Process.Kill()
			command.Wait()
		}
		if stdout.Len()+stderr.Len() > 0 {
			h.t.Errorf("output: %q %q", stdout, stderr)
		}
	})
	return command
}

// kill sends a signal and waits for the exit.
func (h home) kill(command *exec.Cmd, number syscall.Signal) error {
	h.t.Helper()
	if err := command.Process.Signal(number); err != nil {
		h.t.Fatal(err)
	}
	return command.Wait()
}

func (h home) path(suffix string) string {
	h.t.Helper()
	found, err := filepath.Glob(filepath.Join(h.state, "claude-*"+suffix))
	if err != nil || len(found) != 1 {
		h.t.Fatalf("%q, %v", found, err)
	}
	return found[0]
}

func (h home) pointer() string {
	h.t.Helper()
	text, err := os.ReadFile(h.path(".boot"))
	if err != nil {
		h.t.Fatal(err)
	}
	return string(text)
}

// wantBoot checks that the pointer names the process and the instance number n.
func (h home) wantBoot(command *exec.Cmd, c *chat, n int) {
	h.t.Helper()
	c.mu.Lock()
	bootID := c.seats[n].bootID
	c.mu.Unlock()
	fields := strings.Fields(h.pointer())
	if len(fields) != 3 || fields[0] != fmt.Sprint(command.Process.Pid) || fields[2] != bootID {
		h.t.Errorf("the pointer is %q, for process %d and %s", fields, command.Process.Pid, bootID)
	}
}

func (h home) wantNames(want ...string) {
	h.t.Helper()
	entries, err := os.ReadDir(h.state)
	if err != nil {
		h.t.Fatal(err)
	}
	var names []string
	for _, entry := range entries {
		names = append(names, entry.Name())
	}
	if !slices.Equal(names, want) {
		h.t.Errorf("the directory has %q, want %q", names, want)
	}
}

// However the process goes, the next one joins at once.
func TestReceiverAfterDeath(t *testing.T) {
	for number, clean := range map[syscall.Signal]bool{
		syscall.SIGKILL: false, syscall.SIGQUIT: false, // the runtime then ends as in a crash
		syscall.SIGHUP: true,
	} {
		t.Run(number.String(), func(t *testing.T) {
			t.Parallel()
			c := startChat(t)
			h := newHome(t, c)
			began := time.Now()
			first := h.start()
			c.until(t, "sessions 0")
			usual := time.Since(began) // on a busy host this alone can take seconds
			h.wantBoot(first, c, 0)
			err := h.kill(first, number)
			if clean {
				if err != nil {
					t.Error(err)
				}
				c.until(t, "sessions 0", "end 0")
				h.wantNames()
			} else {
				c.until(t, "sessions 0")
			}
			began = time.Now()
			second := h.start()
			c.until(t, "sessions 0", "end 0", "sessions 1")
			if took := time.Since(began); took > usual+2*time.Second {
				t.Errorf("the join took %v, and the first one took %v", took, usual)
			}
			h.wantBoot(second, c, 1)
			if err := h.kill(second, syscall.SIGTERM); err != nil {
				t.Error(err)
			}
			c.until(t, "sessions 0", "end 0", "sessions 1", "end 1")
			h.wantNames()
		})
	}
}

// Two hooks can each start a receiver. The one that does not get the socket reaches no server: its join would end or meet the
// instance of the other one.
func TestReceiverThatLosesTheSocket(t *testing.T) {
	for _, found := range []string{"a live receiver", "a dead socket"} {
		t.Run(found, func(t *testing.T) {
			t.Parallel()
			c := startChat(t)
			h := newHome(t, c)
			first := h.start()
			want := []string{"sessions 0"}
			c.until(t, want...)
			contenders := []*exec.Cmd{first}
			if found == "a dead socket" {
				h.kill(first, syscall.SIGKILL)
				contenders = []*exec.Cmd{h.start()}
				want = append(want, "end 0", "sessions 1")
			}
			contenders = append(contenders, h.start())
			exits := make(chan int, 2) // the index of each contender that has ended
			for n, command := range contenders {
				go func() {
					command.Wait()
					exits <- n
				}()
			}
			left := 2
			t.Cleanup(func() { // before that of start, which must not wait a second time
				for _, command := range contenders {
					command.Process.Kill()
				}
				for ; left > 0; left-- {
					<-exits
				}
			})
			next := func() (n int) {
				t.Helper()
				select {
				case n = <-exits:
					left--
				case <-time.After(soon):
					t.Fatal("no receiver ended")
				}
				return n
			}
			loser := next()
			if code := contenders[loser].ProcessState.ExitCode(); code != 1 {
				t.Errorf("the loser ended with the code %d", code)
			}
			c.until(t, want...)
			winner := contenders[1-loser]
			h.wantBoot(winner, c, len(c.seats)-1)
			if err := winner.Process.Signal(syscall.SIGTERM); err != nil {
				t.Fatal(err)
			}
			if code := contenders[next()].ProcessState.ExitCode(); code != 0 {
				t.Errorf("the winner ended with the code %d", code)
			}
			c.until(t, append(want, fmt.Sprint("end ", len(want)/2))...)
			h.wantNames()
		})
	}
}

func TestReceiverWithoutServer(t *testing.T) {
	t.Parallel()
	c := startChat(t)
	h := newHome(t, c)
	first := h.start()
	c.until(t, "sessions 0")
	h.kill(first, syscall.SIGKILL)
	old := h.pointer()
	c.setDown(true)
	second := h.start()
	c.until(t, "sessions 0", "down end", "down sessions")
	if h.pointer() == old {
		t.Error("the join did not write its pointer")
	}
	c.setDown(false)
	c.until(t, "sessions 0", "down end", "down sessions", "end 0", "sessions 1") // after the normal back-off
	h.wantBoot(second, c, 1)
}

// The path of the socket is no proof that its owner is gone.
func TestReceiverWithoutSocketPath(t *testing.T) {
	t.Parallel()
	c := startChat(t)
	h := newHome(t, c)
	first := h.start()
	c.until(t, "sessions 0")
	if err := os.Remove(h.path(".sock")); err != nil {
		t.Fatal(err)
	}
	second := h.start()
	c.until(t, "sessions 0", "sessions BINDING_CONFLICT")
	pointer := h.pointer()
	if !strings.HasPrefix(pointer, fmt.Sprint(second.Process.Pid, " ")) {
		t.Errorf("the pointer is %q", pointer)
	}
	// The clean end of the first one leaves the pointer and the socket of its successor.
	if err := h.kill(first, syscall.SIGTERM); err != nil {
		t.Error(err)
	}
	if got := h.pointer(); got != pointer {
		t.Errorf("the pointer is now %q", got)
	}
	// The second one read the pointer at its start. Its end comes only when the first process is gone, and changes nothing.
	c.until(t, "sessions 0", "sessions BINDING_CONFLICT", "end 0", "end 0", "sessions 1")
}

// The registration of the killed process commits after its end was refused.
func TestReceiverAfterLateCommit(t *testing.T) {
	t.Parallel()
	c := startChat(t)
	commit, second := make(chan struct{}), make(chan struct{})
	c.hold = commit
	h := newHome(t, c)
	first := h.start()
	c.until(t, "held")
	h.kill(first, syscall.SIGKILL)
	c.mu.Lock()
	c.hold = second
	c.mu.Unlock()
	h.start()
	c.until(t, "held", "end UNAUTHENTICATED", "held")
	close(commit)
	c.until(t, "held", "end UNAUTHENTICATED", "held", "sessions 0")
	close(second)
	c.until(t, "held", "end UNAUTHENTICATED", "held", "sessions 0", "sessions BINDING_CONFLICT", "end 0", "sessions 1")
}

// A receiver that has joined never ends the instance of another process.
func TestReceiverRejoins(t *testing.T) {
	t.Parallel()
	c := startChat(t)
	h := newHome(t, c)
	dead := h.start()
	c.until(t, "sessions 0")
	h.kill(dead, syscall.SIGKILL)
	left := h.pointer()
	record := filepath.Join(h.state, c.seats[0].bootID+".json")
	secret, err := os.ReadFile(record)
	if err != nil {
		t.Fatal(err)
	}
	live := h.start()
	c.until(t, "sessions 0", "end 0", "sessions 1")
	// The state of a killed process, as another receiver could have left it.
	if err := errors.Join(os.WriteFile(h.path(".boot"), []byte(left), 0o600), os.WriteFile(record, secret, 0o600)); err != nil {
		t.Fatal(err)
	}
	c.expire()
	hook, err := net.Dial("unix", h.path(".sock"))
	if err != nil {
		t.Fatal(err)
	}
	defer hook.Close()
	fmt.Fprintln(hook, `{"op":"turn","permission_mode":"default","patience_ms":6000}`) // its heartbeat finds the lease gone
	c.until(t, "sessions 0", "end 0", "sessions 1", "end 1", "sessions 2")
	h.wantBoot(live, c, 2)
}

func TestReceiverRefuses(t *testing.T) {
	command, stdout, stderr := program(t, nil, "receiver", native, "1") // without a config
	if err := command.Run(); exitCode(err) != 1 || stdout.Len()+stderr.Len() != 0 {
		t.Errorf("%v, stdout %q, stderr %q", err, stdout, stderr)
	}
}
