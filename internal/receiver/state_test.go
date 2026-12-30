package receiver

import (
	"errors"
	"fmt"
	"math"
	"slices"
	"testing"
	"time"
)

// The cases of the receipts, policy and reservation suites in integrations/shared.

var start = time.UnixMilli(1_000_000)

func rowsOf(first, last int) []receiptRow {
	var rows []receiptRow
	for i := first; i <= last; i++ {
		rows = append(rows, receiptRow{ID: fmt.Sprintf("00000000-0000-4000-8000-%012d", i)})
	}
	return rows
}

func idsOf(rows []receiptRow) []string {
	var ids []string
	for _, row := range rows {
		ids = append(ids, row.ID)
	}
	return ids
}

func ids(first, last int) []string { return idsOf(rowsOf(first, last)) }

func wantIDs(t *testing.T, what string, got, want []string) {
	t.Helper()
	if !slices.Equal(got, want) {
		t.Errorf("%s: got %q, want %q", what, got, want)
	}
}

func TestReceiptsClock(t *testing.T) {
	var s receiptState
	if !s.due(start) {
		t.Error("the first poll is not due")
	}
	s.polled(start)
	for _, c := range []struct {
		after         time.Duration
		due, showable bool
	}{
		{-time.Millisecond, true, false},
		{0, false, true},
		{receiptsPoll - 1, false, true},
		{receiptsPoll, true, true},
		{receiptsMaxAge, true, true},
		{receiptsMaxAge + 1, true, false},
	} {
		s.muteSeen(false)
		if got := s.due(start.Add(c.after)); got != c.due {
			t.Errorf("due after %v: got %v", c.after, got)
		}
		if got := s.showable(start, start.Add(c.after)); got != c.showable {
			t.Errorf("showable after %v: got %v", c.after, got)
		}
		s.muteSeen(true)
		if s.showable(start, start.Add(c.after)) {
			t.Errorf("a muted session shows a notice after %v", c.after)
		}
	}
	if new(receiptState).showable(start, start) {
		t.Error("a session without a flag shows a notice")
	}
}

func TestReceiptsOffer(t *testing.T) {
	var s receiptState
	wantIDs(t, "the first ten", idsOf(s.offer(false, rowsOf(1, 30))), ids(1, 10))
	wantIDs(t, "muted", idsOf(s.offer(true, rowsOf(1, 2))), nil)
	mixed := slices.Concat([]receiptRow{{}, {ID: "nope"}, {ID: "AAAAAAAA-0000-4000-8000-000000000001"}}, rowsOf(4, 5), rowsOf(4, 6))
	wantIDs(t, "ids that are not valid or repeat", idsOf(s.offer(false, mixed)), ids(4, 6))

	s.issue(ids(1, 1))
	s.confirm(ids(2, 3))
	s.marked(ids(3, 3))
	wantIDs(t, "tracked ids", idsOf(s.offer(false, rowsOf(1, 4))), ids(4, 4))
	s.release(ids(1, 4))
	wantIDs(t, "only an id in flight is released", idsOf(s.offer(false, rowsOf(1, 4))), slices.Concat(ids(1, 1), ids(4, 4)))
}

func TestReceiptsMark(t *testing.T) {
	var s receiptState
	s.issue(ids(1, 2))
	wantIDs(t, "output that is not confirmed", s.toMark(), nil)
	s.marked(ids(1, 1))
	s.confirm(ids(2, 2))
	s.confirm(slices.Concat(ids(3, 3), ids(1, 1)))
	wantIDs(t, "oldest first", s.toMark(), ids(1, 3))
	s.issue(ids(1, 3))
	wantIDs(t, "a late issue", s.toMark(), ids(1, 3))
	s.marked(ids(1, 2))
	s.confirm(ids(1, 2))
	wantIDs(t, "a late confirmation", s.toMark(), ids(3, 3))

	s = receiptState{}
	s.confirm(ids(1, 120))
	wantIDs(t, "one mark", s.toMark(), ids(1, maxMark))
}

func TestReceiptsLimit(t *testing.T) {
	var s receiptState
	s.confirm(ids(1, seenLimit))
	wantIDs(t, "an offer at the limit", idsOf(s.offer(false, rowsOf(900, 900))), nil)
	s.confirm(ids(201, 205))
	if len(s.entries) != seenLimit+5 {
		t.Errorf("%d entries: an id that waits for a mark is forgotten", len(s.entries))
	}
	s.marked(ids(2, 11))
	wantIDs(t, "an offer below the limit", idsOf(s.offer(false, rowsOf(900, 900))), ids(900, 900))
	s.issue(ids(900, 900))
	var kept []string
	for _, e := range s.entries {
		kept = append(kept, e.id)
	}
	wantIDs(t, "the oldest marked ids are forgotten", kept, slices.Concat(ids(1, 1), ids(8, 205), ids(900, 900)))
}

func TestRejoinBackoff(t *testing.T) {
	var p rejoinPolicy
	now := start
	for i, seconds := range []time.Duration{5, 10, 20, 40, 80, 120, 120} {
		low := p
		if wait, err := low.next("INSTANCE_LIMIT", now, 0); err != nil || wait != seconds*time.Second/2 {
			t.Errorf("shortest wait %d: got %v, %v", i, wait, err)
		}
		wait, err := p.next("INSTANCE_LIMIT", now, 1)
		if err != nil || wait != seconds*time.Second {
			t.Errorf("longest wait %d: got %v, %v", i, wait, err)
		}
		now = now.Add(wait)
	}
	p.attempt = 1000
	if wait, err := p.next("STALE_INSTANCE", now, 1); err != nil || wait != rejoinBackoffCap {
		t.Errorf("a late attempt: got %v, %v", wait, err)
	}
}

func TestRejoinWindow(t *testing.T) {
	var p rejoinPolicy
	next := func(after time.Duration) error {
		_, err := p.next("STALE_INSTANCE", start.Add(after), 0)
		return err
	}
	if err := p.check(start.Add(24 * time.Hour)); err != nil {
		t.Errorf("without an episode: %v", err)
	}
	if err := next(0); err != nil {
		t.Fatal(err)
	}
	if err := next(rejoinEpisode - time.Second); !errors.Is(err, errRejoinWindow) {
		t.Errorf("a wait that crosses the end: %v", err)
	}
	if err := p.check(start.Add(rejoinEpisode - 1)); err != nil {
		t.Errorf("before the end: %v", err)
	}
	if err := p.check(start.Add(rejoinEpisode)); !errors.Is(err, errRejoinWindow) {
		t.Errorf("at the end: %v", err)
	}
	p.succeeded(start.Add(rejoinEpisode))
	if wait, err := p.next("STALE_INSTANCE", start.Add(rejoinEpisode), 0); err != nil || wait != rejoinBackoffBase/2 {
		t.Errorf("after a success: %v, %v", wait, err)
	}
}

func TestRejoinBudget(t *testing.T) {
	var p rejoinPolicy
	p.succeeded(start) // the first join
	for range rejoinsPerHour {
		if _, err := p.next("STALE_INSTANCE", start, 0); err != nil {
			t.Fatal(err)
		}
		p.succeeded(start)
	}
	if _, err := p.next("STALE_INSTANCE", start.Add(rejoinBudgetWindow), 0); !errors.Is(err, errRejoinBudget) {
		t.Errorf("inside the window: %v", err)
	}
	if _, err := p.next("STALE_INSTANCE", start.Add(rejoinBudgetWindow+1), 0); err != nil {
		t.Errorf("after the window: %v", err)
	}
	for _, code := range []string{"DELIVERY_BLOCKED", "REGISTRATION_LIMIT", ""} {
		if _, err := new(rejoinPolicy).next(code, start, 0); !errors.Is(err, errLifecycleFailed) {
			t.Errorf("%q: %v", code, err)
		}
	}
}

func TestReservation(t *testing.T) {
	none := math.Inf(-1)
	for _, c := range []struct {
		name                       string
		since0, mono0, since, mono float64
		grant, want                float64
	}{
		{"fine clock", 1_234_560, 50, 1_236_570, 2060, 30_000, 27_980},
		{"coarse clock", 1_234_000, 50, 1_236_000, 2050, 30_000, 27_000},
		{"one coarse reading", 1_234_000, 50, 1_236_010, 2060, 30_000, 27_980},
		{"suspend counts", 10, 0, 60_010, 5, 30_000, -30_010},
		{"largest lag", 10, 0, 510, 2000, 30_000, 29_490},
		{"stuck clock", 10, 0, 510, 2001, 30_000, none},
		{"clock ran back", 10, 0, 9, 5, 30_000, none},
		{"unreadable at the start", math.NaN(), 0, 510, 500, 30_000, none},
		{"unreadable later", 10, 0, math.NaN(), 500, 30_000, none},
		{"monotonic clock unreadable", 10, 0, 510, math.NaN(), 30_000, none},
		{"grant is not a number", 10, 0, 510, 500, math.NaN(), none},
		{"grant is not finite", 10, 0, 510, 500, math.Inf(1), none},
	} {
		t.Run(c.name, func(t *testing.T) {
			since, mono := c.since0, c.mono0
			r := startReservation(func() float64 { return since }, func() float64 { return mono })
			since, mono = c.since, c.mono
			if got := r.left(c.grant); got != c.want {
				t.Errorf("got %v, want %v", got, c.want)
			}
		})
	}
}
