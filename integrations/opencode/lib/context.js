// The binding context of one OpenCode session: the keyed instruction entry that carries the SessionYard binding, and the
// repair that keeps it there. This object reads no session state and sends no input to the session. The session reads
// chat through the SessionYard tools, on its own turns.
//
// A compaction may drop the binding entry, and a lost event stream may have hidden one. Every compaction signal
// (`started`, `ended`, `failed`) and every stream gap owes a read-back of the entry. An event can arrive twice or late;
// a repeat only owes an idempotent read-back again, so no order is kept.
//
// A READ-BACK IS A REPAIR OWED UNTIL IT SUCCEEDS, NEVER A VERDICT. It puts the entry back when it is gone. A host call
// that fails, an entry that cannot be confirmed and a check that was overtaken all leave the obligation owed. Whoever
// drives the repair asks again through `repair()`: the manager at each event of the session. Nothing here turns chat
// off: a session whose entry cannot be restored keeps the owed repair and heals when the host answers again.
//
// EVERY HEARTBEAT TICK READS THE ENTRY BACK (`refresh()`). An entry can change with no signal this object sees: a
// compaction that ends inside a stream gap, after a put; a removal or put that lands after its time limit, after this
// context closed; a host that answers again after a failed check. A tick owes the read-back again, without moving the
// epoch, so whatever happened to the entry gets a repair attempt at the next tick. It costs one list per tick, and a put
// only when the entry is wrong. Only the join's own publish (`context()`) rejects, and its caller decides what a failed
// join means. It rejects for a put that fails, a binding that was withdrawn or replaced, and a confirming list that is
// still current and does not hold the text. A confirming list that a newer gap or compaction signal overtook is a stale
// read: the publish ends without proof, the repair stays owed, and the join is not a failure.
//
// A BINDING IS PROVED, OR NOT, AT THE MOMENT SOMEONE ASKS (`proved()`). A confirmed publish and a completed read-back
// each prove the binding at the generation and epoch they began in, whoever started them. Any later signal, gap, or new
// or withdrawn binding takes the proof back, and so does a read of the entry that is still current and does not find it.
// The lifecycle asks it synchronously when it is about to send a join's first heartbeat.
//
// A SESSION THAT IS GONE IS REPORTED, NOT REPAIRED. Every instruction-entry call first reads the session, so the tick's
// read-back of a deleted session fails with `Session.NotFoundError`. A call that answers with it tells `onMissing`, and
// the owner ends the session's chat. The call itself stays a failed call, as any other. The answer is evidence about the
// session, so it counts after the call's time limit and after this context was disposed. A rejoin after a backoff asks
// once more before it starts a worker (`probe()`), since a deletion can happen during the wait.
//
// ONE CURRENCY RULE. A read-back is for one obligation and one binding. It proves the binding only while chat is open
// and on, no newer gap or compaction signal has been applied, and no `context()` call has withdrawn or replaced the
// binding. It asks that after every host call it awaits and before the next one, and before it proves. Before its first
// host call it also asks that the obligation is still owed: a check queued behind a publish that discharged it makes no
// call. A confirmed `context()` publish discharges the obligation under the same rule. With nothing published there is
// nothing to read, so the obligation stays owed until a publish is confirmed.
//
// EVERY HOST CALL HAS A TIME LIMIT (`CALL_TIMEOUT_MS`). A call that never answers would hold the serial queue for ever,
// and with it every later publish, repair and removal. A call that runs out of time counts as a failed call: a check
// proves nothing and stays owed, a publish rejects, and a removal is not an error. The host is not told to stop the
// call, so it may still land. While this context is open, a put or a removal that lands late owes the read-back again.
// Once it is closed or turned off, nothing here touches the entry again: a cleanup outside the queue would race the next
// owner's own publish. A removal that lands after the next owner's publish deletes that binding until the next owner's
// read-back puts it back. A put that lands after the removal that followed a failed join leaves a stale entry. The time limit
// trades a call that can hang for a call that can land late. A late write of an ended context is told to `onLateWrite`, so
// that the context that holds the session now, if there is one, takes its proof back and reads the entry again.
//
// WHY A PUT AT THE WRONG TIME IS HARMLESS. A put is never the last word. Every signal that can invalidate the entry
// owes the read-back again when it is applied (`owe`). So a put or a proof that landed just before such a signal was
// applied is owed again and read back after it. A withdrawn binding's removal runs on the same serial queue as every
// put, so it always lands behind a put that is already issued, and a check begun for a withdrawn binding makes no call
// at all.
import { BINDING_KEY } from "./channel.js"

const COMPACTION = new Set(["session.compaction.started", "session.compaction.ended", "session.compaction.failed"])

// The longest one instruction-entry call may take before it counts as failed.
export const CALL_TIMEOUT_MS = 10_000

const contextFailure = () => Object.assign(new Error("CHAT_CONTEXT_UNAVAILABLE"), { code: "CHAT_CONTEXT_UNAVAILABLE" })

// The host's definite answer that a session does not exist. Every instruction-entry call first reads the session, and
// that read fails with the core's `Session.NotFoundError`, tagged and naming the session; the HTTP `SessionNotFoundError`
// is only its server mapping. The published plugin types leave this failure `unknown`, so the shape is read from the
// upstream source (see README). Any other failure says nothing about the session.
export const isMissing = (error, sessionID) => error?._tag === "Session.NotFoundError" && error.sessionID === sessionID

// `onMissing` is told whenever a call is answered with the session's own not-found, in time or late, and while this
// context is open or not. `onLateWrite` is told when a put or a removal is answered after its time limit and after this
// context ended. Its owner decides what each means.
export function createContext(ctx, sessionID, {
  setTimeoutImpl = setTimeout,
  clearTimeoutImpl = clearTimeout,
  onMissing = () => {},
  onLateWrite = () => {},
} = {}) {
  let closed = false
  let disabled = false
  let unverified = false // a compaction signal or a gap was applied, and the binding entry has not been read back since
  let compactions = 0 // signals and gaps applied so far: a read-back that began before the latest one proves nothing
  let verifying = null // the `compactions` value of the read-back queued or running now: one at a time per obligation
  let running = null // the promise of that read-back; it includes the follow-up that a tick asked for
  let asks = 0 // heartbeat ticks so far: a check that a tick overlapped after its reads began asks once more
  let generation = 0 // `context()` calls so far: a read-back made for an earlier call is for a binding that is gone
  let published = null // the binding text the entry should hold now
  let proven = null // { binding, epoch } of the binding that a confirmed publish or a read-back last proved
  let contextQueue = Promise.resolve()

  // The entry may have changed behind any earlier proof. The read-back is owed, and the epoch moves so that a check
  // begun earlier proves nothing and `repair()` asks again.
  function owe() {
    unverified = true
    compactions += 1
  }

  // Context operations run one at a time, in order, so a clear never overtakes a publish.
  function queued(operation) {
    const run = contextQueue.then(operation, operation)
    contextQueue = run.catch(() => {})
    return run
  }

  // One instruction-entry call, with a time limit: a call that never answers must not hold the queue for ever. A call
  // that runs out of time counts as a failed call. The host is not told to stop it, so it may still land. A put or a
  // removal that lands late can overwrite or delete a newer binding, and the read-back is owed again. A read changes
  // nothing.
  function call(name, input) {
    return new Promise((resolve, reject) => {
      let over = false
      const timer = setTimeoutImpl(() => { over = true; reject(contextFailure()) }, CALL_TIMEOUT_MS)
      const answer = settle => value => {
        if (over) {
          if (name === "list") return
          if (!closed && !disabled) owe()
          else try { onLateWrite() } catch { /* advisory */ }
          return
        }
        clearTimeoutImpl(timer)
        settle(value)
      }
      const failed = answer(reject)
      new Promise(begin => begin(ctx.session.instructions.entry[name](input))).then(answer(resolve), error => {
        // The heartbeat tick reads the entry, so a session deleted with no event seen is found here, within a tick. The
        // answer is evidence about the session, not about this call: it counts after the time limit and after this
        // context was disposed. The limit only releases the queue.
        if (isMissing(error, sessionID)) { try { onMissing() } catch { /* advisory */ } }
        failed(error)
      })
    })
  }

  async function holds(text) {
    const entries = await call("list", { sessionID })
    return Array.isArray(entries) && entries.some(entry => entry?.key === BINDING_KEY && entry.value === text)
  }

  // The currency rule: is the work begun at epoch `mark` for binding `binding` still the work that is wanted? Everything
  // that can change across an await is in it: a compaction signal or a gap, a withdrawn or replaced binding, and a chat
  // that was closed or disabled.
  const currentAt = (mark, binding) => () => !closed && !disabled && compactions === mark && generation === binding

  // Put the entry and confirm it. A put is made only while the work is still wanted, and that is asked before every put,
  // the first included: a publish queued behind a slow removal may start after its binding was torn down, and a retired
  // context must not write. `current` false ends a repair with false, and `wanted` false (the binding was withdrawn,
  // replaced or torn down) fails a join's publish, so a stale binding is never written over a newer one.
  // `current` is also asked after the put and after a negative confirming list: false stops there, and the result is
  // false. A signal that overtook the read makes that answer stale, so it is not a failure and proves nothing.
  // A put that left no entry throws: the caller decides what that means.
  // A put of an earlier owner that ran out of time can land between this put and its confirming list, so a confirmation
  // that finds other text puts once more before it fails.
  async function publish(text, { current = () => true, wanted = () => true } = {}) {
    for (let attempt = 0; ; attempt += 1) {
      if (!current()) return false
      if (!wanted()) throw contextFailure()
      await call("put", { sessionID, key: BINDING_KEY, value: text })
      if (!current()) return false
      // The surface is experimental.
      if (await holds(text)) return true
      if (!current()) return false
      if (attempt >= 1) throw contextFailure()
    }
  }

  const remove = () => call("remove", { sessionID, key: BINDING_KEY })

  // For a session that this package refuses: removes the binding entry that the host copied from another session. A session
  // with no such entry, as every plain child is, gets one read and no write. It rejects when a call fails or runs out of time.
  async function removeInherited() {
    const entries = await call("list", { sessionID })
    if (!Array.isArray(entries)) throw contextFailure()
    if (entries.some(entry => entry?.key === BINDING_KEY)) await remove()
  }

  // Publish the binding text, replacing any earlier one under the same key; null removes it. Rejects when the
  // entry cannot be confirmed: the caller then turns this session's chat off. A removal that fails is not an error:
  // a stale entry names an instance file that is no longer valid, and the next publish replaces it.
  function context(text) {
    if (closed) return Promise.resolve()
    if (text === null) {
      published = null
      generation += 1
      return queued(() => remove().catch(() => {}))
    }
    if (typeof text !== "string" || !text) return Promise.reject(contextFailure())
    published = text
    generation += 1
    const binding = generation
    return queued(async () => {
      const mark = compactions
      const current = currentAt(mark, binding) // from the start of this publish to its confirmation
      const wanted = () => !closed && !disabled && generation === binding
      // Only the epoch ends it early, with false: a confirming list that a newer signal overtook is not a failure, and the
      // full rule below then fails too, so the repair stays owed.
      try { await publish(text, { current: () => compactions === mark, wanted }) } catch { throw contextFailure() }
      // A confirmed put is a read-back of this binding, when nothing has overlapped it.
      if (current()) {
        unverified = false
        proven = { binding, epoch: mark }
      }
    })
  }

  // A compaction signal owes the read-back.
  function observe(event) {
    if (closed || disabled || !event || typeof event !== "object") return
    if (COMPACTION.has(event.type)) owe()
  }

  // The event stream broke or restarted: events may be missing, so a compaction may have ended unseen. The read-back
  // is owed now. A compaction can still end inside the gap after the read-back; the next tick reads the entry again.
  function reset() {
    owe()
  }

  // True while a read-back is owed: a signal or a gap was applied, and no check or confirmed publish has proved the
  // entry since. It reads state only and starts nothing.
  const owed = () => unverified && !closed && !disabled

  // Is this binding proved now? A confirmed publish or a read-back proved it at this generation and epoch, and nothing has
  // moved since: no signal, no gap, no new or withdrawn binding, and no current read that missed the entry. A read-back
  // that is still owed, such as the follow-up a tick asked for while a check ran, may yet miss the entry, so nothing is
  // proved until it ends. The lifecycle asks it at the moment it sends a join's first heartbeat. It reads state only and
  // starts nothing.
  const proved = () => !owed() && !closed && !disabled && proven !== null && proven.binding === generation &&
    proven.epoch === compactions

  // May a read-back start now? Never with nothing published, and one at a time per obligation.
  const askable = () => owed() && published !== null && verifying !== compactions

  // After a compaction signal or a gap: put the entry back when it is gone or changed. Asking when nothing is owed, or
  // while a check for this obligation is running, does nothing. Resolves, and never rejects, with true only when this
  // check proved the binding while it was still current. Every other end resolves false and leaves the obligation
  // owed: the next ask repeats it.
  function repair() {
    if (!askable()) return Promise.resolve(false)
    const mark = compactions
    const binding = generation
    const current = currentAt(mark, binding)
    const text = published
    verifying = mark // one check per obligation at a time
    const done = ok => {
      if (verifying === mark) verifying = null // ended: when still owed, the next ask repeats it
      return ok
    }
    let asked = null
    running = queued(async () => {
      asked = asks
      if (!unverified || !current()) return done(false) // discharged or overtaken while it waited: no host call
      try {
        const found = await holds(text)
        if (!current()) return done(false) // asked before the put, which is made in the same step
        if (!found) proven = null // a current negative read withdraws the proof, before any put; only a confirmation proves again
        if (!found && !await publish(text, { current })) return done(false)
      } catch {
        return done(false) // a failed call proves nothing either way; only `onMissing`, told in `call`, can end the session
      }
      if (!current()) return done(false) // the last host call proves nothing about a binding that has since changed
      proven = { binding, epoch: mark }
      if (asks === asked) unverified = false // a tick that came after the reads began is not answered by them
      return done(true)
    }).then(ok => (asked !== null && asks !== asked && askable() ? repair() : ok))
    return running
  }

  // The heartbeat tick: owe the read-back again and ask for it. The epoch does not move, so a publish in flight still
  // proves. A check that is queued reads after the tick and answers it. A check whose reads already began does not: it
  // runs once more when it ends, so the entry is read after every tick. The tick then settles with that running check, so
  // after the read that answers it, whoever started the check. It resolves false: it made no check of its own.
  function refresh() {
    if (closed || disabled) return Promise.resolve(false)
    unverified = true
    asks += 1
    return verifying === compactions ? running.then(() => false) : repair()
  }

  // One bounded read of the entry list, off the serial queue: a read changes nothing, and a caller that waits for it must
  // not wait behind a slow removal. A session the host no longer has is reported to `onMissing`, as at every call. It
  // never rejects: any other answer, an error and a timeout say nothing, and its caller goes on.
  function probe() {
    if (closed || disabled) return Promise.resolve()
    return call("list", { sessionID }).then(() => {}, () => {})
  }

  // Does the session's binding entry hold the published text right now? The idle hook asks it before it claims anything.
  // One read, off the serial queue like `probe`, that repairs nothing and proves nothing for later. It never rejects: a
  // failed read, a timeout, an absent or different entry, and a binding that was withdrawn or replaced during the read are
  // all false.
  function held() {
    const text = published
    if (closed || disabled || text === null) return Promise.resolve(false)
    return holds(text).then(found => found && !closed && !disabled && published === text, () => false)
  }

  function disable() {
    // Chat-only and per session: the session and the other sessions are untouched.
    disabled = true
  }

  // Disposal: the stale object can never prove or publish again.
  function dispose() {
    closed = true
  }

  return { context, removeInherited, observe, reset, repair, refresh, probe, held, owed, proved, disable, dispose }
}
