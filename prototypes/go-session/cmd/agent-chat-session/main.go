// agent-chat-session is a prototype: one Go binary in place of the Node receiver, its Python worker and the Node "wait"
// hook.
//
//	agent-chat-session receiver <native-session-id> <owner-pid>
//	agent-chat-session wait < hook-payload.json
//
// AGENT_CHAT_PROTOTYPE_WORKER=process starts the "python" of the config as a child worker, as the Node receiver does.
package main

import (
	"os"

	"github.com/mikomiel/agent-chat/prototypes/go-session/receiver"
)

// workerMode is used when the variable is not set. A build for the end-to-end tests of the Claude Code package sets it
// with -ldflags "-X main.workerMode=process": they also check that the receiver gets no other variable.
var workerMode string

func main() {
	if len(os.Args) < 2 {
		os.Exit(1)
	}
	switch os.Args[1] {
	case "receiver":
		if mode, ok := os.LookupEnv("AGENT_CHAT_PROTOTYPE_WORKER"); ok {
			workerMode = mode
		}
		factory := receiver.InProcess
		if workerMode == "process" {
			factory = receiver.StartChild
		}
		os.Exit(receiver.RunReceiver(os.Args[2:], factory))
	case "wait":
		os.Exit(receiver.RunWait(os.Stdin, os.Stderr))
	}
	os.Exit(1)
}
