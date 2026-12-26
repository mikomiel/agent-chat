package wait

import (
	"errors"
	"os"
	"strconv"
	"strings"
	"syscall"
)

// sinceMS reads the clock that os.uptime reads in Node. It counts time in suspend, which Go's monotonic clock does not.
// The hook and the receiver compare values of it, so both must read the same source.
func sinceMS() (float64, error) {
	raw, err := os.ReadFile("/proc/uptime")
	if err != nil {
		return 0, err
	}
	uptime, _, found := strings.Cut(string(raw), " ")
	if !found {
		return 0, errors.New("/proc/uptime has an unknown form")
	}
	seconds, err := strconv.ParseFloat(uptime, 64)
	return seconds * 1000, err
}

// forbidDump stops every core dump of this process. A limit of 0 is not enough: Linux ignores the limit when
// kernel.core_pattern sends the dump to a program, as Ubuntu does.
func forbidDump() error {
	if _, _, errno := syscall.RawSyscall(syscall.SYS_PRCTL, syscall.PR_SET_DUMPABLE, 0, 0); errno != 0 {
		return errno
	}
	return nil
}
