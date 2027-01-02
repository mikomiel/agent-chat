package main

import (
	"bufio"
	"bytes"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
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

// A waiter that stays disconnected for its limit writes the empty private marker, prints the retirement line and exits 0.
func TestIdleExpiresAfterDisconnect(t *testing.T) {
	directory := t.TempDir()
	path := filepath.Join(directory, "s")
	command, stdout, stderr := program(t, nil, "idle", path, "1")
	if err := command.Run(); exitCode(err) != 0 || stdout.String() != expiredText || stderr.Len() != 0 {
		t.Fatalf("%v, stdout %q, stderr %q", err, stdout, stderr)
	}
	info, err := os.Lstat(path + ".expired")
	if err != nil || !info.Mode().IsRegular() || info.Size() != 0 || info.Mode().Perm() != 0o600 {
		t.Errorf("the marker is %v, %v", info, err)
	}
}

// A successful connection resets the disconnected time, even when it closes without a wake.
func TestIdleConnectionResetsDisconnect(t *testing.T) {
	directory := t.TempDir()
	path := filepath.Join(directory, "s")
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	command, stdout, stderr := program(t, nil, "idle", path, "1")
	command.Stdout = nil
	pipe, err := command.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	outDone := make(chan string, 1)
	go func() {
		var buf bytes.Buffer
		buf.ReadFrom(pipe)
		outDone <- buf.String()
	}()
	_ = stdout
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	listener.SetDeadline(time.Now().Add(5 * time.Second))
	for range 3 { // more than the limit, one connection each second
		conn, err := listener.Accept()
		if err != nil {
			t.Fatal(err)
		}
		conn.SetDeadline(time.Now().Add(time.Second))
		if frame, err := bufio.NewReader(conn).ReadString('\n'); frame != "{}\n" {
			t.Errorf("it sent %q, %v", frame, err)
		}
		conn.Close()
	}
	select {
	case early := <-outDone:
		t.Fatalf("it exited early with %q before the disconnect", early)
	default:
	}
	listener.Close()
	out := <-outDone
	if err := command.Wait(); exitCode(err) != 0 || out != expiredText || stderr.Len() != 0 {
		t.Errorf("%v, stdout %q, stderr %q", err, out, stderr)
	}
	if _, err := os.Lstat(path + ".expired"); err != nil {
		t.Errorf("no marker: %v", err)
	}
}

func TestIdleRejectsInvalidLimit(t *testing.T) {
	for _, limit := range []string{"-1", "abc", "1.5", "+1", ""} {
		directory := t.TempDir()
		path := filepath.Join(directory, "s")
		command, stdout, stderr := program(t, nil, "idle", path, limit)
		err := command.Run()
		if exitCode(err) != 2 || stdout.Len() != 0 || stderr.Len() == 0 {
			t.Errorf("%q: %v, stdout %q, stderr %q", limit, err, stdout, stderr)
		}
		if _, err := os.Lstat(path + ".expired"); !os.IsNotExist(err) {
			t.Errorf("%q: marker %v", limit, err)
		}
	}
}

// Zero keeps the unlimited wait of the omitted argument.
func TestIdleZeroWaitsWithoutLimit(t *testing.T) {
	directory := t.TempDir()
	path := filepath.Join(directory, "s")
	command, stdout, stderr := program(t, nil, "idle", path, "0")
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	time.Sleep(idleRetry / 2)
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	listener.SetDeadline(time.Now().Add(soon))
	conn, err := listener.Accept()
	if err != nil {
		t.Fatal(err)
	}
	if frame, err := bufio.NewReader(conn).ReadString('\n'); frame != "{}\n" {
		t.Errorf("it sent %q, %v", frame, err)
	}
	conn.Write([]byte(wakeWord))
	conn.Close()
	if err := command.Wait(); exitCode(err) != 0 || stdout.String() != wokenText || stderr.Len() != 0 {
		t.Errorf("%v, stdout %q, stderr %q", err, stdout, stderr)
	}
	if _, err := os.Lstat(path + ".expired"); !os.IsNotExist(err) {
		t.Errorf("marker present: %v", err)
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
		"EXPIRED":  `"` + strings.ReplaceAll(expiredText, "\n", `\n`) + `"`,
	} {
		found := regexp.MustCompile(`(?m)^const ` + name + ` = (.+?)(?: //.*)?$`).FindSubmatch(raw)
		if found == nil || strings.ReplaceAll(string(found[1]), "1_000", "1000") != want {
			t.Errorf("%s: JavaScript has %s, want %s", name, found, want)
		}
	}
}

func TestExpireReplacesHardLinkWithoutTruncating(t *testing.T) {
	directory := t.TempDir()
	victim := filepath.Join(directory, "victim")
	if err := os.WriteFile(victim, []byte("keep me"), 0o600); err != nil {
		t.Fatal(err)
	}
	socket := filepath.Join(directory, "s")
	if err := os.Link(victim, socket+".expired"); err != nil {
		t.Fatal(err)
	}
	expire(socket)
	if content, err := os.ReadFile(victim); err != nil || string(content) != "keep me" {
		t.Errorf("the linked file is %q, %v", content, err)
	}
	info, err := os.Lstat(socket + ".expired")
	stat, ok := info.Sys().(*syscall.Stat_t)
	if err != nil || !info.Mode().IsRegular() || info.Size() != 0 || info.Mode().Perm() != 0o600 || !ok || stat.Nlink != 1 {
		t.Errorf("the marker is %v, %v", info, err)
	}
}

func TestExpireReplacesFIFO(t *testing.T) {
	directory := t.TempDir()
	socket := filepath.Join(directory, "s")
	if err := syscall.Mkfifo(socket+".expired", 0o600); err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		expire(socket)
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("expire blocked on the FIFO")
	}
	info, err := os.Lstat(socket + ".expired")
	if err != nil || !info.Mode().IsRegular() || info.Size() != 0 || info.Mode().Perm() != 0o600 {
		t.Errorf("the marker is %v, %v", info, err)
	}
}
