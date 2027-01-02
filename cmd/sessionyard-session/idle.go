package main

import (
	"net"
	"os"
	"path/filepath"
	"runtime"
	"time"
)

// This file is integrations/antigravity/scripts/wait.js: the waiter that the model runs in the background, inside the terminal
// sandbox. Its end starts a turn. It reads no config, no credential and no variable of the product.

const (
	idleRetry   = time.Second // below reconnectTime of the receiver
	wakeWord    = "\"wake\"\n"
	wokenText   = "SessionYard: a message is waiting. The native adapter adds it to this turn. If this turn shows no SessionYard message, end your turn.\n"
	expiredText = "SessionYard: idle waiter expired after continuous disconnect. Do not start the waiter again until asked.\n"
)

// idle returns only after a wake, or after maxDisconnected of continuous disconnect when that is above zero. An end without a
// message would start a turn for nothing, so everything else is tried again without a limit and without a text.
func idle(socket string, maxDisconnected time.Duration) int {
	runtime.GOMAXPROCS(1) // it only waits
	disconnectedSince := time.Now()
	for {
		connected, woke := woken(socket)
		if woke {
			if _, err := os.Stdout.WriteString(wokenText); err != nil {
				return 1
			}
			return 0
		}
		if connected {
			disconnectedSince = time.Now()
		} else if maxDisconnected > 0 && time.Since(disconnectedSince) >= maxDisconnected {
			expire(socket)
			if _, err := os.Stdout.WriteString(expiredText); err != nil {
				return 1
			}
			return 0
		}
		pause := idleRetry
		if maxDisconnected > 0 {
			if remaining := maxDisconnected - time.Since(disconnectedSince); remaining < pause {
				pause = max(remaining, 0)
			}
		}
		if pause > 0 {
			time.Sleep(pause)
		}
	}
}

// expire writes the empty private marker that a receiver consumes. It uses a fresh private file renamed over the marker, so a
// planted hard link or FIFO can neither be truncated nor block the waiter. Its failure is ignored: the waiter still ends.
func expire(socket string) {
	path := socket + ".expired"
	file, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".*")
	if err != nil {
		return
	}
	temporary := file.Name()
	if err := file.Close(); err != nil {
		os.Remove(temporary)
		return
	}
	if err := os.Rename(temporary, path); err != nil {
		os.Remove(temporary)
	}
}

// woken holds one connection until its end, and reports whether the connection succeeded and whether the wake word came.
func woken(socket string) (connected, woke bool) {
	conn, err := net.Dial("unix", socket)
	if err != nil {
		return false, false
	}
	defer conn.Close()
	if _, err := conn.Write([]byte("{}\n")); err != nil {
		return true, false
	}
	received, part := "", make([]byte, 64)
	for {
		n, err := conn.Read(part)
		if len(received) <= len(wakeWord) { // more is not the wake word, whatever follows
			received += string(part[:n])
		}
		if received == wakeWord {
			return true, true
		}
		if err != nil {
			return true, false
		}
	}
}
