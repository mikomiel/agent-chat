// Package wait is the idle-wake hook of the Claude Code package: it holds a connection to the session's receiver while
// the session is idle, and wakes the model with the notice that the receiver sends. It must behave like the `wait` command
// in integrations/claude-code/lib/hook.js.
package wait

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"maps"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"syscall"
	"time"
	"unicode/utf8"
)

const (
	defaultHold = 3540 * time.Second
	minHold     = 10 * time.Second
	maxHold     = 8385 * time.Second

	maxConfig     = 16 << 10
	maxSocketPath = 100
)

// JSON.parse keeps the last of two equal names and accepts a lone surrogate.
var likeNode = json.JoinOptions(jsontext.AllowDuplicateNames(true), jsontext.AllowInvalidUTF8(true))

type config struct {
	directory string
	hold      time.Duration
	setupHash string
}

type field struct {
	required bool
	valid    func(any) bool
}

var fields = map[string]field{
	"chatEnabled":  {true, func(v any) bool { return v == true }},
	"directory":    {true, absolute},
	"serverOrigin": {true, filled},
	"hostToken":    {true, filled},
	"python":       {true, absolute},

	"idleReleaseSeconds":  {false, integerFrom(0)},
	"idleWakeHoldSeconds": {false, integerFrom(1)},
	"noticeBodies":        {false, boolean},
	"mcpSessionArgument":  {false, boolean},
	"toolRoute":           {false, func(v any) bool { return v == "cli" || v == "mcp" || v == "mcp-with-cli-fallback" }},
}

func boolean(v any) bool {
	_, ok := v.(bool)
	return ok
}

func filled(v any) bool {
	s, ok := v.(string)
	return ok && s != ""
}

func absolute(v any) bool {
	s, ok := v.(string)
	return ok && filepath.IsAbs(s)
}

func integerFrom(least float64) func(any) bool {
	return func(v any) bool {
		n, ok := v.(float64)
		return ok && n >= least && n == math.Trunc(n)
	}
}

// loadConfig returns nil for every refusal and gives no reason: the file holds the host token, which must reach no message.
func loadConfig() *config {
	path := os.Getenv("AGENT_CHAT_CLAUDE_CONFIG")
	if os.Getenv("AGENT_CHAT_DELEGATED_CHILD") == "1" || !filepath.IsAbs(path) {
		return nil
	}
	raw, err := readPrivate(path)
	if err != nil || !utf8.Valid(raw) {
		return nil
	}
	var data map[string]any
	if json.Unmarshal(bytes.TrimPrefix(raw, []byte("\ufeff")), &data, likeNode) != nil {
		return nil
	}
	for name := range data {
		if _, known := fields[name]; !known {
			return nil
		}
	}
	for name, field := range fields {
		value, present := data[name]
		if (present || field.required) && !field.valid(value) {
			return nil
		}
	}
	hash, err := setupHash(data, os.Getenv("AGENT_CHAT_CONNECTION_KEY"))
	if err != nil {
		return nil
	}
	hold := defaultHold
	if seconds, ok := data["idleWakeHoldSeconds"].(float64); ok {
		// Clamped as a float: a large count of seconds overflows a Duration.
		hold = time.Duration(min(max(seconds, minHold.Seconds()), maxHold.Seconds())) * time.Second
	}
	return &config{directory: data["directory"].(string), hold: hold, setupHash: hash}
}

func readPrivate(path string) ([]byte, error) {
	// O_NONBLOCK keeps a FIFO from blocking the open before the check for a regular file.
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || !owned(info) || info.Mode().Perm()&0o077 != 0 || info.Size() > maxConfig {
		return nil, errors.New("not a small private file")
	}
	raw := make([]byte, maxConfig)
	n, err := file.Read(raw)
	return raw[:n], err
}

func owned(info os.FileInfo) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && int(stat.Uid) == os.Geteuid()
}

// socketPath names the receiver's socket. The mode of its directory is the only access control that the socket has.
func socketPath(directory, session string) (string, error) {
	path := filepath.Join(directory, "claude-"+digest([]byte(session))[:16]+".sock")
	if len(path) > maxSocketPath {
		return "", errors.New("the socket path is too long")
	}
	info, err := os.Lstat(directory)
	if err != nil {
		return "", err
	}
	if !info.IsDir() || !owned(info) || info.Mode().Perm() != 0o700 {
		return "", errors.New("not a private directory")
	}
	return path, nil
}

var connectionKey = regexp.MustCompile(`^ack_[A-Za-z0-9_-]{43,128}$`)

// setupHash must equal setupHash in lib/ipc-core.js: the receiver compares the two. That needs encoding/json/v2, which
// writes strings and numbers as JSON.stringify does; encoding/json does not.
func setupHash(data map[string]any, key string) (string, error) {
	entries := [][2]any{}
	for _, name := range slices.Sorted(maps.Keys(data)) {
		entries = append(entries, [2]any{name, data[name]})
	}
	var keyHash any
	if connectionKey.MatchString(key) {
		keyHash = digest([]byte(key))
	}
	raw, err := json.Marshal([]any{entries, keyHash})
	return digest(raw), err
}

func digest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}
