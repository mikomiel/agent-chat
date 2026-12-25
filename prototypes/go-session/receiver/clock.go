package receiver

import (
	"math"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

// All times are milliseconds as float64, as in the JavaScript.

var processStart = time.Now()

func nowMS() float64  { return float64(time.Now().UnixMicro()) / 1e3 }
func monoMS() float64 { return float64(time.Since(processStart)) / 1e6 }

// sinceMS is the clock that counts a suspend. It crosses the socket (`started_at`, `write_by`), so it must be the clock
// that Node's os.uptime reads: /proc/uptime first, which a container file system can virtualize, then CLOCK_BOOTTIME.
func sinceMS() float64 {
	if raw, err := os.ReadFile("/proc/uptime"); err == nil {
		first, _, _ := strings.Cut(string(raw), " ")
		if seconds, err := strconv.ParseFloat(first, 64); err == nil {
			return seconds * 1000
		}
	}
	var ts syscall.Timespec
	const clockBoottime = 7
	if _, _, errno := syscall.Syscall(syscall.SYS_CLOCK_GETTIME, clockBoottime, uintptr(unsafe.Pointer(&ts)), 0); errno != 0 {
		return math.NaN()
	}
	return float64(ts.Sec) * 1000
}

// reservation counts what is left of a delivery reservation (lib/reservation.js). Create it before the claim is sent.
type reservation struct{ since0, mono0, ms, read float64 }

func startReservation() *reservation { return &reservation{since0: sinceMS(), mono0: monoMS()} }

func (r *reservation) left() float64 {
	r.read = sinceMS()
	used, monoUsed := r.read-r.since0, monoMS()-r.mono0
	if !(used >= 0) || monoUsed > used+1500 { // a clock that failed, ran back or stands still
		return math.Inf(-1)
	}
	margin := 10.0
	if math.Mod(r.since0, 1000) == 0 && math.Mod(r.read, 1000) == 0 {
		margin = 1000
	}
	return r.ms - used - margin
}

func ownerAlive(pid int) bool {
	if pid <= 1 {
		return false
	}
	err := syscall.Kill(pid, 0)
	return err == nil || err == syscall.EPERM
}

// processStartTime is field 22 of /proc/<pid>/stat, or "" when it cannot be read.
func processStartTime(pid int) string {
	raw, err := os.ReadFile("/proc/" + strconv.Itoa(pid) + "/stat")
	if pid <= 1 || err != nil {
		return ""
	}
	fields := strings.Fields(string(raw[strings.LastIndexByte(string(raw), ')')+1:]))
	if len(fields) < 20 {
		return ""
	}
	return fields[19]
}
