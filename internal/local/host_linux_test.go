package local

import (
	"math"
	"syscall"
	"testing"
)

func TestSinceIsHostUptime(t *testing.T) {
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
