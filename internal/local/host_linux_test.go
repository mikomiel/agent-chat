package local

import (
	"errors"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
)

// The kernel is a second source of the same clock. In a container, lxcfs mounts a file of its own on /proc/uptime with the
// uptime of the container, and then the two sources differ without a defect.
func TestSinceIsHostUptime(t *testing.T) {
	mounts, err := os.ReadFile("/proc/self/mounts")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(mounts), " /proc/uptime ") {
		t.Skip("/proc/uptime is a mount of its own, so it does not show the uptime of the kernel")
	}
	since, err := SinceMS()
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

func TestRunsPrograms(t *testing.T) {
	directory := t.TempDir()
	if !RunsPrograms(directory) {
		t.Errorf("%s runs no program, but this test binary comes from such a directory", directory)
	}
	mounts, err := os.ReadFile("/proc/self/mounts")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(mounts), "proc /proc proc rw,nosuid,nodev,noexec") && RunsPrograms("/proc") {
		t.Error("/proc is mounted noexec and runs programs")
	}
	if RunsPrograms(filepath.Join(directory, "missing")) {
		t.Error("a missing directory runs programs")
	}
}

// A file can grow between the look at its size and the read. The environment of a process does so each time: it is a private
// file of its user, with the size 0. Its first 16 KiB are a complete record here.
func TestConfigThatIsLargerAtTheRead(t *testing.T) {
	configFile(t, minimal)
	child := exec.Command("cat")
	child.Env = []string{minimal + strings.Repeat(" ", maxConfig)}
	in, inErr := child.StdinPipe()
	out, outErr := child.StdoutPipe()
	if err := errors.Join(inErr, outErr, child.Start()); err != nil {
		t.Fatal(err)
	}
	defer func() {
		in.Close()
		child.Wait()
	}()
	// Start returns before the kernel has set the environment up. An echo shows that the program runs.
	if _, err := in.Write([]byte("x")); err != nil {
		t.Fatal(err)
	}
	if _, err := io.ReadFull(out, make([]byte, 1)); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join("/proc", strconv.Itoa(child.Process.Pid), "environ")
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	stat := info.Sys().(*syscall.Stat_t)
	if !info.Mode().IsRegular() || info.Mode().Perm()&0o077 != 0 || info.Size() != 0 || int(stat.Uid) != os.Geteuid() || stat.Nlink != 1 {
		t.Fatalf("%s is no private file with the size 0: %v", path, info)
	}
	if text, err := os.ReadFile(path); err != nil || !strings.HasPrefix(string(text), child.Env[0]) {
		t.Fatalf("%s has %.80q, %v", path, text, err)
	}
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", path)
	if Load() != nil {
		t.Error("a part of a file was accepted")
	}
}
