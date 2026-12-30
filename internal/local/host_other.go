//go:build !linux

package local

import "errors"

// SinceMS has no reader on this system yet. A receiver without this clock hands nothing over.
func SinceMS() (float64, error) { return 0, errors.New("no suspend-aware clock on this system") }
