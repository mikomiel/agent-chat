package receiver

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"strconv"
	"strings"
	"syscall"
	"uuid"
)

// This file is the bind lock of integrations/shared/ipc-core.js and the owner check of integrations/shared/process.js. A Node
// receiver and a Go receiver can start for one session, so the names, the holder line and the takeover rule are the same.

const (
	maxLockBytes = 512
	lockAttempts = 3
)

var errReceiverRunning = errors.New("CHAT_RECEIVER_RUNNING")

// takeBindLock takes the lock or returns errReceiverRunning when another process holds it. The lock names its holder,
// "<pid> <start time, or -> <token>", and is linked into place whole, so no reader sees half of it. The holder removes it.
func takeBindLock(path string) error { return takeLock(path, holderGone) }

// takeLock replaces a lock when stale says so of its line.
func takeLock(path string, stale func(line string) bool) error {
	start := processStartTime(os.Getpid())
	if start == "" {
		start = "-"
	}
	temporary := path + "." + uuid.NewV4().String()
	defer os.Remove(temporary)
	if err := os.WriteFile(temporary, fmt.Appendf(nil, "%d %s %s", os.Getpid(), start, uuid.NewV4()), 0o600); err != nil {
		return err
	}
	for range lockAttempts {
		err := os.Link(temporary, path)
		if err == nil {
			return nil
		}
		if !errors.Is(err, fs.ErrExist) {
			return err
		}
		seen, err := readLock(path)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		// A holder line that cannot be read counts as held.
		if err != nil || !stale(seen) || !retireLock(path, seen) {
			return errReceiverRunning
		}
	}
	return errReceiverRunning
}

// retireLock removes a lock whose holder is gone, given the line that was read from it. It returns true when the caller can
// try to take the lock again. The lock first gets a second name that only one contender can create for this line, and it goes
// only if that name holds the line. So a contender with an old reading never removes the lock of a successor.
//
// A contender that is killed between the two names leaves both, and later receivers then stand back.
func retireLock(path, seen string) bool {
	sum := sha256.Sum256([]byte(seen))
	retired := path + ".retired-" + hex.EncodeToString(sum[:])[:16]
	if err := os.Link(path, retired); err != nil {
		return errors.Is(err, fs.ErrNotExist)
	}
	defer os.Remove(retired)
	if now, err := readLock(retired); err == nil && now == seen {
		os.Remove(path)
	}
	return true
}

func readLock(path string) (string, error) {
	return readLine(path, func(info fs.FileInfo) bool { return info.Mode().IsRegular() })
}

// readLine reads a small file that passes the check. It never follows a link.
func readLine(path string, accept func(fs.FileInfo) bool) (string, error) {
	// O_NONBLOCK keeps a FIFO from blocking the open before the check for a regular file.
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return "", err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return "", err
	}
	if !accept(info) {
		return "", errors.New("the file is not the kind that is expected")
	}
	line, err := io.ReadAll(io.LimitReader(file, maxLockBytes+1))
	if err == nil && len(line) > maxLockBytes {
		err = errors.New("the file is too large")
	}
	return string(line), err
}

// holderGone reports that the exact process of a holder line has ended: its pid does not run, or runs with another start time.
// A line or a start time that cannot be read proves nothing.
func holderGone(line string) bool {
	pid, start, ok := holderOf(line)
	if !ok {
		return false
	}
	if !processAlive(pid) {
		return true
	}
	current := processStartTime(pid)
	return start != "-" && current != "" && current != start
}

// holderOf reads a holder line. start is "-" when the holder could not read its own.
func holderOf(line string) (pid int, start string, ok bool) {
	parts := strings.Split(line, " ")
	if len(parts) != 3 || parts[1] == "" || parts[2] == "" {
		return 0, "", false
	}
	n, err := strconv.ParseInt(parts[0], 10, 32)
	return int(n), parts[1], err == nil && n > 1
}

func processAlive(pid int) bool {
	err := syscall.Kill(pid, 0)
	return err == nil || errors.Is(err, syscall.EPERM)
}

// processStartTime is field 22 of /proc/<pid>/stat, in clock ticks since boot. It is empty where /proc cannot be read, and the
// check then goes by the pid alone.
func processStartTime(pid int) string {
	stat, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return ""
	}
	return startTimeIn(string(stat))
}

func startTimeIn(stat string) string {
	// The name of the program, field 2, can hold spaces and parentheses.
	fields := strings.Fields(stat[strings.LastIndexByte(stat, ')')+1:])
	if len(fields) < 20 {
		return ""
	}
	if _, err := strconv.ParseUint(fields[19], 10, 64); err != nil {
		return ""
	}
	return fields[19]
}
