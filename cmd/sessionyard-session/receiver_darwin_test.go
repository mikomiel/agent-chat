package main

import (
	"fmt"
	"os"
	"testing"
	"time"
)

// The config is good and the server answers, so only the missing clock can end this process, and at once.
func TestReceiverRefusesThisSystem(t *testing.T) {
	c := startChat(t)
	h := newHome(t, c)
	command, stdout, stderr := program(t, nil, "receiver", native, fmt.Sprint(os.Getpid()))
	command.Env = append(command.Env, "AGENT_CHAT_CLAUDE_CONFIG="+h.config)
	if err := command.Start(); err != nil {
		t.Fatal(err)
	}
	defer time.AfterFunc(soon, func() { command.Process.Kill() }).Stop()
	if err := command.Wait(); exitCode(err) != 1 || stdout.Len()+stderr.Len() != 0 {
		t.Errorf("%v, stdout %q, stderr %q", err, stdout, stderr)
	}
	if events := c.events(); len(events) != 0 {
		t.Errorf("the server has %q", events)
	}
	h.wantNames()
}
