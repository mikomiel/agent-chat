// Package local owns what the native programs of the packages share on one host: the private config file, the
// setup hash, the trusted state directory, the clock of the host and the protection against a core dump. Each must give the
// same answer as its counterpart in integrations/claude-code/lib, and in integrations/antigravity/lib for that package.
package local

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"syscall"
	"time"
	"unicode/utf16"
	"unicode/utf8"
)

const (
	defaultHold = 3540 * time.Second
	minHold     = 10 * time.Second
	maxHold     = 8385 * time.Second

	defaultIdleRelease = 12 * time.Hour

	maxConfig = 16 << 10

	// MaxSocketPath is the most bytes of a socket path: sun_path holds 104 on macOS and 108 on Linux, with the terminator.
	MaxSocketPath = 100
)

// LikeNode decodes as JSON.parse does: it keeps the last of two equal names and accepts a lone surrogate.
var LikeNode = json.JoinOptions(jsontext.AllowDuplicateNames(true), jsontext.AllowInvalidUTF8(true))

// Config is one accepted config file, with the defaults filled in. It holds the host token: never print it.
type Config struct {
	Directory    string // as the file spells it; StateDirectory resolves it
	ServerOrigin string
	HostToken    string
	NoticeBodies bool
	ToolRoute    string
	Hold         time.Duration // of the idle-wake waiter
	IdleWake     bool          // of the Antigravity package: it can ask for an idle waiter
	IdleRelease  time.Duration // 0 is never

	data    map[string]any
	rawData map[string]jsontext.Value
}

type field struct {
	required bool
	valid    func(any) bool
}

// fields are the keys of a Claude Code config. Another package derives its own.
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

// Load reads the config of the Claude Code package.
func Load() *Config { return ClaudeCode.Load() }

// Load reads the file that the variable of the package names. It returns nil for every refusal and gives no
// reason: the file holds the host token, which must reach no message.
func (p Package) Load() *Config {
	fields := packages[p].fields
	path := os.Getenv(packages[p].variable)
	if os.Getenv("AGENT_CHAT_DELEGATED_CHILD") == "1" || !filepath.IsAbs(path) {
		return nil
	}
	raw, err := readPrivate(path)
	if err != nil || !utf8.Valid(raw) {
		return nil
	}
	var rawData map[string]jsontext.Value
	if json.Unmarshal(bytes.TrimPrefix(raw, []byte("\ufeff")), &rawData, LikeNode) != nil {
		return nil
	}
	data := make(map[string]any, len(rawData))
	for name, token := range rawData {
		if _, known := fields[name]; !known {
			return nil
		}
		var value any
		if json.Unmarshal(token, &value, LikeNode) != nil {
			return nil
		}
		data[name] = value
	}
	for name, field := range fields {
		value, present := data[name]
		if (present || field.required) && !field.valid(value) {
			return nil
		}
	}
	config := &Config{ToolRoute: "cli", Hold: defaultHold, IdleWake: true, IdleRelease: defaultIdleRelease, data: data, rawData: rawData}
	config.Directory, _ = data["directory"].(string)
	config.ServerOrigin, _ = data["serverOrigin"].(string)
	config.HostToken, _ = data["hostToken"].(string)
	config.NoticeBodies, _ = data["noticeBodies"].(bool)
	if route, ok := data["toolRoute"].(string); ok {
		config.ToolRoute = route
	}
	if wake, ok := data["idleWake"].(bool); ok {
		config.IdleWake = wake
	}
	if n, ok := data["idleWakeHoldSeconds"].(float64); ok {
		config.Hold = seconds(n, minHold, maxHold)
	}
	if n, ok := data["idleReleaseSeconds"].(float64); ok {
		config.IdleRelease = seconds(n, 0, math.MaxInt64)
	}
	return config
}

// seconds clamps as a float, because a large count of seconds overflows a Duration.
func seconds(n float64, least, most time.Duration) time.Duration {
	return time.Duration(min(max(n, least.Seconds()), math.Floor(most.Seconds()))) * time.Second
}

// Python is the interpreter that runs the worker. Go decodes an unpaired surrogate as U+FFFD, which can be the name of
// another file, so such a path is refused here. The waiter runs no interpreter, and it accepts the file as Node does.
func (c *Config) Python() (string, error) {
	var path string
	if json.Unmarshal(c.rawData["python"], &path) != nil {
		return "", errors.New("the interpreter path is not valid Unicode")
	}
	return path, nil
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
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !info.Mode().IsRegular() || !ok || int(stat.Uid) != os.Geteuid() || stat.Nlink != 1 || info.Mode().Perm()&0o077 != 0 || info.Size() > maxConfig {
		return nil, errors.New("not a small private file")
	}
	raw, err := io.ReadAll(io.LimitReader(file, maxConfig+1))
	if err != nil || len(raw) > maxConfig {
		return nil, errors.New("not a small private file")
	}
	return raw, nil
}

// SocketPath names the socket of a Claude Code session.
func SocketPath(directory, session string) (string, error) {
	return ClaudeCode.SocketPath(directory, session)
}

// SocketPath names the receiver's socket in a resolved state directory.
func (p Package) SocketPath(directory, session string) (string, error) {
	path := filepath.Join(directory, packages[p].prefix+digest([]byte(session))[:16]+".sock")
	if len(path) > MaxSocketPath {
		return "", errors.New("the socket path is too long")
	}
	return path, nil
}

var connectionKey = regexp.MustCompile(`^ack_[A-Za-z0-9_-]{43,128}$`)

// KeyDigest is the digest of a connection key, or "" for a value that is not one.
func KeyDigest(key string) string {
	if !connectionKey.MatchString(key) {
		return ""
	}
	return digest([]byte(key))
}

// marshalJSString renders a raw JSON string token identically to JSON.stringify, preserving lone UTF-16 surrogates
// as lowercase \uxxxx escapes instead of replacing them with U+FFFD.
func marshalJSString(raw jsontext.Value) ([]byte, error) {
	if len(raw) < 2 || raw[0] != '"' || raw[len(raw)-1] != '"' {
		return nil, errors.New("not a JSON string token")
	}
	inner := raw[1 : len(raw)-1]
	simple := map[byte]uint16{'"': '"', '\\': '\\', '/': '/', 'b': '\b', 'f': '\f', 'n': '\n', 'r': '\r', 't': '\t'}
	units := make([]uint16, 0, len(inner))
	for i := 0; i < len(inner); {
		if inner[i] == '\\' {
			if i+1 >= len(inner) {
				return nil, errors.New("truncated string escape")
			}
			if ch, ok := simple[inner[i+1]]; ok {
				units = append(units, ch)
				i += 2
			} else if inner[i+1] == 'u' && i+6 <= len(inner) {
				u, err := strconv.ParseUint(string(inner[i+2:i+6]), 16, 16)
				if err != nil {
					return nil, err
				}
				units = append(units, uint16(u))
				i += 6
			} else {
				return nil, errors.New("invalid string escape")
			}
			continue
		}
		r, size := utf8.DecodeRune(inner[i:])
		units = utf16.AppendRune(units, r)
		i += size
	}
	escaped := map[uint16]string{'"': `\"`, '\\': `\\`, '\b': `\b`, '\f': `\f`, '\n': `\n`, '\r': `\r`, '\t': `\t`}
	var out bytes.Buffer
	out.Grow(len(raw))
	out.WriteByte('"')
	for i := 0; i < len(units); i++ {
		u := units[i]
		switch {
		case escaped[u] != "":
			out.WriteString(escaped[u])
		case u < 0x20:
			fmt.Fprintf(&out, `\u%04x`, u)
		case u >= 0xD800 && u <= 0xDBFF && i+1 < len(units) && units[i+1] >= 0xDC00 && units[i+1] <= 0xDFFF:
			out.WriteRune(utf16.DecodeRune(rune(u), rune(units[i+1])))
			i++
		case u >= 0xD800 && u <= 0xDFFF:
			fmt.Fprintf(&out, `\u%04x`, u)
		default:
			out.WriteRune(rune(u))
		}
	}
	out.WriteByte('"')
	return out.Bytes(), nil
}

// SetupHash must equal setupHash in lib/ipc-core.js: the receiver compares the two. That needs encoding/json/v2
// (which writes numbers as JSON.stringify does), normalizing -0 to 0 and writing lone UTF-16 surrogates directly
// so json.Marshal cannot rewrite them to U+FFFD. The hash covers the resolved directory, not its spelling in the file.
// keyDigest is the digest of the connection key, or "" without one: the receiver gets the digest and never the key.
func (c *Config) SetupHash(directory, keyDigest string) (string, error) {
	var out bytes.Buffer
	out.WriteString("[[")
	for i, name := range slices.Sorted(maps.Keys(c.data)) {
		if i > 0 {
			out.WriteByte(',')
		}
		keyJSON, err := json.Marshal(name)
		if err != nil {
			return "", err
		}
		var valJSON []byte
		if name == "directory" {
			valJSON, err = json.Marshal(directory)
		} else if n, ok := c.data[name].(float64); ok && n == 0 {
			valJSON = []byte("0")
		} else if token := c.rawData[name]; len(token) > 0 && token[0] == '"' && bytes.Contains(token, []byte(`\u`)) {
			valJSON, err = marshalJSString(token)
		} else {
			valJSON, err = json.Marshal(c.data[name])
		}
		if err != nil {
			return "", err
		}
		out.WriteByte('[')
		out.Write(keyJSON)
		out.WriteByte(',')
		out.Write(valJSON)
		out.WriteByte(']')
	}
	out.WriteString("],")
	keyJSON := []byte("null")
	if keyDigest != "" {
		var err error
		if keyJSON, err = json.Marshal(keyDigest); err != nil {
			return "", err
		}
	}
	out.Write(keyJSON)
	out.WriteByte(']')
	return digest(out.Bytes()), nil
}

func digest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}
