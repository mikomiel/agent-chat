// agent-chat-session runs the processes of one Agent Chat session. `worker` does what `python -I -m
// agent_chat.instance_worker` does.
package main

import (
	"fmt"
	"os"
	"syscall"

	"github.com/mikomiel/agent-chat/internal/local"
	"github.com/mikomiel/agent-chat/internal/worker"
)

func main() {
	command := ""
	if len(os.Args) == 2 {
		command = os.Args[1]
	}
	if command != "probe" && command != "worker" {
		fmt.Fprintln(os.Stderr, "usage: agent-chat-session probe | worker")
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
	os.Exit(worker.Run())
}

// silenceCrash gives the runtime /dev/null as stderr. The trace of a crash could show a credential to the parent. The
// exit code of a crash stays 2, which the worker does not use.
func silenceCrash() error {
	null, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0)
	if err != nil {
		return err
	}
	defer null.Close() // only its copy is used
	return syscall.Dup3(int(null.Fd()), 2, 0)
}
