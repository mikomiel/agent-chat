package worker

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf16"
	"unicode/utf8"
)

// MaxFrame is the most bytes of one frame in either direction, with its newline.
const MaxFrame = 128 * 1024

var (
	tokenPattern     = regexp.MustCompile(`^[0-9a-f]{64}$`)
	keyPattern       = regexp.MustCompile(`^ack_[A-Za-z0-9_-]{43,128}$`)
	uuidPattern      = regexp.MustCompile(`^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$`)
	principalPattern = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)
	cursorPattern    = regexp.MustCompile(`^[0-9]{1,19}$`)

	harnesses = []string{"pi", "claude", "codex", "deepseek", "opencode", "antigravity", "vibe"}
	reasons   = map[string][]any{
		"handed":    {nil},
		"failed":    {"native_unavailable"},
		"deferred":  {"busy", "muted", "stopped", "plan", "unknown", "offline", "stale_binding"},
		"uncertain": {"transport_ambiguous"},
	}
)

// Decode reads exactly one JSON object and keeps its numbers as they were written.
func Decode(data []byte) (map[string]any, error) {
	if !utf8.Valid(data) {
		return nil, errors.New("not UTF-8")
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var value map[string]any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	if _, err := decoder.Token(); err != io.EOF || value == nil {
		return nil, errors.New("not one JSON object")
	}
	return value, nil
}

// encodeASCII is json.dumps(ensure_ascii=True).
func encodeASCII(value any) ([]byte, error) {
	var out bytes.Buffer
	encoder := json.NewEncoder(&out)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return nil, err
	}
	text := bytes.TrimSuffix(out.Bytes(), []byte("\n"))
	if !bytes.ContainsFunc(text, func(r rune) bool { return r > 126 }) {
		return text, nil
	}
	escaped := make([]byte, 0, len(text)*2)
	for _, r := range string(text) {
		if r <= 126 {
			escaped = append(escaped, byte(r))
			continue
		}
		for _, unit := range utf16.Encode([]rune{r}) {
			escaped = append(escaped, `\u`...)
			escaped = append(escaped, strconv.FormatUint(0x10000+uint64(unit), 16)[1:]...)
		}
	}
	return escaped, nil
}

// exact: the object has these keys and no other.
func exact(value map[string]any, names ...string) bool {
	return len(value) == len(names) && between(value, names)
}

// between: all of the required keys, and only optional ones beside them.
func between(value map[string]any, required []string, optional ...string) bool {
	for _, name := range required {
		if _, ok := value[name]; !ok {
			return false
		}
	}
	for name := range value {
		if !slices.Contains(required, name) && !slices.Contains(optional, name) {
			return false
		}
	}
	return true
}

// Integer accepts a whole number from a decoded frame or from Go code; 1.0 and true are not integers.
func Integer(value any) (int64, bool) {
	switch number := value.(type) {
	case json.Number:
		result, err := strconv.ParseInt(string(number), 10, 64)
		return result, err == nil
	case int:
		return int64(number), true
	case int64:
		return number, true
	}
	return 0, false
}

func parseUUID(text string) (string, bool) {
	text = strings.ToLower(text)
	if (len(text) != 36 && len(text) != 32) || !uuidPattern.MatchString(text) {
		return "", false
	}
	hex := strings.ReplaceAll(text, "-", "")
	return hex[:8] + "-" + hex[8:12] + "-" + hex[12:16] + "-" + hex[16:20] + "-" + hex[20:], true
}

// canonical: a UUID in its own text form, as every server reply has it.
func canonical(value any) (string, bool) {
	text, _ := value.(string)
	result, ok := parseUUID(text)
	return text, ok && result == text
}

// idList takes 1 to limit UUIDs and returns them sorted, each once.
func idList(value any, limit int) ([]string, bool) {
	var given []any
	switch list := value.(type) {
	case []any:
		given = list
	case []string:
		for _, item := range list {
			given = append(given, item)
		}
	}
	if len(given) < 1 || len(given) > limit {
		return nil, false
	}
	ids := make([]string, 0, len(given))
	for _, item := range given {
		text, _ := item.(string)
		id, ok := parseUUID(text)
		if !ok {
			return nil, false
		}
		ids = append(ids, id)
	}
	slices.Sort(ids)
	return slices.Compact(ids), true
}

func bidi(r rune) bool { return r >= 0x202A && r <= 0x202E || r >= 0x2066 && r <= 0x2069 }

func validNative(value string) bool {
	return value != "" && utf8.ValidString(value) && utf8.RuneCountInString(value) <= 256 &&
		!strings.ContainsFunc(value, func(r rune) bool { return r < 32 || r == 127 || bidi(r) })
}

func validMetadata(value any) bool {
	if value == nil {
		return true
	}
	text, ok := value.(string)
	return ok && text != "" && utf8.RuneCountInString(text) <= 128 && len(text) <= 512 && text == strings.TrimSpace(text) &&
		!strings.ContainsFunc(text, func(r rune) bool {
			return r < 32 || r >= 127 && r < 160 || bidi(r) || strings.ContainsRune("\u061c\u200e\u200f\u2028\u2029", r)
		})
}

func validHeartbeat(value any) (map[string]any, bool) {
	state, ok := value.(map[string]any)
	if !ok || !between(state, []string{"native_state", "stopped", "plan_mode"}, "title", "model") {
		return nil, false
	}
	native, _ := state["native_state"].(string)
	_, stopped := state["stopped"].(bool)
	_, plan := state["plan_mode"].(bool)
	return state, slices.Contains([]string{"idle", "busy", "unknown"}, native) && stopped && plan &&
		validMetadata(state["title"]) && validMetadata(state["model"])
}

// moment reads a server time; one without an offset is refused, as in the Python client.
func moment(value any) (time.Time, bool) {
	text, _ := value.(string)
	result, err := time.Parse(time.RFC3339Nano, text)
	return result, err == nil
}

func isoformat(at time.Time) string {
	if at.Nanosecond()/1000 == 0 {
		return at.Format("2006-01-02T15:04:05-07:00")
	}
	return at.Format("2006-01-02T15:04:05.000000-07:00")
}

const (
	noticeBodyBytes  = 4096      // of one body, in UTF-8
	ipcBodyWireBytes = 96 * 1024 // of a whole batch, as escaped JSON
)

// boundedBody cuts at a code point so that the body fits both bounds.
func boundedBody(body string, wire int) (string, bool) {
	used, escaped := 0, 0
	for index, r := range body {
		used += utf8.RuneLen(r)
		switch {
		case r == '"' || r == '\\' || r >= 8 && r <= 13 && r != 11:
			escaped += 2
		case r >= 32 && r < 127:
			escaped++
		case r > 0xFFFF:
			escaped += 12
		default:
			escaped += 6
		}
		if used > noticeBodyBytes || escaped > wire {
			return body[:index], true
		}
	}
	return body, false
}

// decimal normalises a cursor from 0 to the largest signed 64-bit number.
func decimal(text string) (string, bool) {
	value, err := strconv.ParseInt(text, 10, 64)
	return strconv.FormatInt(value, 10), err == nil && cursorPattern.MatchString(text)
}
