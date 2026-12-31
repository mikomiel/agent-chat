package local

import (
	"errors"
	"syscall"
)

// SinceMS has no reader on this system yet. The native receiver refuses to run without this clock.
func SinceMS() (float64, error) { return 0, errors.New("no suspend-aware clock on this system") }

// ForbidDump stops every core dump of this process. This system writes a dump itself and keeps to the limit.
func ForbidDump() error { return syscall.Setrlimit(syscall.RLIMIT_CORE, &syscall.Rlimit{}) }
