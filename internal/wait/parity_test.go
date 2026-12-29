package wait

import (
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
)

func readJS(t *testing.T, name string) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "integrations", "claude-code", "lib", name))
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func matchOne(t *testing.T, src, pattern string) []string {
	t.Helper()
	m := regexp.MustCompile(pattern).FindStringSubmatch(src)
	if len(m) < 2 {
		t.Fatalf("pattern %q not found", pattern)
	}
	return m
}

func mustInt(t *testing.T, src, pattern string) int64 {
	t.Helper()
	n, err := strconv.ParseInt(strings.ReplaceAll(matchOne(t, src, pattern)[1], "_", ""), 10, 64)
	if err != nil {
		t.Fatalf("parse %q: %v", pattern, err)
	}
	return n
}

func quoted(src string) []string {
	matches := regexp.MustCompile(`"([^"]+)"`).FindAllStringSubmatch(src, -1)
	out := make([]string, len(matches))
	for i, m := range matches {
		out[i] = m[1]
	}
	return out
}

func TestConfigAndConstantParity(t *testing.T) {
	hookJS, configJS, configCoreJS := readJS(t, "hook.js"), readJS(t, "config.js"), readJS(t, "config-core.js")
	ipcJS, ipcCoreJS, channelJS, noticeJS := readJS(t, "ipc.js"), readJS(t, "ipc-core.js"), readJS(t, "channel.js"), readJS(t, "notice.js")

	jsKeys := map[string]bool{}
	for _, k := range quoted(matchOne(t, configCoreJS, `const REQUIRED = \[([^\]]+)\]`)[1]) {
		jsKeys[k] = true
	}
	reader := matchOne(t, configJS, `readerFor\(\[([^\]]+)\],\s*\{([^}]+)\}\)`)
	for _, k := range quoted(reader[1]) {
		jsKeys[k] = false
	}
	for _, m := range regexp.MustCompile(`(?m)^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:`).FindAllStringSubmatch(reader[2], -1) {
		jsKeys[m[1]] = false
	}
	goKeys := make(map[string]bool, len(fields))
	for k, f := range fields {
		goKeys[k] = f.required
	}
	if !maps.Equal(goKeys, jsKeys) {
		t.Fatalf("config keys mismatch: go=%v js=%v", goKeys, jsKeys)
	}

	jsRoutes := quoted(matchOne(t, noticeJS, `export const TOOL_ROUTES = \[([^\]]+)\]`)[1])
	configGo, err := os.ReadFile("config.go")
	if err != nil {
		t.Fatal(err)
	}
	goRoutes := quoted(regexp.MustCompile(`"toolRoute":[^\n]+`).FindString(string(configGo)))
	if len(goRoutes) < 2 {
		t.Fatalf("toolRoute values not found in config.go")
	}
	goRoutes = goRoutes[1:]
	slices.Sort(jsRoutes)
	slices.Sort(goRoutes)
	if !slices.Equal(goRoutes, jsRoutes) {
		t.Errorf("toolRoute mismatch: go=%v js=%v", goRoutes, jsRoutes)
	}

	for _, c := range []struct {
		name     string
		goV, jsV int64
	}{
		{"defaultHold", defaultHold.Milliseconds(), mustInt(t, hookJS, `export const HOLD_MS = ([0-9_]+)`)},
		{"minHold", minHold.Milliseconds(), mustInt(t, hookJS, `export const MIN_HOLD_MS = ([0-9_]+)`)},
		{"maxHold", maxHold.Milliseconds(), mustInt(t, hookJS, `export const MAX_HOLD_MS = ([0-9_]+)`)},
		{"parentPoll", parentPoll.Milliseconds(), mustInt(t, hookJS, `const ORPHAN_MS = ([0-9_]+)`)},
		{"maxPayload", maxPayload, mustInt(t, hookJS, `const MAX_STDIN = ([0-9_]+) \* 1024 \* 1024`) * 1024 * 1024},
		{"maxConfig", maxConfig, mustInt(t, configCoreJS, `const MAX_BYTES = ([0-9_]+) \* 1024`) * 1024},
		{"maxLine", maxLine, mustInt(t, ipcCoreJS, `export const MAX_LINE = ([0-9_]+) \* 1024`) * 1024},
		{"maxSocketPath", maxSocketPath, mustInt(t, ipcJS, `const MAX_PATH_BYTES = ([0-9_]+)`)},
		{"maxNotice", maxNotice, mustInt(t, channelJS, `export const MAX_OUTPUT_BYTES = ([0-9_]+)`)},
		{"connectTimeout", connectTimeout.Milliseconds(), mustInt(t, ipcCoreJS, `timeoutMs = ([0-9_]+)`)},
	} {
		if c.goV != c.jsV {
			t.Errorf("%s mismatch: go=%d js=%d", c.name, c.goV, c.jsV)
		}
	}
	if !strings.Contains(configJS, `export const CLAUDE_CHAT_CONFIG_ENV = "AGENT_CHAT_CLAUDE_CONFIG"`) {
		t.Error("CLAUDE_CHAT_CONFIG_ENV mismatch")
	}
	if !strings.Contains(ipcJS, "claude-${digest}.sock") || !strings.Contains(ipcJS, ".slice(0, 16)") {
		t.Error("socket naming pattern mismatch in ipc.js")
	}
}
