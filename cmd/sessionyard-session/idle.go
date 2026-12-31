package main

import (
	"net"
	"os"
	"runtime"
	"time"
)

// This file is integrations/antigravity/scripts/wait.js: the waiter that the model runs in the background, inside the terminal
// sandbox. Its end starts a turn. It reads no config, no credential and no variable of the product.

const (
	idleRetry = time.Second // below reconnectTime of the receiver
	wakeWord  = "\"wake\"\n"
	wokenText = "SessionYard: a message is waiting. The native adapter adds it to this turn. If this turn shows no SessionYard message, end your turn.\n"
)

// idle returns only after a wake. An end without a message would start a turn for nothing, so everything else is tried again
// without a limit and without a text.
func idle(socket string) int {
	runtime.GOMAXPROCS(1) // it only waits
	for !woken(socket) {
		time.Sleep(idleRetry)
	}
	if _, err := os.Stdout.WriteString(wokenText); err != nil {
		return 1
	}
	return 0
}

// woken holds one connection until its end, and reports whether the wake word came.
func woken(socket string) bool {
	conn, err := net.Dial("unix", socket)
	if err != nil {
		return false
	}
	defer conn.Close()
	if _, err := conn.Write([]byte("{}\n")); err != nil {
		return false
	}
	received, part := "", make([]byte, 64)
	for {
		n, err := conn.Read(part)
		if len(received) <= len(wakeWord) { // more is not the wake word, whatever follows
			received += string(part[:n])
		}
		if received == wakeWord {
			return true
		}
		if err != nil {
			return false
		}
	}
}
