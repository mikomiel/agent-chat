package local

import (
	"os/exec"
	"reflect"
	"strings"
	"testing"
)

func TestRepositoriesForRemote(t *testing.T) {
	for _, c := range []struct {
		name, remote string
		config       map[string]string
		want         map[string][]string
	}{
		{"https github", "https://github.com/acme/widgets.git", nil, map[string][]string{"github": {"acme/widgets"}}},
		{"http gitlab nested", "http://gitlab.com/group/sub/service", nil, map[string][]string{"gitlab": {"group/sub/service"}}},
		{"ssh port userinfo", "ssh://git@github.com:2222/acme/widgets.git", nil, map[string][]string{"github": {"acme/widgets"}}},
		{"scp", "git@github.com:acme/widgets.git", nil, map[string][]string{"github": {"acme/widgets"}}},
		{"https userinfo", "https://user:secret@github.com/acme/widgets.git", nil, map[string][]string{"github": {"acme/widgets"}}},
		{"custom host", "https://git.example.com/team/tools.git", map[string]string{"git.example.com": "forgejo"},
			map[string][]string{"forgejo": {"team/tools"}}},
		{"config overrides built-in", "https://github.com/acme/widgets.git", map[string]string{"github.com": "forgejo"},
			map[string][]string{"forgejo": {"acme/widgets"}}},
		{"unmapped host", "https://bitbucket.example/acme/widgets.git", nil, map[string][]string{}},
		{"invalid path", "https://github.com/acme/a/b/c/d/e", nil, map[string][]string{}},
		{"not a remote", "not a url", nil, map[string][]string{}},
		{"empty", "", nil, map[string][]string{}},
	} {
		got := RepositoriesForRemote(c.remote, c.config)
		if !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: got %v, want %v", c.name, got, c.want)
		}
		if strings.Contains(c.remote, "secret") && strings.Contains(strings.Join(got["github"], " "), "secret") {
			t.Errorf("%s leaked userinfo", c.name)
		}
	}
}

func TestRepositoriesForCwd(t *testing.T) {
	root := t.TempDir()
	if got := RepositoriesForCwd(root, nil); len(got) != 0 {
		t.Errorf("non-git directory mapped to %v", got)
	}
	if err := exec.Command("git", "-C", root, "init", "-q").Run(); err != nil {
		t.Skipf("git unavailable: %v", err)
	}
	if err := exec.Command("git", "-C", root, "remote", "add", "origin", "https://github.com/acme/widgets.git").Run(); err != nil {
		t.Fatal(err)
	}
	want := map[string][]string{"github": {"acme/widgets"}}
	if got := RepositoriesForCwd(root, nil); !reflect.DeepEqual(got, want) {
		t.Errorf("got %v, want %v", got, want)
	}
	if got := RepositoriesForCwd("relative", nil); len(got) != 0 {
		t.Errorf("relative cwd mapped to %v", got)
	}
}

func TestConfigForgeHosts(t *testing.T) {
	for text, want := range map[string]map[string]string{
		with(`"forgeHosts":{}`): {},
		with(`"forgeHosts":{"git.example.com":"forgejo","github.com":"github"}`): {
			"git.example.com": "forgejo", "github.com": "github",
		},
	} {
		configFile(t, text)
		got := Load()
		if got == nil {
			t.Fatalf("%.200q was refused", text)
		}
		if !reflect.DeepEqual(got.ForgeHosts, want) {
			t.Errorf("%s: got %v, want %v", text, got.ForgeHosts, want)
		}
	}
	entries := make([]string, 33)
	for i := range entries {
		entries[i] = `"h` + string(rune('a'+i%26)) + string(rune('a'+i/26)) + `.example.com":"github"`
	}
	var many strings.Builder
	for i, entry := range entries {
		if i > 0 {
			many.WriteByte(',')
		}
		many.WriteString(entry)
	}
	for _, text := range []string{
		with(`"forgeHosts":[]`),
		with(`"forgeHosts":"x"`),
		with(`"forgeHosts":null`),
		with(`"forgeHosts":{"Git.Example.com":"github"}`),
		with(`"forgeHosts":{"https://git.example.com":"github"}`),
		with(`"forgeHosts":{"git.example.com/path":"github"}`),
		with(`"forgeHosts":{"git.example.com:443":"github"}`),
		with(`"forgeHosts":{"git example.com":"github"}`),
		with(`"forgeHosts":{"git.example.com":"bitbucket"}`),
		with(`"forgeHosts":{"git.example.com":1}`),
		with(`"forgeHosts":{"__proto__":"github"}`),
		with(`"forgeHosts":{"constructor":"github"}`),
		with(`"forgeHosts":{"prototype":"github"}`),
		with(`"forgeHosts":{` + many.String() + `}`),
	} {
		configFile(t, text)
		if Load() != nil {
			t.Errorf("%.200q was accepted", text)
		}
	}
}
