package local

import (
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func TestAntigravityConfig(t *testing.T) {
	path := configFile(t, minimal)
	if Antigravity.Load() != nil || Antigravity.ConfigIdentity() != "" {
		t.Error("it read the config of Claude Code")
	}
	t.Setenv("AGENT_CHAT_ANTIGRAVITY_CONFIG", path)
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", "")
	for text, accepted := range map[string]bool{
		minimal:                           true,
		with(`"idleWake":false`):          true,
		with(`"noticeBodies":true`):       true,
		with(`"idleWake":0`):              false,
		with(`"idleWakeHoldSeconds":60`):  false,
		with(`"mcpSessionArgument":true`): false,
	} {
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		config := Antigravity.Load()
		if got := config != nil; got != accepted {
			t.Errorf("%s: accepted is %v", text, got)
		}
		if config != nil && config.IdleWake != !strings.Contains(text, "idleWake") {
			t.Errorf("%s: the idle wake is %v", text, config.IdleWake)
		}
	}
}

// The idle time and the size limits come from files that both packages have.
func TestAntigravityParity(t *testing.T) {
	lib := "../../antigravity/lib/"
	configJS, ipcJS, latchJS := readJS(t, lib+"config.js"), readJS(t, lib+"ipc.js"), readJS(t, lib+"latch.js")
	want := map[string]bool{}
	for _, key := range quoted(matchOne(t, readJS(t, lib+"config-core.js"), `const REQUIRED = \[([^\]]+)\]`)[1]) {
		want[key] = true
	}
	reader := matchOne(t, configJS, `readerFor\(\s*\[([^\]]+)\],\s*\{([\s\S]*?)\},?\s*\)`)
	for _, key := range quoted(reader[1]) {
		want[key] = false
	}
	for _, own := range regexp.MustCompile(`(\w+)\s*:`).FindAllStringSubmatch(reader[2], -1) {
		want[own[1]] = false
	}
	got := map[string]bool{}
	for key, f := range packages[Antigravity].fields {
		got[key] = f.required
	}
	if !maps.Equal(got, want) {
		t.Errorf("the config keys are %v, in JavaScript %v", got, want)
	}
	if name := matchOne(t, configJS, `ANTIGRAVITY_CHAT_CONFIG_ENV = "(.+)"`)[1]; name != packages[Antigravity].variable {
		t.Errorf("the variable is %s in JavaScript", name)
	}
	if name := matchOne(t, readJS(t, lib+"worker.js"), `workerFor\("(.+)"\)`)[1]; name != Antigravity.Harness() {
		t.Errorf("the harness is %s in JavaScript", name)
	}
	if limit := mustInt(t, ipcJS, `const MAX_PATH_BYTES = ([0-9_]+)`); limit != MaxSocketPath {
		t.Errorf("the limit of a socket path is %d in JavaScript", limit)
	}
	path, err := Antigravity.SocketPath("/s", "m")
	if want := "/s/antigravity-" + digest([]byte("m"))[:16] + ".sock"; err != nil || path != want {
		t.Errorf("the socket is %s, %v", path, err)
	}
	for _, text := range []string{"`antigravity-${digest}.sock`", ".slice(0, 16)"} {
		if !strings.Contains(ipcJS, text) {
			t.Errorf("ipc.js has no %s", text)
		}
	}
	for _, text := range []string{`createHash("sha256").update(`, "`${dev}:${ino}:${size}:${ctimeNs}`", ".slice(0, 16)"} {
		if !strings.Contains(latchJS, text) {
			t.Errorf("latch.js has no %s", text)
		}
	}
}

func TestConfigIdentity(t *testing.T) {
	path := filepath.Join(t.TempDir(), "chat.json")
	t.Setenv("AGENT_CHAT_ANTIGRAVITY_CONFIG", path)
	seen := map[string]bool{"": true}
	if got := Antigravity.ConfigIdentity(); got != "" {
		t.Errorf("a missing file is %q", got)
	}
	for _, text := range []string{"a", "bc"} {
		if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		got := Antigravity.ConfigIdentity()
		if len(got) != 16 || seen[got] || got != Antigravity.ConfigIdentity() {
			t.Errorf("the file is %q", got)
		}
		seen[got] = true
	}
}
