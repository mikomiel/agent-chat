package worker

import (
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

const boot = "0b9d2c3e-1f4a-4b5c-8d6e-7f8091a2b3c4"

// readSource is a file of the repository.
func readSource(t *testing.T, path ...string) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(append([]string{"..", ".."}, path...)...))
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func readPython(t *testing.T, name string) string {
	t.Helper()
	return readSource(t, "agent_chat", name)
}

func matchOne(t *testing.T, source, pattern string) string {
	t.Helper()
	match := regexp.MustCompile(pattern).FindStringSubmatch(source)
	if len(match) != 2 {
		t.Fatalf("pattern %q not found", pattern)
	}
	return match[1]
}

func quoted(source string) []string {
	var texts []string
	for _, match := range regexp.MustCompile(`"([^"]+)"`).FindAllStringSubmatch(source, -1) {
		texts = append(texts, match[1])
	}
	return texts
}

func TestPythonParity(t *testing.T) {
	contract, client := readPython(t, "contract.py"), readPython(t, "instance_client.py")
	file, protocol := readPython(t, "instance_file.py"), readPython(t, "protocol.py")

	for _, c := range []struct {
		name, source, pattern string
		got                   int
	}{
		{"native ID length", contract, `(?m)^NATIVE_SESSION_ID_LENGTH = (\d+)$`, nativeSessionIDLength},
		{"metadata length", contract, `(?m)^METADATA_LENGTH = (\d+)$`, metadataLength},
		{"claim limit", contract, `(?m)^CLAIM_LIMIT = (\d+)$`, claimLimit},
		{"receipt limit", contract, `(?m)^RECEIPT_FEED_LIMIT = (\d+)$`, receiptFeedLimit},
		{"stale age", file, `(?m)^SWEEP_STALE_SECONDS = (\d+)$`, int(sweepStale / time.Second)},
		{"sweep names", file, `(?m)^SWEEP_NAMES = (\d+)$`, sweepNames},
		{"record size", file, `len\(content\) > (\d+)`, maxRecord},
	} {
		if want := matchOne(t, c.source, c.pattern); strconv.Itoa(c.got) != want {
			t.Errorf("%s: Python has %s, Go has %d", c.name, want, c.got)
		}
	}
	for _, c := range []struct{ name, source, pattern, got string }{
		{"harness", contract, `(?m)^HARNESS_PATTERN = r"\^(.+)\$"$`, harnessPattern.String()},
		{"principal", client, `(?m)^_PRINCIPAL_FIELD = re\.compile\(r"(.+)"\)$`, principalPattern.String()},
		{"token", protocol, `fullmatch\(r"(.+)", token\) is None:\n +raise ChatError\("UNAUTHENTICATED"\)`, hex64Pattern.String()},
		{"cursor", protocol, `fullmatch\(r"(.+)", value\)`, cursorPattern.String()},
		{"sweep cursor", file, `(?m)^_SWEEP_CURSOR = "(.+)"$`, "^" + sweepCursor + "$"},
	} {
		if want := "^" + matchOne(t, c.source, c.pattern) + "$"; c.got != want {
			t.Errorf("%s: Python has %q, Go has %q", c.name, want, c.got)
		}
	}
	if want := quoted(matchOne(t, contract, `NativeState = Literal\[(.+)\]`)); !slices.Equal(nativeStates, want) {
		t.Errorf("native states: Python has %q, Go has %q", want, nativeStates)
	}
	want := map[string][]any{}
	table := matchOne(t, contract, `(?s)\nDELIVERY_REASONS: [^=]+= \{\n(.+?)\n\}`)
	for _, row := range regexp.MustCompile(`"(\w+)": frozenset\(\{(.+)\}\)`).FindAllStringSubmatch(table, -1) {
		if row[2] == "None" {
			want[row[1]] = []any{nil}
		}
		for _, reason := range quoted(row[2]) {
			want[row[1]] = append(want[row[1]], reason)
		}
	}
	if !reflect.DeepEqual(deliveryReasons, want) {
		t.Errorf("delivery reasons: Python has %v, Go has %v", want, deliveryReasons)
	}
	fields := quoted(matchOne(t, file, `set\(data\) != \{(.+)\}`))
	for i, field := range reflect.VisibleFields(reflect.TypeFor[record]()) {
		if i >= len(fields) || field.Tag.Get("json") != fields[i] {
			t.Errorf("record fields: Python has %q, Go has %s", fields, field.Tag)
		}
	}
}

func TestTextRules(t *testing.T) {
	for _, c := range []struct {
		name, text       string
		native, metadata bool
	}{
		{"plain", "session-1", true, true},
		{"not ASCII", "za\u017c\u00f3\u0142\u0107 \U0001f600", true, true},
		{"empty", "", false, false},
		{"128 wide characters", strings.Repeat("\U0001f600", 128), true, true},
		{"129 characters", strings.Repeat("a", 129), true, false},
		{"256 wide characters", strings.Repeat("\U0001f600", 256), true, false},
		{"257 characters", strings.Repeat("a", 257), false, false},
		{"space at the start", " a", true, false},
		{"no-break space at the end", "a\u00a0", true, false},
		{"only a space", " ", true, false},
		{"newline", "a\nb", false, false},
		{"delete", "a\x7fb", false, false},
		{"C1 control", "a\u0085b", true, false},
		{"bidirectional override", "a\u202eb", false, false},
		{"bidirectional isolate", "a\u2069b", false, false},
		{"left-to-right mark", "a\u200eb", true, false},
		{"line separator", "a\u2028b", true, false},
		{"not UTF-8", "a\xffb", false, false},
	} {
		if got := validNativeSessionID(c.text); got != c.native {
			t.Errorf("%s: validNativeSessionID = %t", c.name, got)
		}
		if got := validMetadata(c.text); got != c.metadata {
			t.Errorf("%s: validMetadata = %t", c.name, got)
		}
	}
}

func TestUUID(t *testing.T) {
	digits := strings.ReplaceAll(boot, "-", "")
	for _, c := range []struct {
		name, text string
		ok         bool
	}{
		{"canonical", boot, true},
		{"upper case", strings.ToUpper(boot), true},
		{"no hyphens", digits, true},
		{"upper case, no hyphens", strings.ToUpper(digits), true},
		{"one hyphen missing", strings.Replace(boot, "-", "", 1), false},
		{"hyphen moved", digits[:7] + "-" + boot[7:8] + boot[9:], false},
		{"braces", "{" + boot + "}", false},
		{"URN", "urn:uuid:" + boot, false},
		{"newline", boot + "\n", false},
		{"sign", "+" + digits[1:], false},
		{"underscore", digits[:5] + "_" + digits[6:], false},
		{"other digits", strings.Repeat("\u0660", 32), false},
		{"empty", "", false},
	} {
		got, ok := parseUUID(c.text)
		if ok != c.ok || ok && got != boot {
			t.Errorf("%s: parseUUID = %q, %t", c.name, got, ok)
		}
		if got := canonicalUUID(c.text); got != (c.text == boot) {
			t.Errorf("%s: canonicalUUID = %t", c.name, got)
		}
	}
}

func TestFrameUUID(t *testing.T) {
	digits := strings.ReplaceAll(boot, "-", "")
	for _, c := range []struct {
		name, text string
		ok         bool
	}{
		{"canonical", boot, true},
		{"no hyphens", digits, true},
		{"braces", "{" + strings.ToUpper(boot) + "}", true},
		{"URN", "urn:uuid:" + boot, true},
		{"braces, no hyphens", "{" + digits + "}", false},
		{"URN, no hyphens", "urn:uuid:" + digits, false},
		{"URN in braces", "{urn:uuid:" + boot + "}", false},
		{"one brace", "{" + boot, false},
		{"only a brace", "{", false},
		{"empty braces", "{}", false},
		{"empty", "", false},
	} {
		if got, ok := parseFrameUUID(c.text); ok != c.ok || ok && got != boot {
			t.Errorf("%s: parseFrameUUID = %q, %t", c.name, got, ok)
		}
	}
}

func TestParseIDs(t *testing.T) {
	first := "00000000-0000-4000-8000-000000000001"
	for _, c := range []struct {
		name   string
		values []any
		want   []string
	}{
		{"sorted, each once", []any{strings.ToUpper(boot), first, strings.ReplaceAll(boot, "-", "")}, []string{first, boot}},
		{"none", nil, nil},
		{"too many", []any{first, first, first, first}, nil},
		{"not a UUID", []any{first, "x"}, nil},
		{"not a string", []any{first, 1.0}, nil},
	} {
		if got, ok := parseIDs(c.values, 3); ok != (c.want != nil) || !slices.Equal(got, c.want) {
			t.Errorf("%s: parseIDs = %q, %t", c.name, got, ok)
		}
	}
}

func TestParseCursor(t *testing.T) {
	for text, want := range map[string]string{
		"0": "0", "007": "7", "9223372036854775807": "9223372036854775807",
		"": "", "-1": "", "+1": "", "1_0": "", "9223372036854775808": "", "00000000000000000001": "",
	} {
		if got, ok := parseCursor(text); ok != (want != "") || ok && got != want {
			t.Errorf("parseCursor(%q) = %q, %t", text, got, ok)
		}
	}
}

func TestMoment(t *testing.T) {
	for _, c := range []struct{ text, want, utc string }{
		{"2026-01-02T03:04:05Z", "2026-01-02T03:04:05+00:00", "2026-01-02T03:04:05+00:00"},
		{"2026-01-02T03:04:05.1+02:00", "2026-01-02T03:04:05.100000+02:00", "2026-01-02T01:04:05.100000+00:00"},
		{"2026-01-02T03:04:05.1234569-05:30", "2026-01-02T03:04:05.123456-05:30", "2026-01-02T08:34:05.123456+00:00"},
		{"2026-01-02T03:04:05.0000009Z", "2026-01-02T03:04:05+00:00", "2026-01-02T03:04:05+00:00"},
		{"2026-01-02T03:04:05", "", ""},
		{"2026-02-30T00:00:00Z", "", ""},
		{"0001-01-01T00:00:00+01:00", "", ""},
		{"2026-01-02T03:04:05+24:00", "", ""},
		// datetime.fromisoformat takes the next three. The server sends none of these forms.
		{"2026-01-02 03:04:05Z", "", ""},
		{"2026-01-02T03:04:05,5Z", "", ""},
		{"2026-01-02T3:04:05Z", "", ""},
	} {
		moment, ok := parseMoment(c.text)
		if ok != (c.want != "") {
			t.Errorf("parseMoment(%q) = %t", c.text, ok)
		} else if ok && (formatMoment(moment) != c.want || formatMoment(moment.UTC()) != c.utc) {
			t.Errorf("%q: %q and %q", c.text, formatMoment(moment), formatMoment(moment.UTC()))
		}
	}
}

func TestHeartbeatAndResult(t *testing.T) {
	for _, c := range []struct {
		name   string
		change map[string]any
		remove string
		want   bool
	}{
		{"three fields", nil, "", true},
		{"wake_ready true", map[string]any{"wake_ready": true}, "", true},
		{"wake_ready false", map[string]any{"wake_ready": false}, "", true},
		{"wake_ready null", map[string]any{"wake_ready": nil}, "", true},
		{"wake_ready number", map[string]any{"wake_ready": 1.0}, "", false},
		{"wake_ready string", map[string]any{"wake_ready": "true"}, "", false},
		{"title and model", map[string]any{"title": "t", "model": "m"}, "", true},
		{"null clears", map[string]any{"title": nil, "model": nil}, "", true},
		{"empty title", map[string]any{"title": ""}, "", false},
		{"model of another type", map[string]any{"model": 1.0}, "", false},
		{"unknown state", map[string]any{"native_state": "gone"}, "", false},
		{"number for a boolean", map[string]any{"stopped": 0.0}, "", false},
		{"null for a boolean", map[string]any{"plan_mode": nil}, "", false},
		{"unknown field", map[string]any{"extra": true}, "", false},
		{"missing field", nil, "stopped", false},
		{"title in place of a field", map[string]any{"title": "t"}, "stopped", false},
	} {
		state := map[string]any{"native_state": "idle", "stopped": false, "plan_mode": true}
		maps.Copy(state, c.change)
		delete(state, c.remove)
		if got := validHeartbeat(state); got != c.want {
			t.Errorf("%s: validHeartbeat = %t", c.name, got)
		}
	}
	for _, c := range []struct {
		outcome string
		reason  any
		want    bool
	}{
		{"handed", nil, true}, {"handed", "", false}, {"deferred", "busy", true}, {"deferred", nil, false},
		{"failed", "busy", false}, {"failed", []any{}, false}, {"other", nil, false},
	} {
		if got := validResult(c.outcome, c.reason); got != c.want {
			t.Errorf("validResult(%q, %v) = %t", c.outcome, c.reason, got)
		}
	}
}

func TestValidOrigin(t *testing.T) {
	for origin, want := range map[string]bool{
		"https://chat.test":          true,
		"https://chat.test:8443":     true,
		"https://chat.test:":         true, // Python takes an empty port
		"https://[::1]:8443":         true,
		"http://127.0.0.1:8080":      true,
		"http://[::1]":               true,
		"":                           false,
		"https://":                   false,
		"https://:8443":              false,
		"http://chat.test":           false,
		"http://localhost":           false,
		"http://[0:0:0:0:0:0:0:1]":   false,
		"HTTPS://chat.test":          false,
		"https://Chat.test":          false,
		"https://chat.test/":         false,
		"https://chat.test?":         false,
		"https://chat.test#":         false,
		"https://user@chat.test":     false,
		"https://chat.test:443":      false,
		"https://chat.test:0443":     false,
		"http://127.0.0.1:80":        false,
		"https://chat.test:0":        false,
		"https://chat.test:65536":    false,
		"https://chat.test:+1":       false,
		"https://::1":                false,
		"https://[::1":               false,
		"https://[::1]8443":          false,
		"https://[127.0.0.1]":        false,
		"https://chat\u00e9.test":    false,
		"https://chat.test\n":        false,
		"https://chat.test https://": false,
	} {
		if got := validOrigin(origin); got != want {
			t.Errorf("validOrigin(%q) = %t", origin, got)
		}
	}
}

func TestValidRepositories(t *testing.T) {
	for _, value := range []any{
		map[string]any{"github": []any{"acme/widgets"}},
		map[string]any{"gitlab": []any{"group/sub/service", "group/sub/service"}},
		map[string]any{"forgejo": []any{}, "github": []any{}},
	} {
		if _, ok := validRepositories(value); !ok {
			t.Errorf("refused %v", value)
		}
	}
	bad := []any{
		nil, []any{}, "github",
		map[string]any{"bitbucket": []any{"acme/widgets"}},
		map[string]any{"github": []any{"not-a-repository"}},
		map[string]any{"github": []any{1.0}},
		map[string]any{"github": "acme/widgets"},
		map[string]any{"github": []any{"acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets",
			"acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets",
			"acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets", "acme/widgets",
			"acme/widgets"}},
	}
	for _, value := range bad {
		if _, ok := validRepositories(value); ok {
			t.Errorf("accepted %v", value)
		}
	}
}
