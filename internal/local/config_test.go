package local

import (
	"encoding/json/jsontext"
	"encoding/json/v2"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

const minimal = `{"serverOrigin":"https://chat.example","hostToken":"synthetic","python":"/usr/bin/python3","directory":"/tmp/s","chatEnabled":true}`

// with adds members to the minimal record. JSON takes the last of two equal names, so it also replaces one.
func with(members string) string { return strings.TrimSuffix(minimal, "}") + "," + members + "}" }

func configFile(t *testing.T, text string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "chat.json")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", path)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "")
	t.Setenv("AGENT_CHAT_CONNECTION_KEY", "")
	return path
}

func antigravityConfigFile(t *testing.T, text string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "chat.json")
	if err := os.WriteFile(path, []byte(text), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("AGENT_CHAT_ANTIGRAVITY_CONFIG", path)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "")
	t.Setenv("AGENT_CHAT_CONNECTION_KEY", "")
	return path
}

func TestAntigravityWaiterMaxDisconnected(t *testing.T) {
	for text, accepted := range map[string]bool{
		minimal: true,
		with(`"idleWaiterMaxDisconnectedSeconds":0`):    true,
		with(`"idleWaiterMaxDisconnectedSeconds":60`):   true,
		with(`"idleWaiterMaxDisconnectedSeconds":60.0`): true,
		with(`"idleWaiterMaxDisconnectedSeconds":-1`):   false,
		with(`"idleWaiterMaxDisconnectedSeconds":0.5`):  false,
		with(`"idleWaiterMaxDisconnectedSeconds":"60"`): false,
		with(`"idleWaiterMaxDisconnectedSeconds":null`): false,
		with(`"idleWaiterMaxDisconnectedSeconds":true`): false,
	} {
		antigravityConfigFile(t, text)
		got := Antigravity.Load()
		if (got != nil) != accepted {
			t.Errorf("%.120q: accepted is %v", text, got != nil)
		}
	}
	for text, want := range map[string]time.Duration{
		minimal: 0,
		with(`"idleWaiterMaxDisconnectedSeconds":0`):    0,
		with(`"idleWaiterMaxDisconnectedSeconds":90`):   90 * time.Second,
		with(`"idleWaiterMaxDisconnectedSeconds":1e21`): 9223372036 * time.Second,
	} {
		antigravityConfigFile(t, text)
		got := Antigravity.Load()
		if got == nil || got.IdleWaiterMaxDisconnected != want {
			t.Errorf("%.120q: got %+v, want max disconnected %v", text, got, want)
		}
	}
}

func TestConfigHold(t *testing.T) {
	for text, want := range map[string]time.Duration{
		minimal:                                            3540 * time.Second,
		"\ufeff" + minimal:                                 3540 * time.Second,
		with(`"idleWakeHoldSeconds":1`):                    10 * time.Second,
		with(`"idleWakeHoldSeconds":10`):                   10 * time.Second,
		with(`"idleWakeHoldSeconds":60.0`):                 60 * time.Second,
		with(`"idleWakeHoldSeconds":8385`):                 8385 * time.Second,
		with(`"idleWakeHoldSeconds":8386`):                 8385 * time.Second,
		with(`"idleWakeHoldSeconds":1e21`):                 8385 * time.Second,
		with(`"idleWakeHoldSeconds":1.0000000000000001`):   10 * time.Second, // the nearest double is 1
		with(`"idleWakeHoldSeconds":60.000000000000001`):   60 * time.Second,
		with(`"hostToken":"\ud800"`):                       3540 * time.Second,
		minimal + strings.Repeat(" ", 16<<10-len(minimal)): 3540 * time.Second,
	} {
		configFile(t, text)
		got := Load()
		if got == nil {
			t.Errorf("%.200q was refused", text)
		} else if got.Hold != want || got.Directory != "/tmp/s" {
			t.Errorf("%.200q: hold %v in %q, want %v", text, got.Hold, got.Directory, want)
		}
	}
}

func TestConfigRefusesContent(t *testing.T) {
	for _, text := range []string{
		"", "null", "[]", "{", minimal + "x",
		with(`"unknown":1`),
		with(`"ChatEnabled":true`),
		with(`"chatEnabled":false`),
		with(`"chatEnabled":"true"`),
		with(`"directory":"s"`),
		with(`"python":"python3"`),
		with(`"serverOrigin":""`),
		with(`"hostToken":5`),
		with(`"idleReleaseSeconds":-1`),
		with(`"idleReleaseSeconds":0.5`),
		with(`"idleReleaseSeconds":"3600"`),
		with(`"idleReleaseSeconds":null`),
		with(`"idleReleaseSeconds":true`),
		with(`"idleWakeHoldSeconds":0`),
		with(`"idleWakeHoldSeconds":1.5`),
		with(`"idleWakeHoldSeconds":"9"`),
		with(`"idleWakeHoldSeconds":null`),
		with(`"idleWakeHoldSeconds":-0`),
		with(`"idleWakeHoldSeconds":1e400`), // more than a double holds
		with(`"idleWakeHoldSeconds":-1e400`),
		with(`"noticeBodies":"yes"`),
		with(`"noticeBodies":1`),
		with(`"noticeBodies":0`),
		with(`"noticeBodies":null`),
		with(`"mcpSessionArgument":1`),
		with(`"mcpSessionArgument":"true"`),
		with(`"mcpSessionArgument":""`),
		with(`"mcpSessionArgument":null`),
		with(`"toolRoute":"http"`),
		with(`"idleWaiterMaxDisconnectedSeconds":60`), // Antigravity only
		strings.Replace(minimal, `"hostToken":"synthetic",`, "", 1),
		with("\"hostToken\":\"\xff\""),
		minimal + strings.Repeat(" ", 16<<10-len(minimal)+1),
	} {
		configFile(t, text)
		if Load() != nil {
			t.Errorf("%.200q was accepted", text)
		}
	}
}

func TestConfigRequires(t *testing.T) {
	for _, name := range []string{"chatEnabled", "directory", "serverOrigin", "hostToken", "python"} {
		for _, value := range []string{"", `""`, "1", "null", "false", `["/usr/bin/python3"]`, "{}"} { // "" is no such key
			var record map[string]jsontext.Value
			if err := json.Unmarshal([]byte(minimal), &record); err != nil {
				t.Fatal(err)
			}
			delete(record, name)
			if value != "" {
				record[name] = jsontext.Value(value)
			}
			text, err := json.Marshal(record)
			if err != nil {
				t.Fatal(err)
			}
			configFile(t, string(text))
			if Load() != nil {
				t.Errorf("%s was accepted", text)
			}
		}
	}
}

func TestConfigRefusesPlace(t *testing.T) {
	for name, change := range map[string]func(path string) error{
		"delegated child": func(string) error { return os.Setenv("AGENT_CHAT_DELEGATED_CHILD", "1") },
		"no variable":     func(string) error { return os.Unsetenv("AGENT_CHAT_CLAUDE_CONFIG") },
		"relative path": func(path string) error {
			t.Chdir(filepath.Dir(path))
			return os.Setenv("AGENT_CHAT_CLAUDE_CONFIG", filepath.Base(path))
		},
		"missing file":   os.Remove,
		"readable group": func(path string) error { return os.Chmod(path, 0o640) },
		"hard link":      func(path string) error { return os.Link(path, path+".hard") },
		"symlink": func(path string) error {
			if err := os.Rename(path, path+".real"); err != nil {
				return err
			}
			return os.Symlink(path+".real", path)
		},
		"FIFO": func(path string) error {
			if err := os.Remove(path); err != nil {
				return err
			}
			if err := syscall.Mkfifo(path, 0o600); err != nil {
				return err
			}
			writer, err := os.OpenFile(path, os.O_RDWR, 0)
			if err != nil {
				return err
			}
			t.Cleanup(func() { writer.Close() })
			_, err = writer.WriteString(minimal)
			return err
		},
	} {
		path := configFile(t, minimal)
		if Load() == nil {
			t.Fatal("the unchanged file was refused")
		}
		if err := change(path); err != nil {
			t.Fatal(err)
		}
		if Load() != nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestConfigDelegatedChild(t *testing.T) {
	configFile(t, minimal)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "0") // only 1 names a delegated child
	if Load() == nil {
		t.Error("the value 0 turned chat off")
	}
}

func TestConfigRefusesMode(t *testing.T) {
	path := configFile(t, minimal)
	for mode, accepted := range map[os.FileMode]bool{
		0o600: true, 0o400: true,
		0o640: false, 0o620: false, 0o610: false, 0o604: false, 0o602: false, 0o601: false, 0o644: false, 0o666: false,
	} {
		if err := os.Chmod(path, mode); err != nil {
			t.Fatal(err)
		}
		if got := Load() != nil; got != accepted {
			t.Errorf("mode %o: accepted is %v", mode, got)
		}
	}
}

func TestConfigRefusesOwner(t *testing.T) {
	if os.Geteuid() != 0 {
		t.Skip("only root can give a file away")
	}
	path := configFile(t, minimal)
	if Load() == nil {
		t.Fatal("the own file was refused")
	}
	if err := os.Chown(path, 1, -1); err != nil {
		t.Fatal(err)
	}
	if Load() != nil {
		t.Error("the file of another user was accepted")
	}
}

func TestConfigValues(t *testing.T) {
	for text, want := range map[string]Config{
		minimal: {ToolRoute: "cli", IdleRelease: 12 * time.Hour},
		with(`"noticeBodies":true,"toolRoute":"mcp","idleReleaseSeconds":90`): {NoticeBodies: true, ToolRoute: "mcp", IdleRelease: 90 * time.Second},
		with(`"noticeBodies":false,"idleReleaseSeconds":0`):                   {ToolRoute: "cli"},
		with(`"idleReleaseSeconds":1e21`):                                     {ToolRoute: "cli", IdleRelease: 9223372036 * time.Second},
	} {
		configFile(t, text)
		got := Load()
		if got == nil {
			t.Fatalf("%q was refused", text)
		}
		if got.NoticeBodies != want.NoticeBodies || got.ToolRoute != want.ToolRoute || got.IdleRelease != want.IdleRelease ||
			got.ServerOrigin != "https://chat.example" || got.HostToken != "synthetic" {
			t.Errorf("%q: got %+v", text, got)
		}
	}
}

// The file is accepted in each case, as the waiter needs.
func TestPython(t *testing.T) {
	for token, want := range map[string]string{
		`"/usr/p\u0079"`:         "/usr/py",
		`"/usr/\ud83d\ude00/py"`: "/usr/😀/py",
		"\"/usr/\ufffd/py\"":     "/usr/\ufffd/py",
		`"/usr/\ud800/py"`:       "",
		`"/usr/\ude00\ud83d"`:    "",
	} {
		configFile(t, with(`"python":`+token))
		loaded := Load()
		if loaded == nil {
			t.Fatalf("%s: the file was refused", token)
		}
		if got, err := loaded.Python(); got != want || (err != nil) != (want == "") {
			t.Errorf("%s: got %q, %v, want %q", token, got, err, want)
		}
	}
}

// The wanted values come from setupHash in integrations/claude-code/lib/ipc-core.js for the same text and key.
func TestSetupHash(t *testing.T) {
	const plain = "153fc6bc970708f40ba5779b220c859845afff363d1258f84d5047ec8e2eca4d"
	valid := "ack_" + strings.Repeat("k", 43)
	for _, c := range []struct{ text, key, want string }{
		{minimal, "", plain},
		{minimal, valid, "b6e9f4c18dc9df8004a33145d4221ff0d27bbf7f0a66c3e6585e8772a7a2c64e"},
		{minimal, "ack_short", plain},
		{minimal, valid + "\n", plain},
		{
			`{"chatEnabled":true,"directory":"/tmp/s","serverOrigin":"https://chat.example",` +
				`"hostToken":"a<&>\u2028\u00e9\u0001\u007f\b\f\n\"\\/😀","python":"/usr/bin/python3","idleReleaseSeconds":1e21,` +
				`"idleWakeHoldSeconds":60.0,"noticeBodies":true,"mcpSessionArgument":false,"toolRoute":"mcp"}`,
			"", "a34edfc7891a7648d56a3d6d3ae8e721c291cb5342375692c7edaa43a040ce10",
		},
		{with(`"hostToken":"\ud800"`), "", "677c295a0d734fbce9ac2d26026a342242277eb82cff3ed9ec6c75a5c6c1a60c"},
		{with(`"hostToken":"\uD800"`), "", "677c295a0d734fbce9ac2d26026a342242277eb82cff3ed9ec6c75a5c6c1a60c"},
		{with(`"hostToken":"\udc00x\ud83d"`), "", "482d91a173b67cea554d65d704db558045d565ce6d8a64e4d634b460e926c5e6"},
		{with(`"hostToken":"\ud800\ud83d\ude00"`), "", "a9e2b3dc05e238d3f4df8098db06175f1be3b96f934a38e01822504f5e9079a8"},
		{with(`"hostToken":"\\ud800"`), "", "843fd10fc06962b464fe7517f9ca093b4e2b866974d6a60bca60ae30291c1774"},
		{with(`"idleReleaseSeconds":-0`), "", "4f3f6a7926bd8204fc9d21d18280cd16aae12d4ceec7c7e2f4962a04fbed7794"},
	} {
		configFile(t, c.text)
		loaded := Load()
		if loaded == nil {
			t.Fatalf("%.80q: refused", c.text)
		}
		if got, err := loaded.SetupHash(loaded.Directory, KeyDigest(c.key)); err != nil || got != c.want {
			t.Errorf("%.80q with key %q: got %s, %v, want hash %s", c.text, c.key, got, err, c.want)
		}
	}
}

func TestSocketPath(t *testing.T) {
	got, err := SocketPath("/tmp/s", "zażółć")
	if want := "/tmp/s/claude-7eefe5e3046c86ce.sock"; err != nil || got != want {
		t.Errorf("got %q, %v, want %q", got, err, want)
	}
	if got, err := SocketPath("/tmp/"+strings.Repeat("d", MaxSocketPath), "m"); err == nil {
		t.Errorf("got %q", got)
	}
}
