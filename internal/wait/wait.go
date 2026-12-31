//go:build linux

// Package wait is the idle-wake hook of the Claude Code package: it holds a connection to the session's receiver while
// the session is idle, and wakes the model with the notice that the receiver sends. It must behave like the `wait` command
// in integrations/claude-code/lib/hook.js.
package wait

import (
	"bufio"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"io"
	"math"
	"net"
	"os"
	"runtime/debug"
	"syscall"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

const (
	parentPoll     = 5 * time.Second
	connectTimeout = 1500 * time.Millisecond
	writeTimeout   = 250 * time.Millisecond

	maxPayload = 32 << 20
	maxLine    = 64 << 10
	maxNotice  = 10_000
)

// Claude Code reads exit code 2 of this hook as "wake the model with the text on stderr".
const wake = 2

type request struct {
	Op        string  `json:"op"`
	HoldMS    int64   `json:"hold_ms"`
	StartedAt float64 `json:"started_at"`
	OwnerPID  int     `json:"owner_pid"`
	SetupHash string  `json:"setup_hash"`
}

type reply struct {
	Retired any            `json:"retired"`
	Context any            `json:"context"`
	WriteBy jsontext.Value `json:"write_by"`
}

// Run is the whole hook and returns its exit code: 2 after the full notice was written to stderr, and 0 without any
// output in every other case.
func Run() int {
	owner := os.Getppid()
	stderr, err := containCrash()
	if err != nil {
		return 0
	}
	return holdWithOwner(os.Stdin, stderr, owner, os.Getppid)
}

// containCrash returns the real stderr and leaves the runtime with /dev/null. A Go program that crashes writes a trace to
// stderr and ends with code 2, which would wake the model with that trace. With `crash` it ends by a signal instead, and
// without a core file, which could hold the host token.
func containCrash() (*os.File, error) {
	debug.SetTraceback("crash")
	if err := local.ForbidDump(); err != nil {
		return nil, err
	}
	null, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		return nil, err
	}
	defer null.Close()
	stderr, err := syscall.Dup(2)
	if err != nil {
		return nil, err
	}
	if err := syscall.Dup3(int(null.Fd()), 2, 0); err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(stderr), "stderr"), nil
}

func hold(stdin io.Reader, notice io.Writer, parent func() int) int {
	return holdWithOwner(stdin, notice, parent(), parent)
}

func holdWithOwner(stdin io.Reader, notice io.Writer, owner int, parent func() int) int {
	conn, first, err := connect(stdin, owner, parent)
	if err != nil {
		return 0
	}
	defer conn.Close()
	debug.FreeOSMemory() // a Stop payload can be megabytes, and the hold can take hours
	return converse(conn, first, notice, parent)
}

var errRefused = errors.New("this hook does not wait")

func connect(stdin io.Reader, owner int, parent func() int) (net.Conn, request, error) {
	raw, err := io.ReadAll(io.LimitReader(stdin, maxPayload+1))
	if err != nil || len(raw) > maxPayload {
		return nil, request{}, errRefused
	}
	var payload struct {
		AgentID   jsontext.Value `json:"agent_id"` // of a delegated agent, for any value: null is not absent
		SessionID string         `json:"session_id"`
	}
	if json.Unmarshal(raw, &payload, local.LikeNode) != nil || payload.AgentID != nil || payload.SessionID == "" {
		return nil, request{}, errRefused
	}
	config := local.Load()
	if config == nil {
		return nil, request{}, errRefused
	}
	directory, err := local.StateDirectory(config.Directory)
	if err != nil {
		return nil, request{}, err
	}
	path, err := local.SocketPath(directory, payload.SessionID)
	if err != nil {
		return nil, request{}, err
	}
	setup, err := config.SetupHash(directory, local.KeyDigest(os.Getenv("AGENT_CHAT_CONNECTION_KEY")))
	if err != nil {
		return nil, request{}, err
	}
	if parent() != owner {
		return nil, request{}, errRefused
	}
	if path, err = local.TrustedSocket(path); err != nil {
		return nil, request{}, err
	}
	conn, err := net.DialTimeout("unix", path, connectTimeout)
	return conn, request{Op: "wait", HoldMS: config.Hold.Milliseconds(), OwnerPID: owner, SetupHash: setup}, err
}

func converse(conn net.Conn, first request, notice io.Writer, parent func() int) int {
	if first.OwnerPID == 0 {
		first.OwnerPID = parent()
	}
	// The hold starts before the request, so that the receiver never counts on a waiter that has left.
	monoEnd := time.Now().UTC().Add(time.Duration(first.HoldMS) * time.Millisecond)
	since, err := local.SinceMS()
	if err != nil {
		return 0
	}
	first.StartedAt = since
	if send(conn, first) != nil {
		return 0
	}
	holdEnd := since + float64(first.HoldMS)
	answer, err := receive(conn, monoEnd, holdEnd, local.SinceMS, func() bool { return parent() != first.OwnerPID })
	if err != nil {
		return 0
	}
	context, _ := answer.Context.(string)
	if context == "" || answer.Retired == true {
		return 0
	}
	outcome, code := "refused", 0
	if len(context) <= maxNotice && !lapsed(answer.WriteBy) {
		outcome = "failed"
		if _, err := io.WriteString(notice, context); err == nil {
			outcome, code = "written", wake
		}
	}
	// The receiver settles a delivery without a receipt as uncertain, so a lost one changes nothing here.
	_ = send(conn, map[string]string{"op": "done", "outcome": outcome})
	return code
}

func send(conn net.Conn, value any) error {
	raw, err := json.Marshal(value)
	if err != nil {
		return err
	}
	if err := conn.SetWriteDeadline(time.Now().UTC().Add(writeTimeout)); err != nil {
		return err
	}
	_, err = conn.Write(append(raw, '\n'))
	return err
}

func remainingHold(monoEnd time.Time, holdEnd float64, clock func() (float64, error)) (time.Duration, error) {
	nowSince, err := clock()
	if err != nil {
		return 0, err
	}
	remSince := holdEnd - nowSince
	if math.IsNaN(remSince) || math.IsInf(remSince, 0) || remSince <= 0 {
		return 0, os.ErrDeadlineExceeded
	}
	remSinceNS := remSince * float64(time.Millisecond)
	remMono := time.Until(monoEnd)
	if remMono <= 0 {
		return 0, os.ErrDeadlineExceeded
	}
	if remSinceNS < float64(remMono) {
		return time.Duration(remSinceNS), nil
	}
	return remMono, nil
}

// receive reads one line. It fails when the hold ends (on either the monotonic clock or the suspend-aware clock), the
// parent process is gone, the clock cannot be read or the connection closes.
func receive(conn net.Conn, monoEnd time.Time, holdEnd float64, clock func() (float64, error), orphaned func() bool) (reply, error) {
	var answer reply
	reader := bufio.NewReaderSize(conn, 1024)
	var line []byte
	for {
		wait, err := remainingHold(monoEnd, holdEnd, clock)
		if err != nil {
			return answer, err
		}
		if wait > parentPoll {
			wait = parentPoll
		}
		if err := conn.SetReadDeadline(time.Now().UTC().Add(wait)); err != nil {
			return answer, err
		}
		part, err := reader.ReadSlice('\n')
		line = append(line, part...)
		switch {
		case len(line) > maxLine+1: // the limit does not count the newline
			return answer, bufio.ErrTooLong
		case err == nil:
			return answer, json.Unmarshal(line, &answer, local.LikeNode)
		case errors.Is(err, bufio.ErrBufferFull):
		case errors.Is(err, os.ErrDeadlineExceeded) && !orphaned():
		default:
			return answer, err
		}
	}
}

// lapsed reports that the receiver has already settled this delivery as uncertain, for example after a suspend.
// A present value that is not a finite number fails closed.
func lapsed(writeBy jsontext.Value) bool {
	if len(writeBy) == 0 {
		return false
	}
	var limit float64
	if json.Unmarshal(writeBy, &limit) != nil || math.IsNaN(limit) || math.IsInf(limit, 0) {
		return true
	}
	now, err := local.SinceMS()
	return err != nil || !(now < limit)
}
