package receiver

import (
	"slices"
	"time"
)

// This file is integrations/shared/receipts.js: which receipts the receiver shows, and which it then marks as delivered.
const (
	receiptsPoll   = 5 * time.Second  // the shortest time between two polls of the feed
	receiptsMaxAge = 2 * receiptsPoll // the oldest that a notice may be at its output
	maxOffer       = 10               // the most rows of one offer
	maxMark        = 50               // the most ids of one mark
	seenLimit      = 200              // the most ids that a state keeps
)

type receiptStatus int

// An id only moves down this list.
const (
	receiptInFlight receiptStatus = iota // output, not yet confirmed
	receiptShown                         // confirmed, not yet marked
	receiptMarked
)

type receiptEntry struct {
	id     string
	status receiptStatus
}

// receiptState is the receipts state of one session. The zero value has polled nothing and shows nothing. Each time is a
// reading of the wall clock: Go's monotonic clock stops in a suspend, and a notice would then look younger than it is.
type receiptState struct {
	polledAt time.Time
	unmuted  bool // the latest flag that the server sent was "not muted"
	entries  []receiptEntry
}

// wallSince is the wall-clock time from start to now, without the monotonic readings.
func wallSince(start, now time.Time) time.Duration { return now.Round(0).Sub(start.Round(0)) }

// due says whether a poll is due: none was made, the last one is old enough, or the clock went back.
func (s *receiptState) due(now time.Time) bool {
	since := wallSince(s.polledAt, now)
	return s.polledAt.IsZero() || since < 0 || since >= receiptsPoll
}

// polled records a poll before the request, so a failed request keeps the cadence.
func (s *receiptState) polled(now time.Time) { s.polledAt = now }

// muteSeen records the flag of an answer. Give true for a flag that the answer does not carry.
func (s *receiptState) muteSeen(muted bool) { s.unmuted = !muted }

// showable says whether a notice staged at that time may be output now. A mute that lands after the last answer is not seen.
func (s *receiptState) showable(stagedAt, now time.Time) bool {
	age := wallSince(stagedAt, now)
	return s.unmuted && age >= 0 && age <= receiptsMaxAge
}

// offer returns the rows of an answer that may be shown now, oldest first. It offers nothing while seenLimit ids wait for
// their output or a mark.
func (s *receiptState) offer(muted bool, rows []receiptRow) []receiptRow {
	known := make(map[string]bool, len(s.entries))
	waiting := 0
	for _, e := range s.entries {
		known[e.id] = true
		if e.status != receiptMarked {
			waiting++
		}
	}
	if muted || waiting >= seenLimit {
		return nil
	}
	var offered []receiptRow
	for _, row := range rows {
		if len(offered) == maxOffer {
			break
		}
		if isUUID(row.ID) && !known[row.ID] {
			known[row.ID] = true
			offered = append(offered, row)
		}
	}
	return offered
}

// issue records an output that is not yet confirmed: the ids are not offered again.
func (s *receiptState) issue(ids []string) { s.advance(ids, receiptInFlight) }

// confirm records a confirmed output: the ids wait for a mark.
func (s *receiptState) confirm(ids []string) { s.advance(ids, receiptShown) }

// advance moves each id to status, never back, adds an unknown one, and forgets the oldest marked ids above seenLimit.
func (s *receiptState) advance(ids []string, status receiptStatus) {
	for _, id := range ids {
		if at := slices.IndexFunc(s.entries, func(e receiptEntry) bool { return e.id == id }); at >= 0 {
			s.entries[at].status = max(s.entries[at].status, status)
		} else {
			s.entries = append(s.entries, receiptEntry{id, status})
		}
	}
	extra := len(s.entries) - seenLimit
	s.entries = slices.DeleteFunc(s.entries, func(e receiptEntry) bool {
		if extra <= 0 || e.status != receiptMarked {
			return false
		}
		extra--
		return true
	})
}

// release records an output that was never confirmed: the ids in flight may be offered again.
func (s *receiptState) release(ids []string) {
	s.entries = slices.DeleteFunc(s.entries, func(e receiptEntry) bool {
		return e.status == receiptInFlight && slices.Contains(ids, e.id)
	})
}

// toMark returns the ids of the next mark, oldest first: only ids whose output was confirmed.
func (s *receiptState) toMark() []string {
	var ids []string
	for _, e := range s.entries {
		if e.status == receiptShown && len(ids) < maxMark {
			ids = append(ids, e.id)
		}
	}
	return ids
}

// marked records that the server took a mark. The ids stay, so a late feed does not show them twice.
func (s *receiptState) marked(ids []string) {
	for i, e := range s.entries {
		if e.status == receiptShown && slices.Contains(ids, e.id) {
			s.entries[i].status = receiptMarked
		}
	}
}
