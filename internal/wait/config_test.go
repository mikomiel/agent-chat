package wait

import (
	"math"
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
		with(`"hostToken":"\ud800"`):                       3540 * time.Second,
		minimal + strings.Repeat(" ", 16<<10-len(minimal)): 3540 * time.Second,
	} {
		configFile(t, text)
		got := loadConfig()
		if got == nil {
			t.Errorf("%.200q was refused", text)
		} else if got.hold != want || got.directory != "/tmp/s" {
			t.Errorf("%.200q: hold %v in %q, want %v", text, got.hold, got.directory, want)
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
		with(`"idleWakeHoldSeconds":0`),
		with(`"idleWakeHoldSeconds":1.5`),
		with(`"idleWakeHoldSeconds":"9"`),
		with(`"idleWakeHoldSeconds":null`),
		with(`"noticeBodies":"yes"`),
		with(`"mcpSessionArgument":1`),
		with(`"toolRoute":"http"`),
		strings.Replace(minimal, `"hostToken":"synthetic",`, "", 1),
		with("\"hostToken\":\"\xff\""),
		minimal + strings.Repeat(" ", 16<<10-len(minimal)+1),
	} {
		configFile(t, text)
		if loadConfig() != nil {
			t.Errorf("%.200q was accepted", text)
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
		if loadConfig() == nil {
			t.Fatal("the unchanged file was refused")
		}
		if err := change(path); err != nil {
			t.Fatal(err)
		}
		if loadConfig() != nil {
			t.Errorf("%s: accepted", name)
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
		loaded := loadConfig()
		if loaded == nil {
			t.Fatalf("%.80q: refused", c.text)
		}
		if got, err := loaded.setupHash(loaded.directory, c.key); err != nil || got != c.want {
			t.Errorf("%.80q with key %q: got %s, %v, want hash %s", c.text, c.key, got, err, c.want)
		}
	}
}

// shortDirectory exists because the path of t.TempDir can exceed the limit of a socket path.
func shortDirectory(t *testing.T) string {
	t.Helper()
	directory, err := os.MkdirTemp("/tmp", "acw-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(directory) })
	return directory
}

func TestStateDirectory(t *testing.T) {
	directory, err := filepath.EvalSymlinks(shortDirectory(t))
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(directory, "link")
	if err := os.Symlink(directory, link); err != nil {
		t.Fatal(err)
	}
	state := filepath.Join(directory, "s")
	if err := os.Mkdir(state, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, spelled := range []string{state, state + "/", directory + "//s/.", link + "/s", link + "/link/s/"} {
		if got, err := stateDirectory(spelled); err != nil || got != state {
			t.Errorf("%s: got %q, %v, want %q", spelled, got, err, state)
		}
	}
	open := filepath.Join(directory, "open")
	if err := os.Mkdir(open, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(open, 0o750); err != nil {
		t.Fatal(err)
	}
	for _, refused := range []string{
		link, link + "/", link + "/.", link + "///", link + "/./.",
		open, link + "/open", filepath.Join(directory, "missing"),
	} {
		if got, err := stateDirectory(refused); err == nil {
			t.Errorf("%s: got %q", refused, got)
		}
	}
}

func TestSocketPath(t *testing.T) {
	got, err := socketPath("/tmp/s", "zażółć")
	if want := "/tmp/s/claude-7eefe5e3046c86ce.sock"; err != nil || got != want {
		t.Errorf("got %q, %v, want %q", got, err, want)
	}
	if got, err := socketPath("/tmp/"+strings.Repeat("d", maxSocketPath), "m"); err == nil {
		t.Errorf("got %q", got)
	}
}

func TestSinceIsHostUptime(t *testing.T) {
	since, err := sinceMS()
	if err != nil {
		t.Fatal(err)
	}
	var now syscall.Sysinfo_t
	if err := syscall.Sysinfo(&now); err != nil {
		t.Fatal(err)
	}
	if uptime := float64(now.Uptime) * 1000; math.Abs(uptime-since) > 5000 {
		t.Errorf("got %v ms, the kernel says %v ms", since, uptime)
	}
}
