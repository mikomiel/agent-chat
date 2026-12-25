package receiver

import (
	"encoding/json"
	"io"
	"os"
	"os/signal"
	"runtime/debug"
	"syscall"
	"time"
)

const (
	holdMS       = 3_540_000
	minHoldMS    = 10_000
	maxHoldMS    = 8_385_000
	maxStdin     = 32 * 1024 * 1024
	maxOutput    = 10_000
	orphanPollMS = 5_000
)

// RunWait is `hook.js wait`: it holds a connection to the receiver while the session is idle. It returns 2 after it has
// written a notice to stderr, and 0 without output in every other case.
func RunWait(stdin io.Reader, stderr io.Writer) int {
	signal.Ignore(syscall.SIGPIPE) // a closed stderr must be a failed write, not the end of the process
	link, frame, hold := openWait(stdin)
	if link == nil {
		return 0
	}
	defer link.close()
	origin := os.Getppid()
	started := monoMS()
	frame["op"], frame["hold_ms"], frame["started_at"], frame["owner_pid"] = "wait", hold, sinceMS(), origin
	if !link.send(frame) {
		return 0
	}
	debug.FreeOSMemory() // the payload can be large, and this process now sits idle for up to hours
	reply := make(chan object, 1)
	go func() { reply <- link.next(hold - (monoMS() - started)) }()
	orphan := time.NewTicker(millis(orphanPollMS))
	for {
		select {
		case answer := <-reply:
			return writeNotice(answer, link, stderr)
		case <-orphan.C:
			if os.Getppid() != origin {
				return 0
			}
		}
	}
}

// openWait reads the payload and the config and connects. A nil link means: exit 0. The payload is out of scope when it
// returns.
func openWait(stdin io.Reader) (*Link, object, float64) {
	raw, err := io.ReadAll(io.LimitReader(stdin, maxStdin+1))
	var payload map[string]json.RawMessage
	if err != nil || len(raw) > maxStdin || json.Unmarshal(raw, &payload) != nil || payload["agent_id"] != nil {
		return nil, nil, 0
	}
	var session string
	config := loadConfig()
	if json.Unmarshal(payload["session_id"], &session) != nil || session == "" || config == nil {
		return nil, nil, 0
	}
	path, err := socketPath(config.Directory, session)
	if err != nil || !privateDirectory(config.Directory) {
		return nil, nil, 0
	}
	link, err := dial(path, 1500)
	if err != nil {
		return nil, nil, 0
	}
	hold := float64(holdMS)
	if config.IdleWakeHoldSeconds > 0 {
		hold = min(max(config.IdleWakeHoldSeconds*1000, minHoldMS), maxHoldMS)
	}
	return link, object{"setup_hash": setupHash(config, connectionKeyHash())}, hold
}

func writeNotice(answer object, link *Link, stderr io.Writer) int {
	text := str(answer["context"])
	if text == "" {
		return 0
	}
	writeBy, named := answer["write_by"].(float64)
	outcome, code := "refused", 0
	if len(text) <= maxOutput && !(named && sinceMS() >= writeBy) {
		outcome = "failed"
		if _, err := io.WriteString(stderr, text); err == nil {
			outcome, code = "written", 2
		}
	}
	link.send(object{"op": "done", "outcome": outcome})
	return code
}
