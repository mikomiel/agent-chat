// What is left of a delivery reservation, counted on a clock that a suspend does not stop.
//
// The service grants `reservation_ms` and ends it on its own clock, while the host goes on running. A package hands a notice
// over only while that time is not used up. No clock it already had says how much is used: the wall clock is stepped, either
// way, and a monotonic clock stops while the host is suspended, so a notice could leave long after the service closed the
// reservation. The count is made on `since`, a clock that counts a suspend: the host's uptime. A package builds it for the
// platform (`sinceReader` in its lifecycle) and passes it in beside `mono`, its monotonic clock. Both are in milliseconds.
// The wall clock is not read here, and it counts nothing.
//
// `mono` is not part of the count. It checks that `since` runs, because a suspend-aware clock cannot lag the monotonic one by more
// than read jitter and its own steps. Two guards turn a doubt into -Infinity, which every check of a package refuses:
//   1. A stuck `since` (a container file system that answers a constant uptime): `mono` moved more than LAG_MS beyond it.
//   2. A coarse `since` (libuv answers whole seconds when it cannot read /proc/uptime): the margin kept back is a second, not 10 ms.
//
// This file is dependency-free ESM and imports nothing. Packages have no install step, so each package's lib/reservation.js is
// a byte-identical copy of this file and a test in the package fails on a difference. Edit this file, then copy it over each
// lib/reservation.js. The clocks, the margins at each check and the outcomes stay in the package.

/** How far `since` may lag `mono`, in milliseconds: read jitter and one step of `since`, with room. A larger lag is a stuck clock. */
export const LAG_MS = 1_500
/** What is kept back when `since` moves in steps of 10 ms, in milliseconds: a step that was not yet counted. */
export const FINE_MS = 10
/** What is kept back when `since` moves in whole seconds, in milliseconds. */
export const COARSE_MS = 1_000

/**
 * Start counting a reservation. Call it before the claim is sent, so that the claim's own round trip counts: it reads `since`
 * and then `mono`. When the grant has come, `reserve(reservationMs)` returns `left()`. Each call of `left()` reads `since` and
 * then `mono` again and returns what is left of the reservation, in milliseconds, from that start: it keeps no state. It is
 * -Infinity when the reservation or a clock is not a finite number, when `since` ran backwards past the start, and when `since`
 * is stuck. A check of the form `left() <= margin`, or `!(left() > margin)`, then refuses.
 */
export function startReservation({ since, mono }) {
  const since0 = since()
  const mono0 = mono()
  return reservationMs => function left() {
    const sinceNow = since()
    const monoNow = mono()
    const used = sinceNow - since0
    const monoUsed = monoNow - mono0
    if (!Number.isFinite(reservationMs) || !Number.isFinite(used) || !Number.isFinite(monoUsed) || used < 0) return -Infinity
    if (monoUsed > used + LAG_MS) return -Infinity
    return reservationMs - used - (since0 % 1000 === 0 && sinceNow % 1000 === 0 ? COARSE_MS : FINE_MS)
  }
}
