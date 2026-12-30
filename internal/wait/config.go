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
	"fmt"
	"io"
	"maps"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf16"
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
	directory string // as the file spells it
	hold      time.Duration
	data      map[string]any
	rawData   map[string]jsontext.Value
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
	var rawData map[string]jsontext.Value
	if json.Unmarshal(bytes.TrimPrefix(raw, []byte("\ufeff")), &rawData, likeNode) != nil {
		return nil
	}
	data := make(map[string]any, len(rawData))
	for name, token := range rawData {
		if _, known := fields[name]; !known {
			return nil
		}
		var value any
		if json.Unmarshal(token, &value, likeNode) != nil {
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
	hold := defaultHold
	if seconds, ok := data["idleWakeHoldSeconds"].(float64); ok {
		// Clamped as a float: a large count of seconds overflows a Duration.
		hold = time.Duration(min(max(seconds, minHold.Seconds()), maxHold.Seconds())) * time.Second
	}
	return &config{directory: data["directory"].(string), hold: hold, data: data, rawData: rawData}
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

func owned(info os.FileInfo) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && int(stat.Uid) == os.Geteuid()
}

// trimDirSuffix strips trailing "/" and "/." so lstat sees a symlink itself instead of following it.
func trimDirSuffix(dir string) string {
	for len(dir) > 1 {
		var next string
		switch {
		case strings.HasSuffix(dir, "/"):
			next = strings.TrimSuffix(dir, "/")
		case strings.HasSuffix(dir, "/."):
			next = strings.TrimSuffix(dir, "/.")
		default:
			return dir
		}
		if next == "" {
			return "/"
		}
		dir = next
	}
	return dir
}

// stateDirectory resolves the directory, which must not be a symlink itself. Node uses only the resolved path: for the
// socket, for the limit of its length and in the setup hash. The mode is the only access control that the socket has.
func stateDirectory(directory string) (string, error) {
	dir := trimDirSuffix(directory)
	if info, err := os.Lstat(dir); err != nil {
		return "", err
	} else if !info.IsDir() {
		return "", errors.New("not a directory")
	}
	real, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return "", err
	}
	info, err := os.Lstat(real)
	if err != nil {
		return "", err
	}
	if !info.IsDir() || !owned(info) || info.Mode().Perm() != 0o700 {
		return "", errors.New("not a private directory")
	}
	return real, nil
}

// socketPath names the receiver's socket in a resolved state directory.
func socketPath(directory, session string) (string, error) {
	path := filepath.Join(directory, "claude-"+digest([]byte(session))[:16]+".sock")
	if len(path) > maxSocketPath {
		return "", errors.New("the socket path is too long")
	}
	return path, nil
}

var connectionKey = regexp.MustCompile(`^ack_[A-Za-z0-9_-]{43,128}$`)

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

// setupHash must equal setupHash in lib/ipc-core.js: the receiver compares the two. That needs encoding/json/v2
// (which writes numbers as JSON.stringify does), normalizing -0 to 0 and writing lone UTF-16 surrogates directly
// so json.Marshal cannot rewrite them to U+FFFD. The hash covers the resolved directory, not its spelling in the file.
func (c *config) setupHash(directory, key string) (string, error) {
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
	if connectionKey.MatchString(key) {
		out.WriteByte('"')
		out.WriteString(digest([]byte(key)))
		out.WriteByte('"')
	} else {
		out.WriteString("null")
	}
	out.WriteByte(']')
	return digest(out.Bytes()), nil
}

func digest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}
