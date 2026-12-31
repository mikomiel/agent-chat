//go:build linux

// sessionyard-wait does what `node scripts/hook.js wait` does in the Claude Code package, with a fraction of its memory.
package main

import (
	"os"

	"github.com/mikomiel/sessionyard/internal/local"
	"github.com/mikomiel/sessionyard/internal/wait"
)

func main() {
	// A launcher asks this before it uses exec, because a shell cannot go on after a failed exec.
	if len(os.Args) == 2 && os.Args[1] == "probe" {
		if err := local.ForbidDump(); err != nil {
			os.Exit(1)
		}
		if _, err := os.Stdout.WriteString("sessionyard-wait\n"); err != nil {
			os.Exit(1)
		}
		return
	}
	os.Exit(wait.Run())
}
