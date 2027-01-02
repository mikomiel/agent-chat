package receiver

import (
	"encoding/json/v2"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

func startOf(pid int, more string) string {
	return fmt.Sprintf(`{"op":"start","wait_ms":0,"owner_pid":%d%s}`, pid, more)
}

func turnOf(pid int, more string) string {
	return fmt.Sprintf(`{"op":"turn","permission_mode":"default","patience_ms":6000,"owner_pid":%d%s}`, pid, more)
}

func stopOf(pid int, more string) string {
	return fmt.Sprintf(`{"op":"stop","permission_mode":"default","owner_pid":%d%s}`, pid, more)
}

func waitOf(pid int, more string) string {
	return fmt.Sprintf(`{"op":"wait","owner_pid":%d%s}`, pid, more)
}

func endOf(pid int) string { return fmt.Sprintf(`{"op":"end","owner_pid":%d}`, pid) }

const (
	resumed    = `,"resume":true,"hold_ms":600000`
	sameSetup  = `,"setup_hash":"` + ownSetup + `"`
	otherSetup = `,"setup_hash":"other"`
)

func stopped(reason string) string {
	return `{"disabled":true,"message":"SessionYard stopped (` + reason + `); the Claude Code session is unchanged."}`
}

func TestLeaseGoneRejoins(t *testing.T) {
	for route, again := range map[string]string{
		"cli":                   "previous instance_file is no longer valid",
		"mcp":                   "call bind again whenever a later binding gives a different instance_file",
		"mcp-with-cli-fallback": "call bind again whenever a later binding gives a different instance_file",
	} {
		t.Run(route, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, func(s *settings) { s.toolRoute = route }, nil)
				r.begin()
				r.set(func() { r.refuse = "STALE_INSTANCE" })
				r.wantReply(plainTurn, silent)
				r.want(1, 1)
				r.set(func() { r.refuse = "" })
				r.advance(firstDelay - 1)
				r.want(1, 1)
				r.advance(1)
				r.want(2, 1)
				text := r.op(plainTurn).binding(1)
				if strings.Contains(text, r.bootAt(0)) || !strings.Contains(text, again) {
					t.Errorf("the new binding is %q", text)
				}
			})
		})
	}
}

// No start ran, so the first binding is still due when its lease is found gone.
func TestRetiredBindingIsNotAnnounced(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.set(func() { r.refuse = "STALE_INSTANCE" })
		r.wantReply(plainTurn, silent)
		r.want(1, 1)
		r.set(func() { r.refuse = "" })
		r.advance(firstDelay)
		r.op(plainTurn).binding(1)
	})
}

func TestJoinConflict(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, func(r *rig) { r.joinErrs = []error{refusedJoin("BINDING_CONFLICT")} })
		r.wantState("stopped")
		r.advance(firstDelay)
		r.want(2, 1)
		r.op(plainStart).binding(1)
	})
	for _, code := range []string{"BINDING_CONFLICT", "INSTANCE_LIMIT"} { // after a join it is not the previous lease, or a full server
		synctest.Test(t, func(t *testing.T) {
			r := newRig(t, nil, func(r *rig) { r.refuse = code })
			r.wantReply(plainStart, stopped("heartbeat:"+code))
			r.want(1, 1)
		})
	}
}

func TestNoFreePlace(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		full := refusedJoin("INSTANCE_LIMIT")
		r := newRig(t, nil, func(r *rig) { r.joinErrs = []error{full, full, nil, full} })
		told := `{"context":null,"message":"` + instanceLimitNotice + `"}`
		r.wantReply(plainStart, told)
		r.wantReply(plainTurn, silent)
		r.advance(firstDelay)
		r.wantReply(plainTurn, silent) // the same wait
		r.advance(2 * firstDelay)
		r.want(3, 2)
		r.op(plainTurn).binding(2)
		r.set(func() { r.refuse = "STALE_INSTANCE" })
		r.advance(heartbeatEvery + firstDelay)
		r.want(4, 4)
		r.wantReply(plainTurn, told) // a new wait
	})
}

// Another failure in the same wait does not remove the notice before a hook shows it.
func TestNoFreePlaceIsToldAfterAnotherFailure(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, func(r *rig) {
			r.joinErrs = []error{refusedJoin("INSTANCE_LIMIT"), refusedJoin("TRANSPORT_UNAVAILABLE")}
		})
		r.advance(firstDelay)
		r.want(2, 2)
		r.wantReply(plainStart, `{"context":null,"message":"`+instanceLimitNotice+`"}`)
		r.wantReply(plainStart, silent)
	})
}

func TestRefusedJoinTurnsChatOff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, func(r *rig) { r.joinErrs = []error{refusedJoin("UNAUTHENTICATED")} })
		r.wantReply(plainStart, stopped("join:CHAT_WORKER_REFUSED:UNAUTHENTICATED"))
		r.wantReply(plainStart, disabled)
		r.advance(time.Hour)
		r.want(1, 1)
	})
}

func TestFatalFailureTurnsChatOff(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.set(func() { r.fail = &workerError{operation: "heartbeat", code: "CHAT_PROTOCOL_INVALID"} })
		r.wantReply(plainTurn, silent) // the turn that finds it announces nothing
		r.want(1, 1)
		r.wantReply(plainTurn, stopped("heartbeat:CHAT_PROTOCOL_INVALID"))
		r.wantReply(plainTurn, disabled)
		r.wantReply(plainStop, ok)
		r.wantReply(`{"op":"wait"}`, disabled)
		sent := len(r.beats())
		r.advance(2 * time.Minute)
		if len(r.beats()) != sent {
			t.Error("a worker got a request after chat was turned off")
		}
	})
}

func TestWorkerThatEndsByItself(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		var w worker
		r.locked(func() { w = r.live })
		w.(*doubleWorker).die()
		synctest.Wait()
		r.wantReply(plainTurn, stopped("end:CHAT_WORKER_EXITED"))
	})
}

// The end of a worker that failed can be seen before its error. The error still decides what follows.
func TestEndThatIsSeenBeforeItsError(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, func(r *rig) { r.late = time.Nanosecond })
		r.begin()
		r.set(func() {
			r.fail = &workerError{operation: "heartbeat", code: "CHAT_WORKER_REFUSED", workerCode: "SERVICE_UNAVAILABLE"}
		})
		r.advance(heartbeatEvery + time.Nanosecond)
		r.want(1, 1)
		r.set(func() { r.fail = nil })
		r.advance(firstDelay)
		r.want(2, 1)
		r.op(plainTurn).binding(1)
		// A failure that is no lost lease keeps its reason.
		r.set(func() { r.fail = &workerError{operation: "heartbeat", code: "CHAT_PROTOCOL_INVALID"} })
		r.advance(heartbeatEvery + time.Nanosecond)
		r.wantReply(plainTurn, stopped("heartbeat:CHAT_PROTOCOL_INVALID"))
	})
}

func TestWorkerThatDoesNotStart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newHost()
		h.start = func(string) (worker, error) {
			return nil, &workerError{operation: "join", code: "CHAT_WORKER_UNAVAILABLE"}
		}
		h.release = func() {}
		r := &rig{t: t, receiver: newReceiver(settings{directory: testDir, python: "/p", toolRoute: "cli", sessionID: "s", owner: os.Getpid()}, h)}
		r.locked(r.start)
		r.wantReply(plainStart, stopped("join:CHAT_WORKER_UNAVAILABLE"))
		r.locked(func() { r.shutdown(nil) })
		<-r.exited
		r.tasks.Wait()
	})
}

func TestRejoinBudgetEndsTheEpisode(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.idle()
		waiter := r.dial(`{"op":"wait"}`, "written")
		r.set(func() { r.refuse = "STALE_INSTANCE" }) // each lease is refused again
		r.advance(heartbeatEvery)
		for range rejoinsPerHour {
			waiter.want()
			r.wantState(nativeIdle)
			r.advance(firstDelay)
		}
		waiter.want(disabled)
		r.want(4, 4)
		r.advance(10 * time.Minute)
		r.want(4, 4)
		r.wantReply(plainTurn, stopped("REJOIN_BUDGET"))
	})
}

func TestRejoinWindowEndsTheEpisode(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, func(r *rig) {
			r.joinErrs = append([]error{nil}, slices.Repeat([]error{refusedJoin("SERVICE_UNAVAILABLE")}, 200)...)
		})
		r.idle()
		waiter := r.dial(`{"op":"wait"}`, "written")
		r.set(func() { r.refuse = "STALE_INSTANCE" })
		r.advance(heartbeatEvery)
		r.advance(time.Hour)
		waiter.want()
		r.wantState(nativeIdle)
		r.advance(rejoinEpisode - time.Hour)
		waiter.want(disabled)
		boots := len(r.boots)
		r.want(boots, boots)
		r.advance(10 * time.Minute)
		r.want(boots, boots)
		r.wantReply(plainTurn, stopped("REJOIN_WINDOW"))
	})
}

// The window bounds the start of a retry, not its end.
func TestRejoinThatEndsAfterTheWindow(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		gate := make(chan struct{})
		var episode time.Time
		held := 0
		r := newRig(t, nil, func(r *rig) {
			r.joinErrs = append([]error{nil}, slices.Repeat([]error{refusedJoin("SERVICE_UNAVAILABLE")}, 200)...)
			r.joinGate = func(n int) <-chan struct{} {
				if episode.IsZero() || held != 0 || time.Since(episode) < 7100*time.Second {
					return nil
				}
				held = n
				return gate
			}
		})
		r.idle()
		waiter := r.dial(`{"op":"wait"}`, "written")
		r.set(func() { r.refuse = "STALE_INSTANCE" })
		r.advance(heartbeatEvery)
		episode = time.Now()
		r.set(func() { r.refuse = "" })
		r.advance(rejoinEpisode + time.Minute)
		if held == 0 {
			t.Fatal("no retry started at the end of the window")
		}
		r.want(held, held-1)
		waiter.want()
		close(gate)
		synctest.Wait()
		r.want(held, held-1)
		r.wantState(nativeIdle)
		waiter.want()
		r.op(plainTurn).binding(held - 1)
	})
}

func TestWaiterStaysDuringAnEpisode(t *testing.T) {
	for _, when := range []string{"before", "during"} {
		t.Run(when, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil)
				r.idle()
				var waiter *hook
				if when == "before" {
					waiter = r.dial(`{"op":"wait"}`, "written")
				}
				r.set(func() { r.refuse = "STALE_INSTANCE" })
				r.advance(heartbeatEvery)
				r.want(1, 1)
				if when == "during" {
					waiter = r.dial(`{"op":"wait"}`, "written")
				}
				r.set(func() { r.refuse = "" })
				r.advance(firstDelay)
				r.want(2, 1)
				r.advance(time.Minute)
				waiter.want()
				if r.waiter == nil {
					t.Error("the waiter is not registered")
				}
			})
		})
	}
}

func TestBriefOutage(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		for _, code := range slices.Repeat(briefOutage, 2) { // more than the budget has rejoins
			r.set(func() { r.refuse = code })
			r.advance(heartbeatEvery)
			r.set(func() { r.refuse = "" })
		}
		r.want(1, 0)
		r.wantReply(plainTurn, silent)
		sent := len(r.beats())
		r.advance(heartbeatEvery)
		if got := len(r.beats()); got != sent+1 {
			t.Errorf("%d heartbeats in one period", got-sent)
		}
	})
}

// The worker ended with these errors, so the lease is not served any more.
func TestFailedHeartbeatRejoins(t *testing.T) {
	for _, failure := range []error{
		&workerError{operation: "heartbeat", code: "CHAT_WORKER_REFUSED", workerCode: "SERVICE_UNAVAILABLE"},
		&workerError{operation: "heartbeat", code: "REQUEST_UNCERTAIN"}, // a request without an answer in time
	} {
		t.Run(failure.Error(), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil)
				r.begin()
				r.set(func() { r.fail = failure })
				r.advance(heartbeatEvery)
				r.want(1, 1)
				r.set(func() { r.fail = nil })
				r.advance(firstDelay)
				r.want(2, 1)
				r.op(plainStart).binding(1)
			})
		})
	}
}

func TestHeartbeatCadence(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		for n := range 3 {
			r.advance(heartbeatEvery - 1)
			if got := len(r.beats()); got != n {
				t.Errorf("%d heartbeats before the end of period %d", got, n)
			}
			r.advance(1)
		}
	})
}

// A hook does not wait behind a slow request, and its state is sent when that request ends.
func TestTurnBehindSlowRequest(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		gate := make(chan struct{})
		r.set(func() { r.hold = gate })
		r.advance(heartbeatEvery)
		began := time.Now()
		r.wantReply(plainTurn, silent)
		if passed := time.Since(began); passed != 0 {
			t.Errorf("the hook waited %v", passed)
		}
		began = time.Now()
		r.wantReply(plainStop, ok)
		if passed := time.Since(began); passed != reportWait {
			t.Errorf("the stop waited %v", passed)
		}
		if got := len(r.beats()); got != 1 {
			t.Errorf("%d requests ran at once", got)
		}
		close(gate)
		synctest.Wait()
		if got := r.lastBeat().NativeState; got != nativeIdle {
			t.Errorf("the last report is %q", got)
		}
	})
}

func TestEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		waiter := r.dial(`{"op":"wait"}`, "written")
		r.wantReply(`{"op":"end"}`, ok)
		waiter.want(cancelled)
		r.wantEnded(true)
		if got, want := r.history(), []string{"release", "stop"}; !slices.Equal(got, want) {
			t.Errorf("the end did %q, want %q", got, want)
		}
		r.tasks.Wait() // every timer and every task has ended
		r.wantReply(plainTurn, disabled)
	})
}

// The answer to a join can cross the end.
func TestJoinThatEndsAfterTheEnd(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		answer := make(chan struct{})
		r := newRig(t, nil, func(r *rig) { r.joinGate = func(int) <-chan struct{} { <-answer; return nil } })
		r.wantReply(`{"op":"end"}`, ok)
		close(answer)
		r.tasks.Wait() // no heartbeat stays
		if got := r.beats(); len(got) != 0 {
			t.Errorf("the worker got %+v", got)
		}
	})
}

// A worker that does not close holds the exit for the grace only.
func TestEndDoesNotWaitForeverForTheWorker(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		stuck := make(chan struct{})
		r := newRig(t, nil, nil)
		r.locked(func() { // the boot of the worker that runs
			attempt := *r.boot.last
			attempt.closed = stuck
			r.boot.last = &attempt
		})
		r.wantReply(`{"op":"end"}`, ok)
		r.advance(stopGrace - 1)
		r.wantEnded(false)
		r.advance(1)
		r.wantEnded(true)
	})
}

func TestReceiverWithoutOwnerEnds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.advance(time.Hour)
		r.wantEnded(false)
		r.set(func() { r.dead[4242] = true })
		for range 2 { // each hook starts the quiet time again
			r.op(plainStop)
			r.advance(150 * time.Second)
			r.wantEnded(false)
		}
		r.advance(time.Minute)
		r.wantEnded(true)
	})
}

// The quiet time is counted on the wall clock, as in the JavaScript, so a step of that clock counts too.
func TestQuietTimeFollowsTheWallClock(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.set(func() { r.dead[4242] = true; r.skew = time.Hour })
		r.advance(ownerEvery)
		r.wantEnded(true)
	})
}

func TestWaiterIsContact(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.set(func() { r.dead[4242] = true })
		waiter := r.dial(`{"op":"wait"}`, "written")
		r.advance(30 * time.Minute)
		r.wantEnded(false)
		waiter.leave()
		r.advance(4 * time.Minute)
		r.wantEnded(true)
	})
}

// slowJoin is a join that takes a moment. The heartbeats then come after the owner check that starts with the receiver, and not
// at the same instant: a heartbeat on its way holds the release back until the next check.
func slowJoin(r *rig) {
	r.joinGate = func(int) <-chan struct{} {
		gate := make(chan struct{})
		time.AfterFunc(time.Millisecond, func() { close(gate) })
		return gate
	}
}

func TestIdleSessionIsReleased(t *testing.T) {
	for _, limit := range []time.Duration{10 * time.Minute, 12 * time.Hour, 0} {
		t.Run(limit.String(), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, func(s *settings) { s.idleRelease = limit }, slowJoin)
				r.idle()
				waiter := r.dial(`{"op":"wait"}`, "written")
				if limit == 0 { // never
					r.advance(48 * time.Hour)
					r.wantEnded(false)
					return
				}
				r.advance(limit) // the check comes a moment too early
				if len(r.beats()) == 0 {
					t.Error("no heartbeat was sent")
				}
				r.wantEnded(false)
				waiter.want()
				r.advance(ownerEvery)
				r.wantEnded(true)
				waiter.want(cancelled)
				r.want(1, 1)
			})
		})
	}
}

// An interrupted turn fires no hook, so a turn does not keep the place.
func TestHooksRestartTheIdleTime(t *testing.T) {
	for _, request := range []string{plainStart, plainTurn, plainStop, waitOf(4242, resumed)} {
		t.Run(request, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, func(s *settings) { s.idleRelease = 10 * time.Minute }, slowJoin)
				r.op(plainTurn)
				r.advance(570 * time.Second)
				r.dial(request, "written")
				r.advance(570 * time.Second)
				r.wantEnded(false)
				r.advance(ownerEvery)
				r.wantEnded(true)
			})
		})
	}
}

func TestOpenRequestBlocksTheRelease(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, func(s *settings) { s.idleRelease = 10 * time.Minute }, slowJoin)
		r.idle()
		gate := make(chan struct{})
		r.set(func() { r.hold = gate })
		r.advance(time.Hour)
		r.wantEnded(false)
		r.set(func() { r.hold = nil })
		close(gate)
		r.advance(ownerEvery)
		r.wantEnded(true)
	})
}

// A new receiver would forget that chat is off.
func TestReceiverThatIsOffIsNotReleased(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, func(s *settings) { s.idleRelease = 10 * time.Minute }, func(r *rig) {
			r.joinErrs = []error{refusedJoin("UNAUTHENTICATED")}
		})
		r.advance(20 * time.Minute)
		r.wantEnded(false)
		r.wantReply(plainTurn, stopped("join:CHAT_WORKER_REFUSED:UNAUTHENTICATED"))
	})
}

func TestResumeMovesTheOwner(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.set(func() { r.dead[4242] = true })
		r.op(startOf(5151, "")).binding(0)
		r.advance(20 * time.Minute)
		r.wantEnded(false)
		r.wantReply(turnOf(5151, ""), silent)
		r.set(func() { r.dead[5151] = true })
		r.op(plainStop)
		r.advance(210 * time.Second)
		r.wantEnded(true)
	})
}

func TestLateEndOfReplacedProcess(t *testing.T) {
	for _, between := range []string{"", turnOf(4242, "")} { // the turn of a replaced process does not take the session back
		t.Run(between, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil)
				r.op(startOf(4242, ""))
				r.op(startOf(5151, ""))
				if between != "" {
					r.op(between)
				}
				r.wantReply(endOf(4242), ok)
				r.wantEnded(false)
				r.want(1, 0)
				r.wantReply(turnOf(5151, ""), silent)
				r.wantReply(endOf(5151), ok)
				r.wantEnded(true)
				r.want(1, 1)
			})
		})
	}
}

func TestEndWithoutOwner(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.op(startOf(5151, ""))
		r.wantReply(`{"op":"end"}`, ok)
		r.wantEnded(true)
	})
}

func TestLateEndIsNoContact(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.op(startOf(5151, ""))
		r.advance(150 * time.Second)
		r.op(endOf(4242))
		r.set(func() { r.dead[5151] = true })
		r.advance(time.Minute)
		r.wantEnded(true)
	})
}

// Claude Code can exit before its end hook runs, and the hook then names another parent.
func TestEndAfterTheOwnerIsGone(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.set(func() { r.dead[4242] = true })
		r.op(endOf(1))
		r.wantEnded(true)
		r.want(1, 1)
	})
}

func TestTurnAdoptsItsProcess(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.set(func() { r.dead[4242] = true })
		r.op(turnOf(6000, "")) // the start of this resume was missed
		r.advance(20 * time.Minute)
		r.wantEnded(false)
		r.op(endOf(6000))
		r.wantEnded(true)
	})
}

func TestHintThatDoesNotRun(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, func(r *rig) { r.dead[6000] = true })
		r.begin()
		r.op(turnOf(6000, ""))
		r.op(startOf(6000, ""))
		r.op(startOf(1, ""))
		r.op(`{"op":"start","owner_pid":1e300}`)
		r.op(`{"op":"start","owner_pid":"5151"}`)
		r.locked(func() {
			if r.owner != processOf(4242) {
				t.Errorf("the receiver follows %v", r.owner)
			}
		})
	})
}

func TestPidThatAnotherProcessTook(t *testing.T) {
	for _, owner := range []int{4242, 5151} {
		t.Run(fmt.Sprint(owner), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, func(r *rig) { r.startedAt[4242], r.startedAt[5151] = "1000", "3000" })
				r.begin()
				if owner == 5151 {
					r.op(startOf(5151, ""))
				}
				r.advance(20 * time.Minute)
				r.wantEnded(false)
				r.op(plainStop)
				r.set(func() { r.startedAt[owner] = "" }) // unreadable: the pid alone decides
				r.advance(20 * time.Minute)
				r.wantEnded(false)
				r.op(plainStop)
				r.set(func() { r.startedAt[owner] = "3500" })
				r.advance(150 * time.Second)
				r.wantEnded(false)
				r.advance(time.Minute)
				r.wantEnded(true)
			})
		})
	}
}

func TestStartTimeIn(t *testing.T) {
	const rest = "S 1 4242 4242 0 -1 4194560 100 0 0 0 1 2 0 0 20 0 1 0 987654321 1000 100 18446744073709551615"
	for stat, want := range map[string]string{
		"4242 (node) " + rest: "987654321", "4242 (two words) " + rest: "987654321", "4242 (odd) name (x) " + rest: "987654321",
		"4242 ())) " + rest: "987654321", "4242 (() " + rest: "987654321",
		"": "", "garbage": "", "4242 (node) S 1 2": "", "4242 (node) " + strings.Replace(rest, "987654321", "later", 1): "",
	} {
		if got := startTimeIn(stat); got != want {
			t.Errorf("%q: got %q, want %q", stat, got, want)
		}
	}
}

func TestOwnStartTime(t *testing.T) {
	if _, err := os.Stat("/proc/self/stat"); err != nil {
		t.Skip("no /proc on this system")
	}
	mine := processStartTime(os.Getpid())
	if mine == "" || mine != processStartTime(os.Getpid()) {
		t.Errorf("the start time of this process is %q", mine)
	}
	if got := processStartTime(1<<31 - 1); got != "" {
		t.Errorf("a pid that nobody has started at %q", got)
	}
}

func TestTurnCancelsTheWaiter(t *testing.T) {
	for _, request := range []string{`{"op":"wait"}`, waitOf(4242, resumed)} {
		synctest.Test(t, func(t *testing.T) {
			r := newRig(t, nil, nil)
			r.begin()
			waiter := r.dial(request, "written")
			waiter.want()
			r.op(turnOf(4242, ""))
			waiter.want(cancelled)
			if !hasClosed(waiter.link) {
				t.Error("the connection of the waiter is still open")
			}
		})
	}
}

func TestNewerWaiterReplacesTheOlder(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.idle()
		older := r.dial(`{"op":"wait"}`, "written")
		newer := r.dial(`{"op":"wait"}`, "written")
		older.want(cancelled)
		newer.want()
		<-older.done
		r.locked(func() {
			if r.waiter == nil {
				t.Error("the end of the older waiter removed the newer one")
			}
		})
	})
}

func TestWaiterThatLeaves(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.idle()
		waiter := r.dial(`{"op":"wait"}`, "written")
		waiter.leave()
		<-waiter.done
		r.locked(func() {
			if r.waiter != nil {
				t.Error("the waiter is still registered")
			}
		})
	})
}

func TestOtherSetupRetires(t *testing.T) {
	for _, op := range []func(int, string) string{startOf, turnOf} {
		synctest.Test(t, func(t *testing.T) {
			r := newRig(t, nil, nil)
			r.op(startOf(5151, sameSetup)) // a resume in a new process; 4242 still runs
			r.wantReply(turnOf(4242, otherSetup), silent)
			r.wantReply(turnOf(5151, ""), silent)
			r.wantReply(turnOf(5151, sameSetup), silent)
			r.wantEnded(false)
			r.wantReply(op(5151, otherSetup), retired)
			r.want(1, 1)
			r.wantEnded(false) // it stays for a hook that connected before the end
			r.advance(retireLinger)
			r.wantEnded(true)
		})
	}
}

// Both hooks of a session start run at once, and each asks the next receiver only when this one says that it is retired.
func TestRetiredReceiverTellsEachHook(t *testing.T) {
	for _, first := range []string{"wait", "start"} {
		t.Run(first, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil)
				r.begin()
				requests := []string{waitOf(5151, otherSetup+resumed), startOf(5151, otherSetup)}
				if first == "start" {
					slices.Reverse(requests)
				}
				var stuck chan struct{}
				r.locked(func() { // the worker takes its time
					stuck = make(chan struct{})
					attempt := *r.boot.last
					attempt.closed = stuck
					r.boot.last = &attempt
				})
				var hooks []*hook
				for _, request := range requests {
					hooks = append(hooks, r.dial(request, "written"))
				}
				r.wantReply(startOf(5151, ""), disabled) // without another setup there is no next receiver to ask
				for _, h := range hooks {
					h.want()
				}
				close(stuck)
				synctest.Wait()
				for _, h := range hooks {
					h.want(retired)
				}
				r.wantEnded(false)
				r.wantReply(waitOf(5151, otherSetup+resumed), retired)
				r.advance(retireLinger)
				r.wantEnded(true)
				r.want(1, 1)
			})
		})
	}
}

// busy marks a delivery, which the receiver has no code for yet. The returned function ends it.
func (r *rig) busy() (end func()) {
	claimed := make(chan struct{})
	r.locked(func() { r.delivering, r.claiming = true, claimed })
	return func() {
		r.locked(func() { r.delivering = false })
		close(claimed)
		synctest.Wait()
	}
}

func TestOtherSetupDuringDelivery(t *testing.T) {
	for _, op := range []func(int, string) string{startOf, turnOf} {
		synctest.Test(t, func(t *testing.T) {
			r := newRig(t, nil, nil)
			r.begin()
			end := r.busy()
			r.wantReply(op(4242, otherSetup+`,"title":"for the other server"`), silent) // no binding
			r.wantEnded(false)
			end()
			r.wantReply(turnOf(4242, otherSetup), retired)
			for _, beat := range r.beats() {
				if beat.Title != nil {
					t.Error("the title went to the old server")
				}
			}
			r.advance(retireLinger)
			r.wantEnded(true)
		})
	}
}

func TestWaiterEndsWhenTheFirstProcessComesBack(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		end := r.busy()
		r.op(startOf(5151, otherSetup))
		end()
		r.wantReply(stopOf(5151, otherSetup), ok)
		waiter := r.dial(waitOf(5151, otherSetup), "written")
		waiter.want()
		r.op(startOf(4242, sameSetup)).binding(0)
		waiter.want(cancelled)
	})
}

func TestResumeWithOtherSetupDuringDelivery(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		end := r.busy()
		held := r.dial(waitOf(5151, otherSetup+resumed), "written")
		held.want()
		r.wantEnded(false)
		end()
		held.want(retired)
		r.advance(retireLinger)
		r.wantEnded(true)
	})
	synctest.Test(t, func(t *testing.T) { // a prompt during the delivery ends the held resume
		r := newRig(t, nil, nil)
		r.begin()
		end := r.busy()
		held := r.dial(waitOf(5151, otherSetup+resumed), "written")
		r.wantReply(turnOf(5151, otherSetup), silent)
		end()
		held.want(cancelled)
		r.wantState(nativeBusy)
		r.wantEnded(false)
	})
}

func TestStopAndWaitOfReplacedProcess(t *testing.T) {
	for _, c := range []struct{ setup, stop, wait string }{
		{otherSetup, silent, silent},
		{sameSetup, ok, cancelled},
	} {
		t.Run(c.stop, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil)
				r.op(startOf(5151, sameSetup)) // 4242 still runs
				r.op(strings.Replace(turnOf(5151, sameSetup), "default", "plan", 1))
				sent := len(r.beats())
				r.wantReply(stopOf(4242, c.setup), c.stop)
				r.wantState(nativePlan)
				waiter := r.dial(waitOf(5151, sameSetup), "written")
				r.wantReply(waitOf(4242, c.setup), c.wait)
				// The stop marked its process, so the resume that comes late changes nothing either.
				r.wantReply(waitOf(4242, c.setup+resumed), cancelled)
				r.wantState(nativePlan)
				waiter.want()
				if len(r.beats()) != sent {
					t.Error("a replaced process changed the state")
				}
				r.wantEnded(false)
			})
		})
	}
}

func TestStopAndWaitWithAChangedConfig(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.wantReply(stopOf(4242, otherSetup), ok)
		waiter := r.dial(waitOf(4242, otherSetup), "written")
		r.advance(time.Minute)
		waiter.want()
		r.wantEnded(false)
	})
}

func TestResumeIsIdle(t *testing.T) {
	idle := heartbeatState{NativeState: nativeIdle, WakeReady: true}
	for _, order := range []string{"after", "before"} {
		t.Run(order, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil)
				if order == "after" {
					r.op(startOf(4242, ""))
				}
				waiter := r.dial(waitOf(4242, resumed), "written")
				if order == "before" {
					r.op(startOf(4242, ""))
				}
				waiter.want()
				if got := r.lastBeat(); got != idle {
					t.Errorf("the report is %+v", got)
				}
			})
		})
	}
	t.Run("before the join", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			gate := make(chan struct{})
			r := newRig(t, nil, func(r *rig) { r.joinGate = func(int) <-chan struct{} { return gate } })
			r.dial(waitOf(4242, resumed), "written")
			close(gate)
			synctest.Wait()
			if got := r.beats(); !slices.Equal(got, []heartbeatState{idle}) {
				t.Errorf("the reports are %+v", got)
			}
		})
	})
	t.Run("in Plan Mode", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			r := newRig(t, nil, nil)
			r.begin()
			waiter := r.dial(waitOf(4242, resumed+`,"permission_mode":"plan"`), "written")
			r.wantState(nativePlan)
			if !r.lastBeat().PlanMode {
				t.Error("Plan Mode is not reported")
			}
			waiter.want()
		})
	})
}

func TestResumeAfterATurn(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.op(turnOf(4242, ""))
		sent := len(r.beats())
		r.wantReply(waitOf(4242, resumed), cancelled)
		r.wantState(nativeBusy)
		if len(r.beats()) != sent {
			t.Error("the late resume sent a report")
		}
		r.op(stopOf(4242, ""))
		waiter := r.dial(waitOf(4242, ""), "written")
		r.wantReply(waitOf(4242, resumed), cancelled)
		waiter.want()
	})
}

func TestResumeInANewProcess(t *testing.T) {
	for _, first := range []string{"wait", "start"} {
		t.Run(first, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newRig(t, nil, nil) // the replaced process still runs
				r.begin()
				r.op(turnOf(4242, ""))
				older := r.dial(waitOf(4242, ""), "written")
				if first == "start" {
					r.op(startOf(5151, ""))
				}
				waiter := r.dial(waitOf(5151, resumed), "written")
				if first == "wait" {
					r.op(startOf(5151, ""))
				}
				older.want(cancelled)
				waiter.want()
				r.wantState(nativeIdle)
				r.wantReply(endOf(4242), ok)
				r.wantEnded(false)
			})
		})
	}
}

func TestResumeWithOtherSetup(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.wantReply(waitOf(5151, otherSetup+resumed), retired)
		r.advance(retireLinger)
		r.wantEnded(true)
	})
}

// The identifier of a join without a certain answer is used again while its binding file is there.
func TestBootIdentifiers(t *testing.T) {
	for _, c := range []struct {
		code     string
		file     bool
		repeated bool
	}{
		{"REQUEST_UNCERTAIN", true, true}, {"BINDING_CONFLICT", true, true}, {"INSTANCE_LIMIT", true, true},
		{"REQUEST_UNCERTAIN", false, false}, {"STALE_INSTANCE", true, false},
	} {
		// The end of the worker can be seen before the error of its join.
		bootTest := func(t *testing.T, late time.Duration) {
			dir := t.TempDir()
			synctest.Test(t, func(t *testing.T) {
				exists := func(id string) bool {
					_, err := os.Stat(filepath.Join(dir, id+".json"))
					return !errors.Is(err, fs.ErrNotExist)
				}
				r := newRig(t, func(s *settings) { s.directory = dir }, func(r *rig) {
					r.joinErrs, r.late = []error{refusedJoin(c.code)}, late
					r.joinGate = func(n int) <-chan struct{} { // the worker writes its file
						if c.file {
							write(t, filepath.Join(dir, r.boots[n-1]+".json"), "{}")
						}
						return nil
					}
				})
				r.advance(late)
				first := r.bootAt(0)
				if exists(first) != c.repeated {
					t.Error("the binding file of the failed join")
				}
				r.advance(firstDelay)
				second := r.bootAt(1)
				if (first == second) != c.repeated {
					t.Errorf("the second join has the identifier %s after %s", second, first)
				}
				r.wantReply(`{"op":"end"}`, ok)
				if exists(first) || exists(second) {
					t.Error("a binding file stays after the end")
				}
			})
		}
		for _, late := range []time.Duration{0, time.Nanosecond} {
			t.Run(fmt.Sprint(c.code, c.file, late), func(t *testing.T) { bootTest(t, late) })
		}
	}
}

const siblingFile = "sibling.json" // the binding file of another session in the same directory

// bindingRig is a rig whose workers write their binding files, next to that of a sibling.
func bindingRig(t *testing.T, dir string, prepare func(*rig)) *rig {
	write(t, filepath.Join(dir, siblingFile), "{}")
	return newRig(t, func(s *settings) { s.directory = dir }, func(r *rig) {
		r.joinGate = func(n int) <-chan struct{} {
			write(t, filepath.Join(dir, r.boots[n-1]+".json"), "{}")
			return nil
		}
		if prepare != nil {
			prepare(r)
		}
	})
}

// wantFiles checks the binding files: those of these identifiers and that of the sibling.
func wantFiles(t *testing.T, dir string, bootIDs ...string) {
	t.Helper()
	names := []string{siblingFile}
	for _, id := range bootIDs {
		names = append(names, id+".json")
	}
	slices.Sort(names)
	wantNames(t, dir, names...)
}

// The back-off can be over while the worker of the failed join still runs.
func TestRetryWaitsForTheWorker(t *testing.T) {
	for _, ends := range []bool{false, true} {
		t.Run(fmt.Sprintf("session ends %v", ends), func(t *testing.T) {
			dir := t.TempDir()
			synctest.Test(t, func(t *testing.T) {
				running := make(chan struct{})
				r := bindingRig(t, dir, func(r *rig) {
					r.joinErrs, r.running = []error{refusedJoin("REQUEST_UNCERTAIN")}, running
				})
				first := r.bootAt(0)
				r.advance(firstDelay)
				r.want(1, 1)
				if ends {
					r.wantReply(`{"op":"end"}`, ok)
					r.wantEnded(false)
				}
				wantFiles(t, dir, first)
				close(running)
				synctest.Wait()
				r.wantEnded(ends)
				if ends {
					r.want(1, 1)         // nothing joins for a session that is gone
					r.locked(r.stopLive) // a worker that is wrong here would block the end of the test
					wantFiles(t, dir)
					return
				}
				r.want(2, 1)
				if second := r.bootAt(1); second != first {
					t.Errorf("the second join has the identifier %s after %s", second, first)
				}
				wantFiles(t, dir, first)
			})
		})
	}
}

// The file has an instance token, so it does not stay for the rest of the session.
func TestEndOfEpisodeDropsTheBindingFile(t *testing.T) {
	dir := t.TempDir()
	synctest.Test(t, func(t *testing.T) {
		r := bindingRig(t, dir, func(r *rig) { r.joinErrs = []error{refusedJoin("REQUEST_UNCERTAIN")} })
		wantFiles(t, dir, r.bootAt(0))
		r.set(func() { r.skew = rejoinEpisode })
		r.advance(firstDelay)
		r.want(1, 1)
		r.wantState("offline")
		wantFiles(t, dir)
		r.wantReply(plainTurn, stopped("REJOIN_WINDOW"))
	})
}

// The second join adopts the registration of the first one. After that its identifier is confirmed, and used up.
func TestAdoptedIdentifierIsNotRepeated(t *testing.T) {
	dir := t.TempDir()
	synctest.Test(t, func(t *testing.T) {
		r := bindingRig(t, dir, func(r *rig) { r.joinErrs = []error{refusedJoin("REQUEST_UNCERTAIN")} })
		r.advance(firstDelay)
		r.want(2, 1)
		adopted := r.bootAt(1)
		if adopted != r.bootAt(0) {
			t.Fatal("the second join did not repeat the identifier")
		}
		r.set(func() { r.fail = &workerError{operation: "heartbeat", code: "REQUEST_UNCERTAIN"} })
		r.advance(heartbeatEvery)
		r.want(2, 2)
		wantFiles(t, dir)
		r.set(func() { r.fail = nil })
		r.advance(firstDelay)
		r.want(3, 2)
		if r.bootAt(2) == adopted {
			t.Error("the identifier of an ended instance was used again")
		}
		wantFiles(t, dir, r.bootAt(2))
	})
}

// Each end of an instance or of a join removes its own binding file only.
func TestBindingFileOfAnotherSessionStays(t *testing.T) {
	for name, c := range map[string]struct {
		joinErrs []error
		end      func(r *rig, file string)
	}{
		"refused join": {[]error{refusedJoin("UNAUTHENTICATED")}, func(*rig, string) {}},
		"worker that ends by itself": {nil, func(r *rig, _ string) {
			var w worker
			r.locked(func() { w = r.live })
			w.(*doubleWorker).die()
			synctest.Wait()
		}},
		"session end": {nil, func(r *rig, _ string) { r.wantReply(`{"op":"end"}`, ok) }},
		"session end during the back-off": {[]error{refusedJoin("REQUEST_UNCERTAIN")}, func(r *rig, _ string) {
			r.wantReply(`{"op":"end"}`, ok)
			r.advance(firstDelay)
			r.want(1, 1)
		}},
		"file that was replaced by a link": {
			[]error{refusedJoin("REQUEST_UNCERTAIN"), refusedJoin("BINDING_FILE_UNSAFE")},
			func(r *rig, file string) {
				r.set(func() { r.joinGate = nil })
				if err := errors.Join(os.Remove(file), os.Symlink(siblingFile, file)); err != nil {
					r.t.Fatal(err)
				}
				r.advance(firstDelay)
				r.want(2, 2)
				r.wantState("offline")
			},
		},
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			synctest.Test(t, func(t *testing.T) {
				r := bindingRig(t, dir, func(r *rig) { r.joinErrs = c.joinErrs })
				c.end(r, filepath.Join(dir, r.bootAt(0)+".json"))
				wantFiles(t, dir)
			})
		})
	}
}

// A caller that does not wait for ready gets a new identifier, and the worker that runs keeps its file.
func TestStartWhileTheWorkerRuns(t *testing.T) {
	dir := t.TempDir()
	b := newBoot(dir)
	start := func() *bootAttempt {
		attempt, _, err := b.start(func(string) (worker, error) { return nil, nil })
		if err != nil {
			t.Fatal(err)
		}
		return attempt
	}
	first := start()
	write(t, filepath.Join(dir, first.id+".json"), "{}")
	b.failed("REQUEST_UNCERTAIN")
	if second := start(); second.id == first.id {
		t.Error("two workers have one identifier")
	}
	wantNames(t, dir, first.id+".json")
	b.ended(first)
	wantNames(t, dir) // the identifier was given up
}

func TestDropOfBindingFile(t *testing.T) {
	dir := t.TempDir()
	b := newBoot(dir)
	start := func() *bootAttempt {
		attempt, _, err := b.start(func(id string) (worker, error) {
			write(t, filepath.Join(dir, id+".json"), "{}")
			return nil, nil
		})
		if err != nil {
			t.Fatal(err)
		}
		return attempt
	}
	running := start()
	dropped := b.drop()
	wantNames(t, dir, running.id+".json") // its worker still runs
	b.ended(running)
	<-dropped
	wantNames(t, dir)

	kept := start()
	b.failed("BINDING_CONFLICT")
	b.ended(kept)
	wantNames(t, dir, kept.id+".json") // for the next join
	<-b.drop()
	wantNames(t, dir)
}

// TestRun has the real clocks, the real socket and a config file.
func TestRun(t *testing.T) {
	dir := t.TempDir()
	state := filepath.Join(dir, "state")
	if err := os.Mkdir(state, 0o700); err != nil {
		t.Fatal(err)
	}
	config := filepath.Join(dir, "config.json")
	write(t, config, `{"chatEnabled":true,"directory":"`+state+`/.","serverOrigin":"https://chat.example","hostToken":"synthetic-host-token","python":"/usr/bin/python3"}`)
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", config)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "")
	t.Setenv("AGENT_CHAT_CONNECTION_KEY_DIGEST", "digest")
	r := &rig{t: t}
	var joins []joinRequest
	ended := make(chan error)
	go func() {
		ended <- run(local.ClaudeCode, []string{"session-1", fmt.Sprint(os.Getpid())}, func(q joinRequest) (worker, error) {
			r.receiver = newReceiver(settings{directory: q.directory}, newHost()) // the double needs only its directory
			r.set(func() { r.boots = append(r.boots, q.bootID); joins = append(joins, q) })
			return &doubleWorker{r: r, id: q.bootID, ended: make(chan struct{})}, nil
		})
	}()
	path := filepath.Join(state, "claude-84097828fc31a8c8.sock") // from the SHA-256 of "session-1"
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(time.Millisecond) {
		if _, err := os.Lstat(path); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("no socket")
		}
	}
	start := dial(t, path)
	say(t, start, map[string]any{"op": "start", "wait_ms": 5000, "owner_pid": os.Getpid()})
	var reply contextReply
	if frame := start.next(5 * time.Second); json.Unmarshal(frame, &reply) != nil || reply.Context == nil {
		t.Fatalf("the start got %q", frame)
	}
	say(t, start, map[string]string{"op": "done", "outcome": "written"})
	if text := *reply.Context; !strings.Contains(text, state+"/"+r.bootAt(0)+".json") {
		t.Errorf("the binding is %q", text)
	}
	want := joinRequest{
		directory: state, serverOrigin: "https://chat.example", hostToken: "synthetic-host-token",
		sessionID: "session-1", bootID: r.bootAt(0), keyDigest: "digest", repositories: map[string][]string{},
	}
	if len(joins) != 1 || !reflect.DeepEqual(joins[0], want) {
		t.Error("the worker got another join")
	}
	end := dial(t, path)
	say(t, end, map[string]any{"op": "end", "owner_pid": os.Getpid()})
	hear(t, end, ok)
	select {
	case err := <-ended:
		if err != nil {
			t.Error(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the receiver did not end")
	}
	wantNames(t, state)
}

func TestWaiterReportsWakeReady(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newRig(t, nil, nil)
		r.begin()
		r.op(plainStop)
		if got := r.lastBeat(); got.NativeState != nativeIdle || got.WakeReady {
			t.Fatalf("idle without waiter reported %+v", got)
		}
		w := r.dial(`{"op":"wait"}`, "written")
		if got := r.lastBeat(); got.NativeState != nativeIdle || !got.WakeReady {
			t.Fatalf("idle with waiter reported %+v", got)
		}
		w.leave()
		<-w.done
		synctest.Wait()
		if got := r.lastBeat(); got.NativeState != nativeIdle || got.WakeReady {
			t.Fatalf("after waiter left, got %+v", got)
		}
	})
}

func TestRunRefuses(t *testing.T) {
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", "") // the user of this host can have one
	start := func(joinRequest) (worker, error) { return nil, errors.New("not reached") }
	if err := run(local.ClaudeCode, []string{"session-1", "4242"}, start); err == nil {
		t.Error("it ran without a config")
	}
}

func TestRunPassesWorkspaceCwdRepositories(t *testing.T) {
	dir := t.TempDir()
	state := filepath.Join(dir, "state")
	if err := os.Mkdir(state, 0o700); err != nil {
		t.Fatal(err)
	}
	workspace := filepath.Join(dir, "repo")
	if err := os.Mkdir(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	if out, err := exec.Command("git", "-C", workspace, "init", "-q").CombinedOutput(); err != nil {
		t.Skipf("git unavailable: %v %s", err, out)
	}
	if out, err := exec.Command("git", "-C", workspace, "remote", "add", "origin", "https://github.com/acme/widgets.git").CombinedOutput(); err != nil {
		t.Fatalf("remote add: %v %s", err, out)
	}
	config := filepath.Join(dir, "config.json")
	write(t, config, `{"chatEnabled":true,"directory":"`+state+`","serverOrigin":"https://chat.example","hostToken":"synthetic-host-token","python":"/usr/bin/python3"}`)
	t.Setenv("AGENT_CHAT_CLAUDE_CONFIG", config)
	t.Setenv("AGENT_CHAT_DELEGATED_CHILD", "")
	t.Setenv("AGENT_CHAT_CONNECTION_KEY_DIGEST", "")
	gotCh := make(chan joinRequest, 1)
	ended := make(chan error, 1)
	go func() {
		ended <- run(local.ClaudeCode, []string{"session-1", fmt.Sprint(os.Getpid()), workspace}, func(q joinRequest) (worker, error) {
			select {
			case gotCh <- q:
			default:
			}
			return nil, errors.New("stop after capture")
		})
	}()
	var got joinRequest
	select {
	case got = <-gotCh:
	case <-time.After(10 * time.Second):
		t.Fatal("timed out waiting for join request")
	}
	if got.cwd != workspace {
		t.Errorf("cwd = %q, want %q", got.cwd, workspace)
	}
	want := map[string][]string{"github": {"acme/widgets"}}
	if !reflect.DeepEqual(got.repositories, want) {
		t.Errorf("repositories = %v, want %v", got.repositories, want)
	}
	// End the receiver through its own socket path once it is listening.
	select {
	case <-ended:
	case <-time.After(2 * time.Second):
	}
}
