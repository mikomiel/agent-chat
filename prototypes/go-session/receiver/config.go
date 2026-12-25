package receiver

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"unicode/utf8"
)

const (
	configEnv        = "AGENT_CHAT_CLAUDE_CONFIG"
	keyDigestEnv     = "AGENT_CHAT_CONNECTION_KEY_DIGEST"
	connectionKeyEnv = "AGENT_CHAT_CONNECTION_KEY"
	delegatedEnv     = "AGENT_CHAT_DELEGATED_CHILD"
	maxConfigBytes   = 16 * 1024
	idleRelease      = 43_200
)

// Config is the private JSON record that opts a session in (lib/config-core.js, lib/config.js).
type Config struct {
	Directory, ServerOrigin, HostToken, Python, ToolRoute string
	NoticeBodies                                          bool
	IdleReleaseSeconds, IdleWakeHoldSeconds               float64
	entries                                               object // the record as read, for the setup hash
}

var optionalKeys = map[string]func(any) bool{
	"idleReleaseSeconds":  func(v any) bool { n, ok := isInteger(v); return ok && n >= 0 },
	"idleWakeHoldSeconds": func(v any) bool { n, ok := isInteger(v); return ok && n > 0 },
	"noticeBodies":        isBool,
	"mcpSessionArgument":  isBool,
	"toolRoute":           func(v any) bool { _, ok := routes[str(v)]; return ok },
}

func isBool(v any) bool { _, ok := v.(bool); return ok }

// loadConfig returns nil on every failure, and says nothing: the host token must reach no log line.
func loadConfig() *Config {
	path := os.Getenv(configEnv)
	if os.Getenv(delegatedEnv) == "1" || !filepath.IsAbs(path) {
		return nil
	}
	fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil
	}
	defer syscall.Close(fd)
	var info syscall.Stat_t
	if syscall.Fstat(fd, &info) != nil || info.Mode&syscall.S_IFMT != syscall.S_IFREG ||
		int(info.Uid) != os.Geteuid() || info.Mode&0o077 != 0 || info.Size > maxConfigBytes {
		return nil
	}
	raw := make([]byte, maxConfigBytes)
	n, err := syscall.Read(fd, raw)
	if err != nil || !utf8.Valid(raw[:n]) {
		return nil
	}
	var data object
	if json.Unmarshal(bytes.TrimPrefix(raw[:n], []byte("\ufeff")), &data) != nil || data["chatEnabled"] != true {
		return nil
	}
	required := map[string]bool{"chatEnabled": true, "directory": true, "serverOrigin": true, "hostToken": true, "python": true}
	for key := range required {
		if key != "chatEnabled" && str(data[key]) == "" {
			return nil
		}
	}
	for key, value := range data {
		if valid := optionalKeys[key]; !required[key] && (valid == nil || !valid(value)) {
			return nil
		}
	}
	c := &Config{
		Directory: str(data["directory"]), ServerOrigin: str(data["serverOrigin"]), HostToken: str(data["hostToken"]),
		Python: str(data["python"]), ToolRoute: "cli", IdleReleaseSeconds: idleRelease, entries: data,
	}
	if !filepath.IsAbs(c.Python) || !filepath.IsAbs(c.Directory) {
		return nil
	}
	c.NoticeBodies, _ = data["noticeBodies"].(bool)
	c.IdleWakeHoldSeconds, _ = data["idleWakeHoldSeconds"].(float64)
	if value, ok := data["idleReleaseSeconds"].(float64); ok {
		c.IdleReleaseSeconds = value
	}
	if route := str(data["toolRoute"]); route != "" {
		c.ToolRoute = route
	}
	return c
}

func sortedKeys(m object) []string {
	keys := make([]string, 0, len(m))
	for key := range m {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

// setupHash must equal setupHash in lib/ipc-core.js: hook and receiver compare the two. No config key is a prefix of
// another one, so an order by key is the order JavaScript gives the entries.
func setupHash(c *Config, keyHash any) string {
	entries := []any{}
	for _, key := range sortedKeys(c.entries) {
		entries = append(entries, []any{key, c.entries[key]})
	}
	return digest(jsJSON([]any{entries, keyHash}))
}

func digest(text string) string {
	sum := sha256.Sum256([]byte(text))
	return hex.EncodeToString(sum[:])
}

// connectionKeyHash returns nil when there is no key or it is malformed.
func connectionKeyHash() any {
	key := os.Getenv(connectionKeyEnv)
	body, ok := strings.CutPrefix(key, "ack_")
	if !ok || len(body) < 43 || len(body) > 128 {
		return nil
	}
	for _, c := range []byte(body) {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c == '_' || c == '-') {
			return nil
		}
	}
	return digest(key)
}
