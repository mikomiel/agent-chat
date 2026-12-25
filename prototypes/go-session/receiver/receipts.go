package receiver

import "slices"

// The offer and mark state of sender receipts (lib/receipts.js). Under the receiver's lock.
const (
	receiptsPollMS   = 5_000
	receiptsMaxAgeMS = 2 * receiptsPollMS
	maxOffer         = 10
	maxMark          = 50
	seenLimit        = 200
)

const (
	inFlight = iota
	shownRow
	markedRow
)

type receiptEntry struct {
	id     string
	status int
}

type receiptState struct {
	polledAt float64
	unmuted  bool // the latest flag that any answer carried was `false`
	entries  []receiptEntry
}

func (s *receiptState) due(now float64) bool {
	return !(now >= s.polledAt) || now-s.polledAt >= receiptsPollMS
}

func (s *receiptState) muteSeen(answer object) {
	if muted, ok := answer["muted"]; ok {
		s.unmuted = muted == false
	}
}

func (s *receiptState) showable(at, now float64) bool {
	return s.unmuted && now-at >= 0 && now-at <= receiptsMaxAgeMS
}

func (s *receiptState) offer(answer object) []any {
	list, _ := answer["receipts"].([]any)
	open := 0
	known := map[string]bool{}
	for _, e := range s.entries {
		known[e.id] = true
		if e.status != markedRow {
			open++
		}
	}
	if answer["muted"] != false || open >= seenLimit {
		return nil
	}
	rows := []any{}
	for _, item := range list {
		row, _ := item.(object)
		id := str(row["id"])
		if !isUUID(id) || known[id] {
			continue
		}
		known[id] = true
		if rows = append(rows, row); len(rows) == maxOffer {
			break
		}
	}
	return rows
}

// advance moves each id up to `status`, never down, and adds one that is not tracked.
func (s *receiptState) advance(ids []string, status int) {
	for _, id := range ids {
		at := slices.IndexFunc(s.entries, func(e receiptEntry) bool { return e.id == id })
		if at < 0 {
			s.entries = append(s.entries, receiptEntry{id, status})
		} else {
			s.entries[at].status = max(s.entries[at].status, status)
		}
	}
	extra := len(s.entries) - seenLimit
	s.entries = slices.DeleteFunc(s.entries, func(e receiptEntry) bool {
		if e.status != markedRow || extra <= 0 {
			return false
		}
		extra--
		return true
	})
}

func (s *receiptState) release(ids []string) {
	s.entries = slices.DeleteFunc(s.entries, func(e receiptEntry) bool {
		return e.status == inFlight && slices.Contains(ids, e.id)
	})
}

func (s *receiptState) toMark() []string {
	ids := []string{}
	for _, e := range s.entries {
		if e.status == shownRow && len(ids) < maxMark {
			ids = append(ids, e.id)
		}
	}
	return ids
}

func (s *receiptState) mark(ids []string) {
	for i, e := range s.entries {
		if e.status == shownRow && slices.Contains(ids, e.id) {
			s.entries[i].status = markedRow
		}
	}
}
