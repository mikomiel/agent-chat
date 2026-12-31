package receiver

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
	"uuid"

	core "github.com/mikomiel/sessionyard/internal/worker"
)

// This file is the recovery after a kill, which the Node receiver does not need: its worker is another process, and ends the
// instance when its parent dies.
//
// Each receiver names itself and its newest join in a pointer file next to the socket: "<pid> <start time> <boot id>". The
// receiver that follows a killed one finds the binding record of the old instance by it, and ends that instance before its own
// join. Otherwise the server refuses the join until the lease of the old instance is over.

const (
	pointerWait  = 2 * time.Second // for the bind lock, which others hold only to bind or to close
	pointerPause = 10 * time.Millisecond
)

var (
	pointerLine = regexp.MustCompile(`^[1-9][0-9]{0,9} (?:[0-9]{1,20}|-) ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\n$`)

	errReleased = errors.New("the receiver has given its socket up")
)

func pointerPath(socket string) string { return strings.TrimSuffix(socket, ".sock") + ".boot" }

// pointer is the file of this process.
type pointer struct {
	path, lock string

	mu       sync.Mutex
	line     string // the newest that this process wrote
	released bool
}

// write names the next join. It holds the bind lock, so it never writes over the pointer of a successor: that one binds under
// the same lock, and only after release, or when the socket path of this process went.
func (p *pointer) write(ctx context.Context, bootID string) error {
	start := processStartTime(os.Getpid())
	if start == "" {
		start = "-"
	}
	line := fmt.Sprintf("%d %s %s\n", os.Getpid(), start, bootID)
	ctx, cancel := context.WithTimeout(ctx, pointerWait)
	defer cancel()
	for {
		err := p.replace(line)
		if !errors.Is(err, errReceiverRunning) {
			return err
		}
		select {
		case <-ctx.Done():
			return err
		case <-time.After(pointerPause):
		}
	}
}

func (p *pointer) replace(line string) error {
	p.mu.Lock() // so that release never meets the lock of its own process
	defer p.mu.Unlock()
	if p.released {
		return errReleased
	}
	if err := takeBindLock(p.lock); err != nil {
		return err
	}
	defer os.Remove(p.lock)
	temporary := p.path + "." + uuid.NewV4().String()
	defer os.Remove(temporary)
	if err := os.WriteFile(temporary, []byte(line), 0o600); err != nil {
		return err
	}
	if err := os.Rename(temporary, p.path); err != nil {
		return err
	}
	p.line = line
	return nil
}

// release closes the listener, and removes the pointer before the path of the socket goes. A pointer of a successor stays, and
// this process writes none any more.
func (p *pointer) release(l *listener) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.released = true
	l.close(func() {
		if line, err := readPointer(p.path); err == nil && line == p.line {
			os.Remove(p.path)
		}
	})
}

// readPointer refuses a file that another user can have made or changed.
func readPointer(path string) (string, error) {
	return readLine(path, func(info fs.FileInfo) bool {
		stat, ok := info.Sys().(*syscall.Stat_t)
		return ok && info.Mode() == 0o600 && int(stat.Uid) == os.Geteuid() && stat.Nlink == 1
	})
}

// takeover ends the instance of the process that had the session before. Use it only after the socket is won, and from one
// goroutine at a time.
type takeover struct {
	pointer, directory, sessionID string

	sought bool         // the pointer is read once
	holder string       // its line
	orphan *core.Orphan // nil: there is nothing to end
	ended  bool         // the server confirmed it
}

// end is a step before each join, until one succeeds. It acts only when the exact process of the pointer is gone, because a
// live process can lose its socket path. A failure ends nothing: the join is still tried, and the next join comes here again.
// That also holds for UNAUTHENTICATED, because the registration of the old process can still commit.
func (t *takeover) end(ctx context.Context) {
	if !t.sought {
		t.sought = true
		t.seek()
	}
	if t.orphan == nil || t.ended || !holderGone(t.holder) {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, lastEnd)
	defer cancel()
	t.ended = t.orphan.End(ctx) == nil
}

// seek finds the old instance. Without a pointer and a record that can be trusted there is none, and its lease ends it.
func (t *takeover) seek() {
	line, err := readPointer(t.pointer)
	if err != nil {
		return
	}
	found := pointerLine.FindStringSubmatch(line)
	if found == nil {
		return
	}
	orphan, err := core.FindOrphan(t.directory, found[1], t.sessionID)
	if err != nil {
		return
	}
	t.holder, t.orphan = line, orphan
}

// finish is a step after each join. Only now the old token is of no more use. A rejoin takes nothing over: two live processes
// could otherwise end each other's instances in turn.
func (t *takeover) finish() {
	if t.orphan != nil && holderGone(t.holder) {
		t.orphan.Discard()
	}
	t.orphan = nil
}
