package worker

import (
	"encoding/base64"
	"encoding/hex"
	jsonv1 "encoding/json"
	"maps"
	"reflect"
	"strings"
	"testing"
)

const (
	digits = "0123456789abcdef"
	token  = digits + digits + digits + digits // the form of a real one
	hidden = "synthetic-hidden/secret+tok=1"
	spaced = "synthetic secret value"
)

// The expected texts are the answers of redact_value in agent_chat/client.py.
func TestRedactText(t *testing.T) {
	r := newRedactor(token, hidden, spaced)
	for _, c := range []struct{ name, text, want string }{
		{"literal", "a " + token + " b", "a [REDACTED] b"},
		{"upper case", strings.ToUpper(token), "[REDACTED]"},
		{"two that touch", token + token, "[REDACTED]"},
		{"two apart", token + " " + hidden, "[REDACTED] [REDACTED]"},
		{"one character short", token[1:], token[1:]},
		{"long s, Kelvin sign and dotted i", "\u017fynthet\u0130c-hidden/secret+to\u212a=1", "[REDACTED]"},
		{"dotless i", "synthet\u0131c-h\u0131dden/secret+tok=1", "[REDACTED]"},
		{"escaped slash", "synthetic-hidden\\/secret+tok=1", "[REDACTED]"},
		{"JSON escapes", "x\\u0073\\u0079\\u006e\\u0074\\u0068\\u0065\\u0074\\u0069\\u0063\\u002d\\u0068\\u0069\\u0064\\u0064\\u0065\\u006e\\u002f\\u0073\\u0065\\u0063\\u0072\\u0065\\u0074\\u002b\\u0074\\u006f\\u006b\\u003d\\u0031y", "x[REDACTED]y"},
		{"odd JSON escape before", "\\ud800\\u0073ynthetic-hidden/secret+tok=1", "[REDACTED]"},
		{"percent", "synthetic-hidden%2Fsecret%2Btok%3D1", "[REDACTED]"},
		{"percent, all", "synthetic%2d%68%69%64%64%65%6e%2f%73%65%63%72%65%74%2b%74%6f%6b%3d%31", "[REDACTED]"},
		{"plus for space", "synthetic+secret+value", "[REDACTED]"},
		{"plus kept", "synthetic-hidden%2Fsecret+tok=1", "[REDACTED]"},
		{"decimal entities", "&#115;&#121;&#110;&#116;&#104;&#101;&#116;&#105;&#99;&#45;&#104;&#105;&#100;&#100;&#101;&#110;&#47;&#115;&#101;&#99;&#114;&#101;&#116;&#43;&#116;&#111;&#107;&#61;&#49;", "[REDACTED]"},
		{"hex entities, no semicolon", "synthetic-hidden&#x2Fsecret&#X2b;tok=1", "[REDACTED]"},
		{"named entities", "synthetic-hidden&sol;secret&plus;tok&equals;1", "[REDACTED]"},
		{"dropped control entity", "synth&#1;etic-hidden/secret+tok=1", "[REDACTED]"},
		{"dropped delete entity", "synth&#x7f;etic-hidden/secret+tok=1", "[REDACTED]"},
		{"dropped non-character entity", "synth&#xfdd0;etic-hidden/secret+tok=1", "[REDACTED]"},
		{"kept tab entity", "synth&#9;etic-hidden/secret+tok=1", "synth&#9;etic-hidden/secret+tok=1"},
		{"overflowing entity", "synth&#4294967397;tic-hidden/secret+tok=1", "synth&#4294967397;tic-hidden/secret+tok=1"},
		{"whitespace", "synt heti c-hi dden /sec ret+ tok= 1", "[REDACTED]"},
		{"other whitespace", "synt\u00a0heti\x1cc-hi\u2028\x0bdden/secret+tok=1", "[REDACTED]"},
		{"zero-width space", "synt\u200bhetic-hidden/secret+tok=1", "synt\u200bhetic-hidden/secret+tok=1"},
		{"Base64", "c3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTE=", "[REDACTED]"},
		{"Base64, unpadded", "c3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTE", "[REDACTED]"},
		{"Base64url", "Pz8-c3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTE=", "Pz8-[REDACTED]"},
		{"Base64, offset 1", "eHN5bnRoZXRpYy1oaWRkZW4vc2VjcmV0K3Rvaz0xeQ==", "[REDACTED]eQ=="},
		{"Base64, offset 2", "eHlzeW50aGV0aWMtaGlkZGVuL3NlY3JldCt0b2s9MXl6", "[REDACTED]"},
		{"Base64 after 1 character", "Ac3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTE=", "A[REDACTED]"},
		{"Base64 after 2 characters", "ABc3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTE=", "AB[REDACTED]"},
		{"Base64 after 3 characters", "ABCc3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTE=", "ABC[REDACTED]"},
		{"Base64 with a tail", "c3ludGhldGljLWhpZGRlbi9zZWNyZXQrdG9rPTExyz", "[REDACTED]yz"},
		{"hex", "73796e7468657469632d68696464656e2f7365637265742b746f6b3d31", "[REDACTED]"},
		{"hex, upper case and a tail", "73796E7468657469632D68696464656E2F7365637265742B746F6B3D31f", "[REDACTED]f"},
		{"hex after 1 digit", "f73796e7468657469632d68696464656e2f7365637265742b746f6b3d310", "f[REDACTED]0"},
		{"other text", "https://x.invalid/a%20b?x=1&amp;y=2 a\\nb &lt; deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef", "https://x.invalid/a%20b?x=1&amp;y=2 a\\nb &lt; deadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := r.redact(c.text); got != c.want {
				t.Errorf("redact(%q) = %q, want %q", c.text, got, c.want)
			}
		})
	}
}

// These answers differ from redact_value on purpose. Each one redacts more.
func TestRedactMoreThanPython(t *testing.T) {
	folded := base64.StdEncoding.EncodeToString([]byte("\u017f" + hidden[1:]))
	for _, c := range []struct {
		name  string
		value any
		want  any
		r     *redactor
	}{
		{"a letter that folds to ASCII, in Base64", folded, redacted, newRedactor(hidden)},
		{"any text when a secret is not ASCII", "plain", redacted, newRedactor("s\u00e9cret")},
		{"a value of an unknown type", []string{hidden}, redacted, newRedactor(hidden)},
	} {
		if got := c.r.redact(c.value); got != c.want {
			t.Errorf("%s: redact(%q) = %q, want %q", c.name, c.value, got, c.want)
		}
	}
}

func TestRedactStructure(t *testing.T) {
	r := newRedactor(token, hidden)
	given := map[string]any{
		"list":   []any{map[string]any{"x" + token: "pre " + hidden}, nil, true, 1.5, 7, int64(8), jsonv1.Number("9007199254740993")},
		hidden:   1,
		token:    2,
		redacted: 3,
	}
	before := maps.Clone(given)
	want := map[string]any{
		"list":          []any{map[string]any{"x" + redacted: "pre " + redacted}, nil, true, 1.5, 7, int64(8), jsonv1.Number("9007199254740993")},
		redacted:        3,
		redacted + "#2": 2, // the names get their numbers in sorted order
		redacted + "#3": 1,
	}
	if got := r.redact(given); !reflect.DeepEqual(got, want) {
		t.Errorf("redact = %v, want %v", got, want)
	}
	if !reflect.DeepEqual(given, before) {
		t.Errorf("redact changed its argument: %v", given)
	}
}

func TestRedactSecrets(t *testing.T) {
	const text = "abc abcdef defghi a b c d e f YWJj 616263"
	for _, c := range []struct {
		name    string
		secrets []string
		want    string
	}{
		{"none", nil, text},
		{"empty", []string{""}, text},
		{"too short for the encoded forms", []string{"abc"}, "[REDACTED] [REDACTED]def defghi a b c d e f YWJj 616263"},
		{"the longest first", []string{"abc", "abcdef"}, "[REDACTED] [REDACTED] defghi [REDACTED] YWJj 616263"},
		{"with characters of a pattern", []string{"a.c", "d|e"}, text},
	} {
		if got := newRedactor(c.secrets...).redact(text); got != c.want {
			t.Errorf("%s: %q, want %q", c.name, got, c.want)
		}
	}
}

func FuzzRedact(f *testing.F) {
	f.Add("a", "b", "")
	f.Add("%4", "1&#", "\\u00")
	f.Add("QUJD", "==", "\xff")
	r := newRedactor(token, hidden)
	f.Fuzz(func(t *testing.T, before, after, inner string) {
		plain := inner + hidden + inner
		var percent, entities strings.Builder
		for _, c := range []byte(hidden) {
			percent.WriteString("%" + hex.EncodeToString([]byte{c}))
			entities.WriteString("&#x" + hex.EncodeToString([]byte{c}) + ";")
		}
		for name, form := range map[string]string{
			"literal":  hidden,
			"token":    strings.ToUpper(token),
			"percent":  percent.String(),
			"entities": entities.String(),
			"Base64":   base64.StdEncoding.EncodeToString([]byte(plain)),
			"hex":      hex.EncodeToString([]byte(plain)),
		} {
			got, ok := r.redact(before + form + after).(string)
			if !ok || !strings.Contains(got, redacted) {
				t.Fatalf("%s: %q is not redacted: %q", name, before+form+after, got)
			}
			if r.literal.MatchString(got) || strings.Contains(got, form) {
				t.Fatalf("%s: a secret is still in %q", name, got)
			}
		}
	})
}

// The searches depend on these patterns, so a change of one in Python must come here too.
func TestRedactPatternParity(t *testing.T) {
	source := readPython(t, "client.py")
	for name, pattern := range map[string]string{
		"_JSON_ESC":    jsonEscape.String(),
		"_HTML_ENTITY": htmlEntity.String(),
		"_URL_PCT":     urlPercent.String(),
		"_URL_PLUS":    urlPlus.String(),
		"_BASE64_RUN":  base64Run.String(),
		"_HEX_RUN":     hexRun.String(),
	} {
		if got := matchOne(t, source, `(?m)^`+name+` = re\.compile\(r["'](.+)["']\)$`); got != pattern {
			t.Errorf("%s: Python has %q, Go has %q", name, got, pattern)
		}
	}
	if got := matchOne(t, source, `(?m)^_REDACTED = "(.+)"$`); got != redacted {
		t.Errorf("the mark: Python has %q, Go has %q", got, redacted)
	}
}
