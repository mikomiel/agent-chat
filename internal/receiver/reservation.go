package receiver

import "math"

// This file is integrations/shared/reservation.js. All values are milliseconds, as float64: the suspend-aware clock crosses
// the hook socket in that form.
const (
	reservationLagMS    = 1_500 // how far since may lag mono; a larger lag is a stuck clock
	reservationFineMS   = 10    // what is kept back when since moves in steps of 10 ms
	reservationCoarseMS = 1_000 // what is kept back when since moves in whole seconds
)

// reservation counts what is left of a delivery reservation. since counts time in suspend; mono is the monotonic clock, and it
// only checks that since runs. A clock that cannot be read returns NaN.
type reservation struct {
	since, mono   func() float64
	since0, mono0 float64
}

// startReservation reads both clocks. Call it before the claim is sent, so that the round trip of the claim counts.
func startReservation(since, mono func() float64) reservation {
	return reservation{since: since, mono: mono, since0: since(), mono0: mono()}
}

// left returns what is left of a grant of that length, or -Inf when a clock is unreadable, ran back or stands still. Refuse a
// delivery with left <= margin.
func (r reservation) left(grantMS float64) float64 {
	now := r.since()
	used, monoUsed := now-r.since0, r.mono()-r.mono0
	if !finite(grantMS) || !finite(used) || !finite(monoUsed) || used < 0 || monoUsed > used+reservationLagMS {
		return math.Inf(-1)
	}
	margin := float64(reservationFineMS)
	if math.Mod(r.since0, 1000) == 0 && math.Mod(now, 1000) == 0 {
		margin = reservationCoarseMS
	}
	return grantMS - used - margin
}

func finite(n float64) bool { return !math.IsNaN(n) && !math.IsInf(n, 0) }
