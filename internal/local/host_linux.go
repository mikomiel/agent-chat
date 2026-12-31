package local

import (
	"errors"
	"math"
	"os"
	"strconv"
	"strings"
	"syscall"
)

// SinceMS reads the clock that os.uptime reads in Node. It counts time in suspend, which Go's monotonic clock does not.
// The hook and the receiver compare values of it, so both must read the same source.
func SinceMS() (float64, error) {
	raw, err := os.ReadFile("/proc/uptime")
	if err != nil {
		return 0, err
	}
	uptime, _, found := strings.Cut(string(raw), " ")
	if !found {
		return 0, errors.New("/proc/uptime has an unknown form")
	}
	seconds, err := strconv.ParseFloat(uptime, 64)
	if err != nil || math.IsNaN(seconds) || math.IsInf(seconds, 0) || seconds < 0 {
		return 0, errors.New("/proc/uptime has an invalid value")
	}
	return seconds * 1000, nil
}

// ForbidDump stops every core dump of this process. A limit of 0 is not enough: Linux ignores the limit when
// kernel.core_pattern sends the dump to a program, as Ubuntu does.
func ForbidDump() error {
	if _, _, errno := syscall.RawSyscall(syscall.SYS_PRCTL, syscall.PR_SET_DUMPABLE, 0, 0); errno != 0 {
		return errno
	}
	return nil
}

// RunsPrograms reports that the file system of a directory permits to run a program from it.
func RunsPrograms(directory string) bool {
	var stat syscall.Statfs_t
	return syscall.Statfs(directory, &stat) == nil && stat.Flags&syscall.MS_NOEXEC == 0 // statfs uses the bits of mount
}

// changeTime is when the file or its metadata last changed, in nanoseconds.
func changeTime(stat *syscall.Stat_t) int64 { return stat.Ctim.Nano() }
