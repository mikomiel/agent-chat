package wait

import (
	"errors"
	"os"
	"strconv"
	"strings"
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
