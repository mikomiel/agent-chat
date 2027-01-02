package main

import (
	"bytes"
	"encoding/json/v2"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/mikomiel/sessionyard/internal/local"
)

const asProgram = "AGENT_CHAT_TEST_PROGRAM"

// The test binary is also the program, so that the tests see its exit code and its pipes.
func TestMain(m *testing.M) {
	if os.Getenv(asProgram) != "" {
		main()
		return
	}
	os.Exit(m.Run())
}

func program(t *testing.T, input []byte, arguments ...string) (command *exec.Cmd, stdout, stderr *bytes.Buffer) {
	t.Helper()
	path, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	command = exec.CommandContext(t.Context(), path, arguments...)
	stdout, stderr = &bytes.Buffer{}, &bytes.Buffer{}
	command.Env = []string{asProgram + "=1"}
	command.Stdin, command.Stdout, command.Stderr = bytes.NewReader(input), stdout, stderr
	return command, stdout, stderr
}

func exitCode(err error) int {
	if exit, ok := errors.AsType[*exec.ExitError](err); ok {
		return exit.ExitCode()
	}
	return 0
}

func TestCommands(t *testing.T) {
	for _, c := range []struct {
		arguments, stdout string
		code              int
		usage             bool
	}{
		{"probe", "sessionyard-session\n", 0, false},
		{"worker", "", 0, false}, // stdin is at its end
		{"", "", 2, true},
		{"other", "", 2, true},
		{"idle", "", 2, true},
		{"idle /tmp/x -1", "", 2, true},
		{"idle /tmp/x 0 extra", "", 2, true},
		{"worker extra", "", 2, true},
		{"antigravity-receiver session", "", 2, true},
	} {
		command, stdout, stderr := program(t, nil, strings.Fields(c.arguments)...)
		err := command.Run()
		if got := exitCode(err); got != c.code || stdout.String() != c.stdout || (stderr.Len() > 0) != c.usage {
			t.Errorf("%q: %v, stdout %q, stderr %q", c.arguments, err, stdout, stderr)
		}
	}
}

// SIGQUIT makes the runtime end as in a crash: with the trace of every goroutine. The worker holds both credentials then.
func TestCrashIsSilent(t *testing.T) {
	directory := t.TempDir()
	if err := os.Chmod(directory, 0o700); err != nil {
		t.Fatal(err)
	}
	joining, crashed := make(chan struct{}), make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		close(joining)
		<-crashed
	}))
	defer server.Close()
	frame := map[string]any{
		"id": 0, "op": "join", "enabled": true, "directory": directory, "native_session_id": "native",
		"boot_id": "00000000-0000-4000-8000-000000000001", "server_origin": server.URL,
		"host_token": strings.Repeat("a", 64), "harness": "claude",
	}
	if local.HasAccessLists { // the join must name a private config file there
		config := filepath.Join(t.TempDir(), "chat.json")
		if err := os.WriteFile(config, []byte("{}"), 0o600); err != nil {
			t.Fatal(err)
		}
		frame["config_file"] = config
	}
	join, err := json.Marshal(frame)
	if err != nil {
		t.Fatal(err)
	}
	command, stdout, stderr := program(t, append(join, '\n'), "worker")
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	<-joining
	signalled := command.Process.Signal(syscall.SIGQUIT)
	err = command.Wait()
	close(crashed)
	if signalled != nil || exitCode(err) != 2 || stdout.Len() != 0 || stderr.Len() != 0 {
		t.Errorf("%v, %v, stdout %q, stderr %q", signalled, err, stdout, stderr)
	}
}
