package wait

import (
	"bufio"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"io"
	"net"
	"os"
	"runtime/debug"
	"syscall"
	"time"
)

const (
	parentPoll     = 5 * time.Second
	connectTimeout = 1500 * time.Millisecond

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
	Retired any `json:"retired"`
	Context any `json:"context"`
	WriteBy any `json:"write_by"`
}

// Run is the whole hook and returns its exit code: 2 after the full notice was written to stderr, and 0 without any
// output in every other case.
func Run() int {
	stderr, err := containCrash()
	if err != nil {
		return 0
	}
	return hold(os.Stdin, stderr, os.Getppid)
}

// containCrash returns the real stderr and leaves the runtime with /dev/null. A Go program that crashes writes a trace to
// stderr and ends with code 2, which would wake the model with that trace. With `crash` it ends by a signal instead, and
// without a core file, which could hold the host token.
func containCrash() (*os.File, error) {
	debug.SetTraceback("crash")
	if err := syscall.Setrlimit(syscall.RLIMIT_CORE, &syscall.Rlimit{}); err != nil {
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
	conn, first, err := connect(stdin)
	if err != nil {
		return 0
	}
	defer conn.Close()
	debug.FreeOSMemory() // a Stop payload can be megabytes, and the hold can take hours
	return converse(conn, first, notice, parent)
}

var errRefused = errors.New("this hook does not wait")

func connect(stdin io.Reader) (net.Conn, request, error) {
	raw, err := io.ReadAll(io.LimitReader(stdin, maxPayload+1))
	if err != nil || len(raw) > maxPayload {
		return nil, request{}, errRefused
	}
	var payload struct {
		AgentID   jsontext.Value `json:"agent_id"` // of a delegated agent, for any value: null is not absent
		SessionID string         `json:"session_id"`
	}
	if json.Unmarshal(raw, &payload, likeNode) != nil || payload.AgentID != nil || payload.SessionID == "" {
		return nil, request{}, errRefused
	}
	config := loadConfig()
	if config == nil {
		return nil, request{}, errRefused
	}
	path, err := socketPath(config.directory, payload.SessionID)
	if err != nil {
		return nil, request{}, err
	}
	conn, err := net.DialTimeout("unix", path, connectTimeout)
	return conn, request{Op: "wait", HoldMS: config.hold.Milliseconds(), SetupHash: config.setupHash}, err
}

func converse(conn net.Conn, first request, notice io.Writer, parent func() int) int {
	first.OwnerPID = parent()
	// The hold starts before the request, so that the receiver never counts on a waiter that has left.
	end := time.Now().Add(time.Duration(first.HoldMS) * time.Millisecond)
	since, err := sinceMS()
	if err != nil {
		return 0
	}
	first.StartedAt = since
	if send(conn, first) != nil {
		return 0
	}
	answer, err := receive(conn, end, func() bool { return parent() != first.OwnerPID })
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
	_, err = conn.Write(append(raw, '\n'))
	return err
}

// receive reads one line. It fails when the hold ends, the parent process is gone or the connection closes.
func receive(conn net.Conn, end time.Time, orphaned func() bool) (reply, error) {
	var answer reply
	reader := bufio.NewReaderSize(conn, 1024)
	var line []byte
	for {
		next := time.Now().Add(parentPoll)
		if next.After(end) {
			next = end
		}
		if err := conn.SetReadDeadline(next); err != nil {
			return answer, err
		}
		part, err := reader.ReadSlice('\n')
		line = append(line, part...)
		switch {
		case len(line) > maxLine+1: // the limit does not count the newline
			return answer, bufio.ErrTooLong
		case err == nil:
			return answer, json.Unmarshal(line, &answer, likeNode)
		case errors.Is(err, bufio.ErrBufferFull):
		case errors.Is(err, os.ErrDeadlineExceeded) && time.Now().Before(end) && !orphaned():
		default:
			return answer, err
		}
	}
}

// lapsed reports that the receiver has already settled this delivery as uncertain, for example after a suspend.
func lapsed(writeBy any) bool {
	limit, ok := writeBy.(float64)
	if !ok {
		return false
	}
	now, err := sinceMS()
	return err != nil || now >= limit
}
