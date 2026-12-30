// agent-chat-session runs the processes of one Agent Chat session. `worker` does what `python -I -m
// agent_chat.instance_worker` does. `receiver` does what `node scripts/receiver.js` does in the Claude Code package, with the
// worker in the same process.
package main

import (
	"fmt"
	"os"
	"syscall"

	"github.com/mikomiel/agent-chat/internal/local"
	"github.com/mikomiel/agent-chat/internal/receiver"
	"github.com/mikomiel/agent-chat/internal/worker"
)

func main() {
	command, arguments := "", []string(nil)
	if len(os.Args) > 1 {
		command, arguments = os.Args[1], os.Args[2:]
	}
	expected, known := map[string]int{"probe": 0, "worker": 0, "receiver": 2}[command]
	if !known || len(arguments) != expected {
		fmt.Fprintln(os.Stderr, "usage: agent-chat-session probe | worker | receiver <native session id> <owner pid>")
		os.Exit(2)
	}
	if err := local.ForbidDump(); err != nil { // before a credential is read
		os.Exit(1)
	}
	if command == "probe" {
		if _, err := os.Stdout.WriteString("agent-chat-session\n"); err != nil {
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
	if err := receiver.Run(arguments); err != nil { // nobody reads why, as with the Node receiver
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
	return syscall.Dup3(int(null.Fd()), 2, 0)
}
