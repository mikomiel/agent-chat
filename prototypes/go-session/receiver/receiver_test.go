package receiver

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeWorker is an in-process Worker: it has no process and so no Exited, as the Go worker will have none.
type fakeWorker struct {
	answer func(ctx context.Context, frame object) (any, error)
	closed bool
}

func (w *fakeWorker) Do(ctx context.Context, frame map[string]any) (any, error) {
	return w.answer(ctx, frame)
}
func (w *fakeWorker) Close(context.Context) error { w.closed = true; return nil }

type harness struct {
	t      *testing.T
	path   string
	dir    string
	config *Config
	mu     sync.Mutex
	joins  []object
	ops    []string
	// answer may replace the default answer; it returns nil to keep it. join counts from 1.
	answer func(ctx context.Context, join int, frame object) (any, error)
}

func (h *harness) log(op string) { h.mu.Lock(); h.ops = append(h.ops, op); h.mu.Unlock() }

func (h *harness) count(op string) (n int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, seen := range h.ops {
		if seen == op {
			n++
		}
	}
	return
}

func startHarness(t *testing.T, answer func(context.Context, int, object) (any, error)) *harness {
	dir := t.TempDir()
	if err := os.Chmod(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	h := &harness{t: t, dir: dir, answer: answer}
	h.config = &Config{Directory: dir, ServerOrigin: "https://chat.example", HostToken: "synthetic", Python: "/usr/bin/python3",
		ToolRoute: "cli", IdleReleaseSeconds: idleRelease, entries: object{}}
	h.path, _ = socketPath(dir, "session")
	r := newReceiver(h.config, "session", os.Getpid(), nil, func(*Config) (Worker, error) {
		join := 0
		return &fakeWorker{answer: func(ctx context.Context, frame object) (any, error) {
			op := str(frame["op"])
			h.log(op)
			if op == "join" {
				h.mu.Lock()
				h.joins = append(h.joins, frame)
				join = len(h.joins)
				h.mu.Unlock()
			}
			if value, err := h.answer(ctx, join, frame); value != nil || err != nil {
				return value, err
			}
			switch op {
			case "join":
				boot := str(frame["boot_id"])
				os.WriteFile(bindingFile(dir, boot), []byte("{}"), 0o600)
				return object{"session_id": "s", "instance_id": "i", "room_id": "r", "host": "synthetic-host", "harness": "claude",
					"instance_file": bindingFile(dir, boot), "capabilities": []any{"receipts-cancel"}}, nil
			case "status":
				return object{"muted": false}, nil
			case "pending":
				return object{"messages": []any{}}, nil
			}
			return object{}, nil
		}}, nil
	})
	r.exit = func() {}
	release, err := serve(h.path, r.handle)
	if err != nil {
		t.Fatal(err)
	}
	r.release = release
	go r.start()
	t.Cleanup(func() { h.call(object{"op": "end"}) })
	return h
}

func (h *harness) call(request object) object {
	h.t.Helper()
	link, err := dial(h.path, 1000)
	if err != nil {
		h.t.Fatal(err)
	}
	defer link.close()
	link.send(request)
	reply := link.next(9000)
	if reply["ack"] == true {
		link.send(object{"op": "done", "outcome": "written"})
	}
	return reply
}

func (h *harness) until(what string, done func() bool) {
	h.t.Helper()
	for range 1500 {
		if done() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	h.t.Fatal("timed out waiting for " + what)
}

var turn = object{"op": "turn", "permission_mode": "default", "patience_ms": 6000}

func TestLostLeaseRejoinsAndAnnouncesTheNewBinding(t *testing.T) {
	h := startHarness(t, func(_ context.Context, join int, frame object) (any, error) {
		if join == 1 && frame["op"] == "pending" {
			return object{"refused": "STALE_INSTANCE"}, nil
		}
		return nil, nil
	})
	first := str(h.call(object{"op": "start", "wait_ms": 5000})["context"])
	if reply := h.call(turn); reply["context"] != nil {
		t.Fatalf("the turn that lost the lease announced %v", reply)
	}
	h.until("the rejoin", func() bool { return h.count("join") == 2 && h.count("heartbeat") >= 3 })
	second := str(h.call(turn)["context"])
	if !strings.Contains(second, str(h.joins[1]["boot_id"])) || h.joins[0]["boot_id"] == h.joins[1]["boot_id"] {
		t.Fatalf("the new binding was not announced\nfirst %s\nsecond %s", first, second)
	}
	if _, err := os.Stat(bindingFile(h.dir, str(h.joins[0]["boot_id"]))); !os.IsNotExist(err) {
		t.Fatal("the old binding file stays")
	}
}

func TestUncertainJoinKeepsItsBootID(t *testing.T) {
	h := startHarness(t, func(_ context.Context, join int, frame object) (any, error) {
		if join == 1 && frame["op"] == "join" {
			os.WriteFile(filepath.Join(str(frame["directory"]), str(frame["boot_id"])+".json"), []byte("{}"), 0o600)
			return nil, &WorkerError{Code: "CHAT_WORKER_REFUSED", WorkerCode: "REQUEST_UNCERTAIN"}
		}
		return nil, nil
	})
	h.until("the second join", func() bool { return h.count("join") == 2 })
	if h.joins[0]["boot_id"] != h.joins[1]["boot_id"] {
		t.Fatal("the retry uses another boot id")
	}
}

func TestRefusedJoinTurnsChatOffAndSaysSoOnce(t *testing.T) {
	h := startHarness(t, func(_ context.Context, _ int, frame object) (any, error) {
		if frame["op"] == "join" {
			return nil, &WorkerError{Code: "CHAT_WORKER_REFUSED", WorkerCode: "UNAUTHENTICATED"}
		}
		return nil, nil
	})
	reply := h.call(object{"op": "start", "wait_ms": 5000})
	if reply["message"] != "Agent Chat stopped (join:CHAT_WORKER_REFUSED:UNAUTHENTICATED); the Claude Code session is unchanged." {
		t.Fatalf("got %v", reply)
	}
	if reply = h.call(turn); reply["disabled"] != true || reply["message"] != nil {
		t.Fatalf("got %v", reply)
	}
}

func TestADeliveryEndsAReceiptsPollInFlight(t *testing.T) {
	h := startHarness(t, func(ctx context.Context, _ int, frame object) (any, error) {
		if frame["op"] == "receipts" {
			select {
			case <-ctx.Done():
				return object{"refused": "CLI_INTERRUPTED"}, nil
			case <-time.After(8 * time.Second):
				return object{"receipts": []any{}, "muted": false}, nil
			}
		}
		return nil, nil
	})
	h.call(object{"op": "start", "wait_ms": 5000})
	time.Sleep(receiptsPollMS*time.Millisecond + 100*time.Millisecond)
	h.call(turn)
	h.until("the poll", func() bool { return h.count("receipts") == 1 })
	pending, began := h.count("pending"), time.Now()
	h.call(turn)
	if took := time.Since(began); took > time.Second || h.count("pending") != pending+1 {
		t.Fatalf("the hook took %v and made %d pending requests", took, h.count("pending")-pending)
	}
}
