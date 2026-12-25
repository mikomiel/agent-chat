package receiver

import (
	"math"
	"math/rand/v2"
	"os"
	"path/filepath"
)

// The rejoin policy (lib/policy.js), a mirror of agent_chat/contract.py.
var (
	rejoinCodes     = set("STALE_INSTANCE", "SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN")
	joinRejoinCodes = set("BINDING_CONFLICT", "INSTANCE_LIMIT")
	// A brief outage on a heartbeat or a pending read keeps the binding: the next tick is the retry.
	briefOutage = set("SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN")
	// The codes after which a join keeps its boot id (lib/boot.js).
	keepBoot = set("REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "BINDING_CONFLICT", "INSTANCE_LIMIT")
)

const (
	backoffBaseMS  = 5_000
	backoffCapMS   = 120_000
	episodeMS      = 7_200_000
	rejoinsPerHour = 3
	budgetWindowMS = 3_600_000
)

type rejoinPolicy struct {
	episode   float64 // 0 while there is no episode
	attempt   int
	completed []float64
}

func (p *rejoinPolicy) trim(now float64) {
	for len(p.completed) > 0 && p.completed[0] < now-budgetWindowMS {
		p.completed = p.completed[1:]
	}
}

// next returns the delay before the next join, or the code that ends the retries.
func (p *rejoinPolicy) next(now float64) (float64, string) {
	if p.episode == 0 {
		p.episode = now
	}
	p.trim(now)
	if len(p.completed) >= rejoinsPerHour {
		return 0, "REJOIN_BUDGET"
	}
	delay := min(backoffCapMS, backoffBaseMS*math.Pow(2, float64(p.attempt))) * (0.5 + 0.5*rand.Float64())
	if now+delay >= p.episode+episodeMS {
		return 0, "REJOIN_WINDOW"
	}
	p.attempt++
	return delay, ""
}

func (p *rejoinPolicy) expired(now float64) bool { return p.episode != 0 && now-p.episode >= episodeMS }

func (p *rejoinPolicy) succeeded(now float64) {
	if p.episode != 0 {
		p.completed = append(p.completed, now)
	}
	p.trim(now)
	p.episode, p.attempt = 0, 0
}

// joinAttempt is one worker and its boot id. All fields but `closed` are under the receiver's lock.
type joinAttempt struct {
	id     string
	worker Worker
	kept   bool          // its join is unconfirmed, so the next one repeats its id
	closed chan struct{} // the worker has ended
}

func (a *joinAttempt) ended() bool {
	select {
	case <-a.closed:
		return true
	default:
		return false
	}
}

func bindingFile(directory, id string) string { return filepath.Join(directory, id+".json") }

// clear removes the binding file of an attempt that has ended and whose id is not used again.
func (a *joinAttempt) clear(directory string) {
	if a != nil && !a.kept && a.ended() {
		os.Remove(bindingFile(directory, a.id))
	}
}
