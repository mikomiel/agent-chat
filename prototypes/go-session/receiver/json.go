package receiver

import (
	"crypto/rand"
	"fmt"
	"math"
	"strconv"
	"strings"
)

type object = map[string]any

// jsJSON writes a value as JSON.stringify does. encoding/json escapes <, > and & (and U+2028), so its bytes differ, and
// both the setup hash and the notice text depend on the exact bytes. Map keys come out sorted, not in insertion order:
// no caller passes a map whose order counts.
func jsJSON(value any) string {
	switch v := value.(type) {
	case nil:
		return "null"
	case bool:
		return strconv.FormatBool(v)
	case float64:
		return strconv.FormatFloat(v+0, 'f', -1, 64)
	case string:
		return jsString(v)
	case []any:
		parts := make([]string, len(v))
		for i, item := range v {
			parts[i] = jsJSON(item)
		}
		return "[" + strings.Join(parts, ",") + "]"
	case object:
		fields := []field{}
		for _, key := range sortedKeys(v) {
			fields = append(fields, field{key, v[key]})
		}
		return jsObject(fields...)
	}
	return "null"
}

type field struct {
	key   string
	value any
}

func jsObject(fields ...field) string {
	parts := make([]string, len(fields))
	for i, f := range fields {
		parts[i] = jsString(f.key) + ":" + jsJSON(f.value)
	}
	return "{" + strings.Join(parts, ",") + "}"
}

func jsString(text string) string {
	var out strings.Builder
	out.WriteByte('"')
	for _, r := range text {
		switch r {
		case '"':
			out.WriteString(`\"`)
		case '\\':
			out.WriteString(`\\`)
		case '\b':
			out.WriteString(`\b`)
		case '\f':
			out.WriteString(`\f`)
		case '\n':
			out.WriteString(`\n`)
		case '\r':
			out.WriteString(`\r`)
		case '\t':
			out.WriteString(`\t`)
		default:
			if r < 0x20 {
				fmt.Fprintf(&out, `\u%04x`, r)
			} else {
				out.WriteRune(r)
			}
		}
	}
	out.WriteByte('"')
	return out.String()
}

func str(value any) string { text, _ := value.(string); return text }

func isInteger(value any) (float64, bool) {
	n, ok := value.(float64)
	return n, ok && !math.IsInf(n, 0) && n == math.Trunc(n)
}

func uuid4() string {
	var b [16]byte
	rand.Read(b[:])
	b[6], b[8] = b[6]&0x0f|0x40, b[8]&0x3f|0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[:4], b[4:6], b[6:8], b[8:10], b[10:])
}
