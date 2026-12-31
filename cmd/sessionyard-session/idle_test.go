package main

import (
	"bufio"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"testing"
	"time"
)

// Only the wake word ends the waiter. After anything else, and without a listener, it connects again.
func TestIdle(t *testing.T) {
	directory, err := os.MkdirTemp("", "idle") // the directory of the test can be too long for a socket
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(directory)
	path := filepath.Join(directory, "s")
	command, stdout, stderr := program(t, nil, "idle", path)
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	time.Sleep(idleRetry / 2) // so that it nearly always finds no socket at first
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	listener.SetDeadline(time.Now().Add(soon))
	var last time.Time
	for _, parts := range [][]string{
		{""}, {"wake\n"}, {`"wake"`}, {`{"wake":true}` + "\n"}, {wakeWord + "x"}, {strings.Repeat("x", 100), wakeWord},
		{`"wa`, `ke"` + "\n"}, // the wake
	} {
		conn, err := listener.Accept()
		if err != nil {
			t.Fatal(err)
		}
		if pause := time.Since(last); pause < idleRetry*9/10 {
			t.Errorf("it came again after %v", pause)
		}
		conn.SetDeadline(time.Now().Add(soon))
		if frame, err := bufio.NewReader(conn).ReadString('\n'); frame != "{}\n" {
			t.Errorf("it sent %q, %v", frame, err)
		}
		for _, part := range parts {
			conn.Write([]byte(part))
			time.Sleep(10 * time.Millisecond) // so that it reads each part alone
		}
		last = time.Now()
		conn.Close()
	}
	if err := command.Wait(); err != nil || stdout.String() != wokenText || stderr.Len() != 0 {
		t.Errorf("%v, stdout %q, stderr %q", err, stdout, stderr)
	}
}

func TestIdleParity(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "integrations", "antigravity", "scripts", "wait.js"))
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{
		"RETRY_MS": strconv.FormatInt(idleRetry.Milliseconds(), 10),
		"WAKE":     "'" + strings.ReplaceAll(wakeWord, "\n", `\n`) + "'",
		"TEXT":     `"` + strings.ReplaceAll(wokenText, "\n", `\n`) + `"`,
	} {
		found := regexp.MustCompile(`(?m)^const ` + name + ` = (.+?)(?: //.*)?$`).FindSubmatch(raw)
		if found == nil || strings.ReplaceAll(string(found[1]), "1_000", "1000") != want {
			t.Errorf("%s: JavaScript has %s, want %s", name, found, want)
		}
	}
}
