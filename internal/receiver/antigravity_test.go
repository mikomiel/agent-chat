package receiver

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// The tests in this file are the cases of integrations/antigravity/test/receiver.test.js and latch.test.js that need no waiter,
// and in which the receiver of Claude Code does something else.

const (
	agyTurn   = `{"op":"turn","plan":false,"patience_ms":6000,"owner_pid":4242,"setup_hash":"own"}`
	agyPlan   = `{"op":"turn","plan":true,"patience_ms":6000,"owner_pid":4242,"setup_hash":"own"}`
	agyStop   = `{"op":"stop","stopped":false,"owner_pid":4242,"setup_hash":"own"}`
	agyCancel = `{"op":"stop","stopped":true,"owner_pid":4242,"setup_hash":"own"}`
)

// from replaces the process of a request, and changed its setup.
func from(pid int, request string) string {
	return strings.Replace(request, "4242", fmt.Sprint(pid), 1)
}

func changed(request string) string { return strings.Replace(request, `"own"`, `"other"`, 1) }

// agyTest gives the test a receiver of Antigravity whose latch record can be written.
func agyTest(t *testing.T, name string, change func(*settings), prepare func(*rig), test func(t *testing.T, r *rig)) {
	t.Helper()
	deliveryTest(t, name, func(t *testing.T) {
		r := newRig(t, func(s *settings) {
			s.pkg = local.Antigravity
			if change != nil {
				change(s)
			}
		}, prepare)
		r.latches(true)
		test(t, r)
	})
}

func (r *rig) latches(works bool) {
	r.locked(func() {
		r.host.latch = func(pid int, start string) bool {
			r.note(fmt.Sprintf("latch:%d:%s", pid, start))
			return works
		}
	})
}

// greet shows the binding with the first turn.
func (r *rig) greet() string {
	r.t.Helper()
	text := r.op(agyTurn).binding(0)
	r.forget()
	return text
}

func (r *rig) dies(pid int) { r.set(func() { r.dead[pid] = true }) }

func TestAntigravityStates(t *testing.T) {
	agyTest(t, "each hook", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		for _, c := range []struct {
			request, reply string
			want           heartbeatState
		}{
			{agyStop, ok, heartbeatState{NativeState: nativeIdle}},
			{agyPlan, silent, heartbeatState{NativeState: nativeUnknown, PlanMode: true}},
			{agyStop, ok, heartbeatState{NativeState: nativeUnknown, PlanMode: true}}, // it stays until a turn says otherwise
			{agyTurn, silent, heartbeatState{NativeState: nativeBusy}},
			{agyCancel, ok, heartbeatState{NativeState: nativeUnknown, Stopped: true}},
			{agyStop, ok, heartbeatState{NativeState: nativeUnknown, Stopped: true}},
			{agyTurn, silent, heartbeatState{NativeState: nativeBusy}},
		} {
			r.wantReply(c.request, c.reply)
			if got := r.lastBeat(); got != c.want {
				t.Errorf("after %s it reports %+v", c.request, got)
			}
		}
	})
	agyTest(t, "other operations", nil, nil, func(t *testing.T, r *rig) {
		for _, op := range []string{"start", "end", "wait", "title", ""} {
			r.wantReply(`{"op":"`+op+`","owner_pid":4242}`, `{"error":"bad_op"}`)
		}
		r.want(1, 0)
		r.locked(func() { r.shutdown(nil) })
		r.wantReply(`{"op":"end"}`, disabled)
	})
}

func TestAntigravityFirstTurn(t *testing.T) {
	var open chan struct{} // of the bubble
	agyTest(t, "it waits for the join and claims nothing", nil, func(r *rig) {
		open = make(chan struct{})
		r.joinGate = func(int) <-chan struct{} { return open }
		r.queued = msgs(1)
	}, func(t *testing.T, r *rig) {
		h := r.dial(with(agyTurn, `"wait_ms":6000`), "written")
		r.advance(time.Second)
		h.want()
		close(open)
		synctest.Wait()
		h.binding(0)
		r.wantSent("pending", 0)
		r.op(agyTurn).notice(msg(1))
	})
}

func TestAntigravityHasNoReceipts(t *testing.T) {
	for _, route := range allRoutes {
		agyTest(t, route, onRoute(route, false), func(r *rig) {
			r.rows = rowsOf(1, 2)
			r.change = func(joined joinedSession) joinedSession {
				joined.Harness, joined.Capabilities = "antigravity", []string{receiptsCancel}
				return joined
			}
		}, func(t *testing.T, r *rig) {
			if text := r.greet(); strings.Contains(text, routes[route].receipts) || !strings.Contains(text, `"harness":"antigravity"`) {
				t.Errorf("the binding is %q", text)
			}
			for range 5 {
				r.advance(receiptsPoll)
				r.wantReply(agyTurn, silent)
			}
			r.wantSent("receipts", 0)
		})
	}
}

func TestAntigravityDelivery(t *testing.T) {
	// deliver starts a turn, holds its status request for a time and does something meanwhile.
	deliver := func(r *rig, reservationMS float64, held time.Duration, outcome string, meanwhile func()) *hook {
		r.greet()
		r.queue(msg(1))
		r.answer("claim", func(fields object) string { return r.grant(reservationMS, fields) })
		release := r.holds("status")
		h := r.dial(agyTurn, outcome)
		if meanwhile != nil {
			meanwhile()
		}
		r.advance(held)
		release()
		return h
	}
	agyTest(t, "a hook without time for its write", nil, nil, func(t *testing.T, r *rig) {
		deliver(r, 30_000, 5500*time.Millisecond, "written", nil).want(silent)
		r.wantSettled(unwritten)
		r.op(agyTurn).notice(msg(1)) // the batch is offered again
	})
	agyTest(t, "a hook with just enough time", nil, nil, func(t *testing.T, r *rig) {
		deliver(r, 30_000, 5499*time.Millisecond, "written", nil).notice(msg(1))
		r.wantSettled(handed)
	})
	agyTest(t, "a reservation without time for the write", nil, nil, func(t *testing.T, r *rig) {
		deliver(r, 3000, 2600*time.Millisecond, "written", nil).want(silent)
		r.wantSettled(notCertain)
	})
	agyTest(t, "the state is looked at before that reservation", nil, nil, func(t *testing.T, r *rig) {
		deliver(r, 3000, 2600*time.Millisecond, "written", func() { r.dial(agyStop, "") }).want(silent)
		r.wantSettled(`{"outcome":"deferred","reason":"unknown"}`)
	})
	agyTest(t, "the receipt is waited for only while the hook waits", nil, nil, func(t *testing.T, r *rig) {
		h := deliver(r, 30_000, 4*time.Second, "", nil)
		_, reply := h.reply(h.sent()[0])
		if left := reply.WriteBy - r.host.since(); left != 2000 {
			t.Errorf("the hook may write for %v ms", left)
		}
		r.advance(2*time.Second - 1)
		r.wantSent("settle", 0)
		r.advance(1)
		r.wantSettled(notCertain)
	})
	agyTest(t, "a step of the wall clock", nil, nil, func(t *testing.T, r *rig) {
		deliver(r, 30_000, time.Second, "written", func() { r.set(func() { r.skew = time.Hour }) }).notice(msg(1))
		r.wantSettled(handed)
	})
	agyTest(t, "a second turn does not wait for a request that runs", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		r.queue(msg(1))
		release := r.holds("claim")
		r.dial(agyTurn, "written")
		r.dial(agyPlan, "").want(silent) // its report waits behind the claim
		release()
	})
	agyTest(t, "a settlement that fails", nil, nil, func(t *testing.T, r *rig) {
		r.queue(msg(1))
		r.answer("settle", func(object) string { return "error CHAT_PROTOCOL_INVALID" })
		r.op(agyTurn).notice(msg(1)) // and no second reply
		r.wantReply(agyTurn, disabled)
	})
}

func TestAntigravityOwner(t *testing.T) {
	agyTest(t, "a turn moves the watch when the owner is gone", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		r.wantReply(from(4243, agyTurn), silent)
		r.wantReply(from(4243, agyStop), ok)
		if beats := r.beats(); len(beats) != 0 {
			t.Errorf("a process that is not followed changed the state: %+v", beats)
		}
		r.dies(4242)
		r.wantReply(from(4243, agyTurn), silent)
		r.advance(ownerEvery)
		r.wantEnded(false)
		r.dies(4243)
		r.advance(ownerEvery)
		r.wantEnded(true)
	})
	agyTest(t, "a stop of another process counts when the owner is gone", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		r.dies(4242)
		r.wantReply(from(4243, agyStop), ok)
		if got := r.lastBeat(); got.NativeState != nativeIdle {
			t.Errorf("it reports %+v", got)
		}
	})
	agyTest(t, "a delivery that runs ends first", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		r.queue(msg(1))
		release := r.holds("claim")
		r.dial(agyTurn, "written")
		r.dies(4242)
		r.advance(ownerEvery)
		r.wantEnded(false)
		release()
		r.advance(ownerEvery)
		r.wantEnded(true)
	})
}

func TestAntigravityExpiredMarkerSuppressesStop(t *testing.T) {
	wakeTest(t, "a retired waiter suppresses one Stop and a later turn arms again", nil, nil, func(t *testing.T, r *rig) {
		socket := filepath.Join(t.TempDir(), "w") + ".sock"
		marker := socket + ".expired"
		write(t, marker, "")
		r.locked(func() { r.wake.place = &wakePlace{listener: &listener{path: socket}} })
		r.advance(reconnectTime)
		r.wantReply(agyStop, ok)
		if _, err := os.Lstat(marker); !os.IsNotExist(err) {
			t.Errorf("the marker stays: %v", err)
		}
		r.op(agyTurn)
		r.wantReply(agyStop, armed)
	})
}

func TestAntigravitySetup(t *testing.T) {
	agyTest(t, "the owner has another one", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		r.queue(msg(1))
		r.wantReply(changed(from(4243, agyTurn)), silent)
		r.wantReply(changed(from(4243, agyStop)), silent)
		r.want(1, 0)
		release := r.holds("claim")
		h := r.dial(agyTurn, "written")
		r.wantReply(changed(agyTurn), silent)
		release()
		h.notice(msg(1))
		r.want(1, 0)
		r.wantReply(changed(agyTurn), retired)
		r.want(1, 1)
		r.wantEnded(true)
		r.wantReply(changed(agyTurn), disabled)
	})
	agyTest(t, "a new process has another one, and the owner is gone", nil, nil, func(t *testing.T, r *rig) {
		r.greet()
		r.dies(4242)
		r.wantReply(changed(from(4243, agyTurn)), retired)
		r.wantEnded(true)
	})
	agyTest(t, "chat is off only for one process", nil, func(r *rig) {
		r.joinErrs = []error{refusedJoin("UNAUTHENTICATED")}
	}, func(t *testing.T, r *rig) {
		r.wantReply(agyTurn, disabled)
		r.wantReply(from(4243, agyTurn), disabled)
		r.dies(4242)
		r.wantReply(from(4243, agyTurn), retired)
		r.wantEnded(true)
	})
}

func TestAntigravityIdleRelease(t *testing.T) {
	minute := func(s *settings) { s.idleRelease = time.Minute }
	refused := func(codes ...string) func(*rig) { // the last one goes on
		return func(r *rig) {
			for n := range 40 {
				r.joinErrs = append(r.joinErrs, refusedJoin(codes[min(n, len(codes)-1)]))
			}
		}
	}
	for _, c := range []struct {
		name    string
		change  func(*settings)
		prepare func(*rig)
		ends    bool
	}{
		{"with a join", minute, nil, true},
		{"never", func(s *settings) { s.idleRelease = 0 }, nil, false},
		{"no free place", minute, refused("INSTANCE_LIMIT"), true},
		{"a join that can have registered", minute, refused("BINDING_CONFLICT"), false},
		{"and no free place after it", minute, refused("BINDING_CONFLICT", "INSTANCE_LIMIT"), false},
		{"its instance ended", minute, refused("BINDING_CONFLICT", "STALE_INSTANCE"), true},
		{"a join that is open", minute, func(r *rig) {
			gate := make(chan struct{})
			r.joinGate = func(int) <-chan struct{} { return gate }
		}, false},
	} {
		agyTest(t, c.name, c.change, c.prepare, func(t *testing.T, r *rig) {
			r.advance(time.Minute - 1)
			r.wantEnded(false)
			r.advance(2 * time.Minute)
			r.wantEnded(c.ends)
		})
	}
}

// With a waiter, a read and a heartbeat can both be due at the check. The one that comes after it does not put the end off.
func TestAntigravityIdleReleaseBeforeQueuedHeartbeat(t *testing.T) {
	agyTest(t, "", func(s *settings) { s.idleRelease = 45 * time.Second }, nil, func(t *testing.T, r *rig) {
		gate := make(chan struct{})
		r.advance(50 * time.Second)
		r.set(func() { r.hold = gate })
		r.locked(func() {
			r.heartbeatTimer.stop() // the heartbeats are sent by hand, before and after the check
			r.exclusive(r.beat, false)
		})
		r.advance(ownerEvery - 1)
		r.locked(func() { r.exclusive(r.beat, false) })
		close(gate)
		synctest.Wait()
		r.wantEnded(true)
	})
}

func TestAntigravityStopIsUse(t *testing.T) {
	agyTest(t, "", func(s *settings) { s.idleRelease = time.Minute }, nil, func(t *testing.T, r *rig) {
		r.advance(50 * time.Second)
		r.wantReply(agyStop, ok)
		r.advance(50 * time.Second) // past the checks at 60 and 90 seconds
		r.wantEnded(false)
		r.advance(ownerEvery)
		r.wantEnded(true)
	})
}

// The check finds a heartbeat on its way, and does not leave the end to the next check.
func TestAntigravityIdleReleaseBehindHeartbeat(t *testing.T) {
	agyTest(t, "", func(s *settings) { s.idleRelease = 45 * time.Second }, nil, func(t *testing.T, r *rig) {
		gate := make(chan struct{})
		r.advance(50 * time.Second)
		r.set(func() { r.hold = gate })
		r.locked(func() {
			r.heartbeatTimer.stop() // it is due together with the check, in any order, so it is sent by hand
			r.exclusive(r.beat, false)
		})
		r.advance(ownerEvery - 1)
		r.wantEnded(false)
		close(gate)
		synctest.Wait()
		r.wantEnded(true)
	})
}

func TestAntigravityLatch(t *testing.T) {
	agyTest(t, "the receiver ends after the record", func(s *settings) { s.idleRelease = time.Minute }, func(r *rig) {
		r.joinErrs = []error{refusedJoin("UNAUTHENTICATED")}
		r.startedAt[4242] = "77"
	}, func(t *testing.T, r *rig) {
		r.latches(false)
		r.advance(3 * ownerEvery) // it stays past the idle time, and tries again
		r.wantEnded(false)
		r.latches(true)
		r.advance(ownerEvery)
		r.wantEnded(true)
		r.wantHistory("stop", "latch:4242:77", "latch:4242:77", "latch:4242:77", "latch:4242:77", "release")
	})
}

// The lock can go to the check between the failure and the end of the request or of the join that had it.
func TestAntigravityLatchWaits(t *testing.T) {
	for name, open := range map[string]func(r *receiver, change int){
		"a request": func(r *receiver, change int) { r.inflight += change },
		"a join":    func(r *receiver, change int) { r.connecting = change > 0 },
	} {
		agyTest(t, name, nil, func(r *rig) { r.joinErrs = []error{refusedJoin("UNAUTHENTICATED")} }, func(t *testing.T, r *rig) {
			r.locked(func() { open(r.receiver, 1) })
			r.advance(ownerEvery)
			r.wantHistory("stop")
			r.locked(func() { open(r.receiver, -1) })
			r.advance(ownerEvery)
			r.wantEnded(true)
		})
	}
}

func TestWriteLatch(t *testing.T) {
	directory := t.TempDir()
	socket := filepath.Join(directory, "antigravity-0123456789abcdef.sock")
	for _, c := range []struct {
		socket, start, identity string
		want                    bool
	}{
		{socket, "", "fedcba9876543210", false},
		{socket, "77", "", false},
		{filepath.Join(directory, "missing", "s.sock"), "77", "fedcba9876543210", false},
		{socket, "77", "fedcba9876543210", true},
		{socket, "77", "fedcba9876543210", true}, // it is there
	} {
		if got := writeLatch(c.socket, 4242, c.start, c.identity); got != c.want {
			t.Errorf("%+v: got %v", c, got)
		}
	}
	const name = "antigravity-0123456789abcdef-4242-77-fedcba9876543210.off"
	wantNames(t, directory, name)
	if info, err := os.Stat(filepath.Join(directory, name)); err != nil || info.Mode() != 0o600 || info.Size() != 0 {
		t.Errorf("the record is %v, %v", info, err)
	}
	latch := readShared(t, "../antigravity/lib/latch.js")
	if want := "`${base(socket)}-${pid}-${start}-${identity}.off`"; !strings.Contains(latch, want) {
		t.Errorf("latch.js has no %s", want)
	}
	if marker := find(t, latch, `const MARKER = /(.+)/`); !regexp.MustCompile(marker).MatchString(name) {
		t.Errorf("the hooks do not read %s", name)
	}
}

func TestAntigravityReceiverParity(t *testing.T) {
	src, channel := readShared(t, "../antigravity/lib/receiver.js"), readShared(t, "../antigravity/lib/channel.js")
	for name, got := range map[string]float64{
		"HEARTBEAT_MS": float64(heartbeatEvery.Milliseconds()), "OWNER_CHECK_MS": float64(ownerEvery.Milliseconds()),
		"STOP_GRACE_MS": float64(stopGrace.Milliseconds()), "MAX_BINDING_BYTES": maxBindingBytes, "HANDOFF_MS": handoffMS,
		"MIN_RESERVATION_MS": minReservationMS, "CLAIM_MARGIN_MS": claimMarginMS,
	} {
		if want := number(t, src, `(?m)^const `+name+` = ([0-9_]+)(?: //.*)?$`); got != want {
			t.Errorf("%s: Go has %v, JavaScript has %v", name, got, want)
		}
	}
	for what, c := range map[string]struct {
		got     time.Duration
		pattern string
	}{
		"the patience":                 {maxPatience, `clamp\(request\.patience_ms, ([0-9_]+)\)`},
		"the wait for a join":          {maxJoinWait, `clamp\(request\.wait_ms, ([0-9_]+)\)`},
		"the wait for a report":        {reportWait, `within\(report\(\), ([0-9_]+)\)`},
		"the wait for a shown binding": {receiptWait, `link\.next\(([0-9_]+)\), "written"\)`},
	} {
		if want := number(t, src, c.pattern); float64(c.got.Milliseconds()) != want {
			t.Errorf("%s: Go has %v, JavaScript has %v ms", what, c.got, want)
		}
	}
	if want := find(t, src, `(?m)^const HARNESS = "(.+)" //`); local.Antigravity.Harness() != want {
		t.Errorf("the harness is %s in JavaScript", want)
	}
	if want := number(t, channel, `(?m)^export const MAX_OUTPUT_BYTES = ([0-9_]+)$`); maxOutputBytes != want {
		t.Errorf("maxOutputBytes: JavaScript has %v", want)
	}
	if want := texts(t, channel, find(t, channel, `(?m)^export const CHAT_PREFIX = (.+)$`)); !slices.Equal([]string{chatPrefix}, want) {
		t.Errorf("chatPrefix: JavaScript has %q", want)
	}
	if want := texts(t, src, find(t, src, `const BRIEF_OUTAGE = new Set\((.+)\)`)); !slices.Equal(briefOutage, want) {
		t.Errorf("briefOutage: Go has %q, JavaScript has %q", briefOutage, want)
	}
}
