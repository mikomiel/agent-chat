package receiver

import (
	"errors"
	"slices"
	"time"
)

// This file is integrations/shared/policy.js, the mirror of the rejoin policy in agent_chat/contract.py.
const (
	rejoinBackoffBase  = 5 * time.Second
	rejoinBackoffCap   = 2 * time.Minute
	rejoinJitterMin    = 0.5
	rejoinEpisode      = 2 * time.Hour
	rejoinsPerHour     = 3
	rejoinBudgetWindow = time.Hour
)

var (
	rejoinCodes = []string{"STALE_INSTANCE", "SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"}
	// Only a join may retry these: another instance holds the session, or there is no free place. Both end by themselves.
	joinRejoinCodes = []string{"BINDING_CONFLICT", "INSTANCE_LIMIT"}

	errRejoinBudget    = errors.New("REJOIN_BUDGET")
	errRejoinWindow    = errors.New("REJOIN_WINDOW")
	errLifecycleFailed = errors.New("CHAT_LIFECYCLE_FAILED")
)

// rejoinPolicy says when a lost session joins again. The zero value is ready. Each time is a reading of the wall clock.
type rejoinPolicy struct {
	episode   time.Time // the start of the outage, zero while there is none
	attempt   int
	completed []time.Time // the rejoins that count against the budget
}

// next returns the wait before the next join, or the error that ends the retries. random is in [0, 1).
func (p *rejoinPolicy) next(code string, now time.Time, random float64) (time.Duration, error) {
	if !slices.Contains(rejoinCodes, code) && !slices.Contains(joinRejoinCodes, code) {
		return 0, errLifecycleFailed
	}
	if p.episode.IsZero() {
		p.episode = now
	}
	p.forget(now)
	if len(p.completed) >= rejoinsPerHour {
		return 0, errRejoinBudget
	}
	// The shift is bounded, so a long episode does not overflow it.
	backoff := min(rejoinBackoffCap, rejoinBackoffBase<<min(p.attempt, 10))
	delay := time.Duration(float64(backoff) * (rejoinJitterMin + (1-rejoinJitterMin)*random))
	if wallSince(p.episode, now)+delay >= rejoinEpisode {
		return 0, errRejoinWindow
	}
	p.attempt++
	return delay, nil
}

// check is for the start of a scheduled retry: a late timer must not let it outlive its episode.
func (p *rejoinPolicy) check(now time.Time) error {
	if !p.episode.IsZero() && wallSince(p.episode, now) >= rejoinEpisode {
		return errRejoinWindow
	}
	return nil
}

// succeeded ends the episode. The first join of a session has no episode, so it does not count against the budget.
func (p *rejoinPolicy) succeeded(now time.Time) {
	if !p.episode.IsZero() {
		p.completed = append(p.completed, now)
	}
	p.forget(now)
	p.episode, p.attempt = time.Time{}, 0
}

// forget drops the rejoins that have left the budget window, up to the first one that has not.
func (p *rejoinPolicy) forget(now time.Time) {
	for len(p.completed) > 0 && wallSince(p.completed[0], now) > rejoinBudgetWindow {
		p.completed = p.completed[1:]
	}
}
