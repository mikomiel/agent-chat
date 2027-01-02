// sessionyard-session runs the processes of one SessionYard session. `worker` answers the frames of one package
// on stdin. `receiver` does what `node scripts/receiver.js` does in the Claude Code package, with the worker in the same
// process, and `antigravity-receiver` does it for the Antigravity package. `idle` does what that package's scripts/wait.js does.
package main

import (
	"fmt"
	"math"
	"os"
	"strconv"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
	"github.com/mikomiel/sessionyard/internal/receiver"
	"github.com/mikomiel/sessionyard/internal/worker"
)

func main() {
	command, arguments := "", []string(nil)
	if len(os.Args) > 1 {
		command, arguments = os.Args[1], os.Args[2:]
	}
	expected, known := map[string]int{"probe": 0, "worker": 0, "receiver": 2, "antigravity-receiver": 2, "idle": 1}[command]
	idleArgs := command == "idle" && (len(arguments) == 1 || len(arguments) == 2)
	if !known || (!idleArgs && len(arguments) != expected) {
		fmt.Fprintln(os.Stderr, "usage: sessionyard-session probe | worker | receiver <native session id> <owner pid> | antigravity-receiver <native session id> <owner pid> | idle <wake socket> [max disconnected seconds]")
		os.Exit(2)
	}
	if command == "idle" { // it runs in the sandbox of the model, holds no credential and opens no file
		maxDisconnected := time.Duration(0)
		if len(arguments) == 2 {
			n, err := strconv.ParseUint(arguments[1], 10, 64)
			if err != nil || n > uint64(math.MaxInt64/int64(time.Second)) {
				fmt.Fprintln(os.Stderr, "usage: sessionyard-session idle <wake socket> [max disconnected seconds]")
				os.Exit(2)
			}
			maxDisconnected = time.Duration(n) * time.Second
		}
		os.Exit(idle(arguments[0], maxDisconnected))
	}
	if err := local.ForbidDump(); err != nil { // before a credential is read
		os.Exit(1)
	}
	if command == "probe" {
		if _, err := os.Stdout.WriteString("sessionyard-session\n"); err != nil {
			os.Exit(1)
		}
		return
	}
	if err := silenceCrash(); err != nil {
		os.Exit(1)
	}
	if command == "worker" {
		os.Exit(worker.Run())
	}
	pkg := local.ClaudeCode
	if command == "antigravity-receiver" {
		pkg = local.Antigravity
	}
	if err := receiver.Run(pkg, arguments); err != nil { // nobody reads why, as with the Node receiver
		os.Exit(1)
	}
}

// silenceCrash gives the runtime /dev/null as stderr. The trace of a crash could show a credential to the parent. The
// exit code of a crash stays 2, which no command uses after this point.
func silenceCrash() error {
	null, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		return err
	}
	defer null.Close() // only its copy is used
	return replace(int(null.Fd()), 2)
}
