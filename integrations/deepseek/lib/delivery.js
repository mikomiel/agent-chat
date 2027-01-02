// The DSH native half of one SessionYard lifecycle: eligibility, the stop latch,
// Plan Mode, the optional native title and the delivery fence.
//
// THE FENCE. JavaScript is single-threaded, so one synchronous block can check
// and steer:
//   1. refused states clear, status idle, nextTurn empty, nextStep empty or holding
//      only DSH's own Plan Mode notices (`isPlanModeNotice`);
//   2. agent.runMaintenance takes DSH's true idle phase (`admit`), and inside it
//      agent.steer parks one message with source `plugin:agent-chat` and a
//      metadata-only payload. The task ends at once, and DSH then runs the turn
//      that claims it;
//   3. post-check: status running, or the claim event for that id has fired;
//   4. otherwise agent.inbox.remove(id) and report deferred.
// `handed` comes only from the `agent/inbox/claimed` event for that message id.
// Idle status alone is not enough: another maintenance task reads `idle` too. A
// steer made then is only parked, and it leaves the task a wake that no removal
// withdraws, so DSH would run a turn for a parked notice alone. `runMaintenance`
// throws before anything is parked while a turn or another task owns the agent.
// A harness that calls a task late, or that still holds the phase after the call,
// would open the same gap, so an empty task goes first and such a harness is
// refused before anything is parked.
//
// Plan Mode is read from the client-visible `plan` projection, never from the
// `planMode` service: the Standard preset mounts that service in an isolated
// realm, so a plugin at the root scope sees `undefined` and would classify
// every agent as unclassifiable.
import { randomUUID } from "node:crypto"
import { CHAT_PREFIX, MAX_CONTEXT_BYTES } from "./channel.js"

export const CHAT_SOURCE_KIND = "plugin:agent-chat"
const HANDOFF_TIMEOUT_MS = 5000
const RELEASED = new Error("the admission is over") // ends the task of `admit`; nothing failed
const MAX_ATTEMPTS = 128
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/
const BIDI = /[\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g

// agent_chat.models.Heartbeat: <=128 characters, <=512 UTF-8 bytes, no control
// or bidirectional characters, trimmed. An unusable advisory title is omitted.
export function normalizeTitle(value) {
  if (typeof value !== "string") return undefined
  const cleaned = value.toWellFormed().replace(/[\u0000-\u001f\u007f-\u009f]/g, " ").replace(BIDI, "").replace(/\s+/g, " ").trim()
  if (!cleaned) return undefined
  let out = ""
  let characters = 0
  for (const character of cleaned) {
    if (characters >= 128 || Buffer.byteLength(out + character, "utf8") > 512) break
    out += character
    characters += 1
  }
  return out.trim() || undefined
}

// DSH's own Plan Mode notice: "The user switched this session to plan mode." or "... back to the default mode.". The plan-mode
// service parks it in the next-step inbox with `agent.inject`, which starts no turn, for a Plan Mode switch that the operator
// makes while the agent is idle. The turn that a delivery's `agent.steer` starts claims it together with the message, so the
// model reads both, and the notice is not work: it does not make an idle agent busy. `form: "notice"` alone proves nothing,
// because other DSH services park notices of their own kind. Only this exact source pair counts, and an item that cannot be
// read is not one. DSH parks plain, deep-frozen data, so each value is read as an own data property: an accessor is not such a
// notice, and it is never called, since it could change a slot that was checked before it.
const own = (object, key) => (object !== null && typeof object === "object" ? Object.getOwnPropertyDescriptor(object, key)?.value : undefined)
function isPlanModeNotice(list, index) {
  try {
    const source = own(own(list, index), "source")
    return own(source, "kind") === "plan-mode" && own(source, "form") === "notice"
  } catch { return false }
}

// Whether nothing but such notices is parked in `list`, the message with the id `skip` aside. Each slot is read by its index: a
// hole, an accessor, a slot that cannot be read and an item that the list's iterator would leave out are items that are not
// notices. The id is read as an own data property too, so no getter runs between the status check and the cancel.
function onlyPlanModeNotices(list, skip) {
  for (let index = 0; index < list.length; index += 1) {
    if (skip !== undefined) {
      let id
      try { id = own(own(list, index), "id") } catch { id = undefined }
      if (id === skip) continue
    }
    if (!isPlanModeNotice(list, index)) return false
  }
  return true
}

export function createDelivery(ctx, agent, {
  now = Date.now,
  setTimeoutImpl = setTimeout,
  clearTimeoutImpl = clearTimeout,
} = {}) {
  const binding = Object.freeze({ nativeSessionId: agent.id })
  let closed = false
  let disabled = false
  let stopped = true // every agent starts chat-stopped
  let generation = 0
  let pending = null // at most one in-flight steered message
  let handedId = null // the claim in this turn, until turn/end
  const attempts = new Map()

  function finish(outcome, reason = null) {
    const record = pending
    if (!record) return
    pending = null
    clearTimeoutImpl(record.timer)
    record.resolve({ outcome, reason })
  }

  // Take back an unclaimed steered message. Removable: it never runs, so the
  // refusal is definite (`deferred`, or `failed` when the harness refused the
  // steer itself). Not removable (claimed, gone, or the removal threw): the
  // handover may have happened, so `uncertain`, never retried. `pending` is
  // cleared first so the discard event of our own removal is inert.
  function retract(reason, outcome = "deferred") {
    const record = pending
    if (!record) return
    pending = null
    clearTimeoutImpl(record.timer)
    let removed = false
    try { removed = agent.inbox.remove(record.id) === true } catch { removed = false }
    record.resolve(removed
      ? { outcome, reason }
      : { outcome: "uncertain", reason: "transport_ambiguous" })
  }

  // Invalidate every token captured so far.
  function fence() {
    generation += 1
    retract("stale_binding")
  }

  function latch() {
    stopped = true
    fence()
  }

  function live() {
    try { return ctx.agents.get(agent.id) === agent } catch { return false }
  }

  function current(token) {
    return !closed && token?.binding === binding && live()
  }

  function unchanged(token) {
    return current(token) && token.generation === generation
  }

  const capture = () => Object.freeze({ binding, generation })

  // Plan Mode is the client-visible `plan` projection: { active, pending }.
  // An absent registry, an unregistered unit, a read that throws and a
  // malformed value are unclassifiable, not "off".
  function inPlanMode() {
    const projections = ctx.get("sessionProjections")
    if (!projections || typeof projections.snapshot !== "function") throw new Error("session projections unavailable")
    const plan = projections.snapshot(agent.session, ["plan"]).values?.plan
    if (!plan) throw new Error("plan projection unavailable")
    if (typeof plan.active !== "boolean" || typeof plan.pending !== "boolean") throw new Error("plan projection unreadable")
    return plan.active || plan.pending
  }

  // The roster cannot tell an unclassifiable agent from a stopped one: both
  // report `stopped: true`, `native_state: "unknown"`. Name the cause. It cannot
  // repeat on its own: the `stopped` check returns before the classifier until
  // a Web prompt clears the latch.
  function warnUnclassifiable(error) {
    const cause = String(error?.message ?? error).slice(0, 120)
    try { ctx.logger?.warn?.(`sessionyard: chat stopped for one agent, state unclassifiable (${cause})`) } catch { /* advisory */ }
  }

  // The classification, with no side effect: null means "eligible right now". A state this cannot read is `unknown`, and
  // `failed` carries the cause so the one caller that may act on it can.
  function classify(token) {
    if (!unchanged(token)) return { reason: "stale_binding" }
    if (disabled) return { reason: "offline" }
    if (stopped) return { reason: "stopped" }
    try {
      if (inPlanMode()) return { reason: "plan" }
      const status = agent.status
      const { nextStep, nextTurn } = agent.inbox
      if (!["idle", "running"].includes(status) || !Array.isArray(nextStep) || !Array.isArray(nextTurn)) {
        throw new Error("agent state unclassifiable")
      }
      if (typeof agent.runMaintenance !== "function") throw new Error("agent.runMaintenance unavailable")
      if (status === "running" || pending || nextTurn.length > 0 || !onlyPlanModeNotices(nextStep)) return { reason: "busy" }
      return { reason: null }
    } catch (error) {
      return { reason: "unknown", failed: { error } }
    }
  }

  // The delivery's question. Any state this cannot classify sets the stop latch, so only a later Web prompt can restore
  // delivery.
  function state(token = capture()) {
    const { reason, failed } = classify(token)
    if (failed) {
      latch()
      warnUnclassifiable(failed.error)
    }
    return reason
  }

  // The same classification for a reader that only observes, such as the sender receipts: it never latches, never
  // warns and never fences. A state it cannot read is `unknown`, and nothing else changes: whether the agent may
  // receive a delivery stays the delivery's own decision, made by `state` at its own question.
  // `running` asks whether a turn runs now, which is narrower than `busy`. The delivery counts an idle agent with a parked
  // inbox item (but not DSH's own Plan Mode notice) or a steer in flight as busy, so that it starts no second turn; such an
  // agent runs no turn. With `running`, `busy` is answered only while `agent.status` is `running`, and an idle agent is
  // answered null, whatever is parked.
  function peek({ running = false } = {}) {
    const reason = classify(capture()).reason
    if (!running || reason !== "busy") return reason
    try { return agent.status === "running" ? "busy" : null } catch { return "unknown" }
  }

  // Whether a turn runs, whatever the chat state is: the idle release must not end the instance of a stopped agent that works. A
  // status that cannot be read counts as running.
  function running() {
    try { return agent.status !== "idle" } catch { return true }
  }

  function heartbeatState() {
    // A blocked or unknown observation is conservative, never permission to
    // clear stop or Plan Mode remotely.
    const reason = state()
    let title
    try {
      const owner = ctx.get("sessionTitle")
      if (owner && typeof owner.get === "function") title = normalizeTitle(owner.get(agent.session)?.title)
    } catch { /* optional native metadata must not disable chat */ }
    return {
      ...(title === undefined ? {} : { title }),
      native_state: reason === null ? "idle" : reason === "busy" ? "busy" : "unknown",
      stopped: ![null, "busy", "plan"].includes(reason),
      plan_mode: reason === "plan",
      wake_ready: [null, "busy"].includes(reason),
    }
  }

  function disableChat() {
    // Chat-only and per agent: CI and the other agents are untouched.
    disabled = true
    retract("offline")
    attempts.clear()
  }

  // `agent/inbox/inserted`. A Web prompt (`source.kind === 'user'` with an
  // rpcId, the shape the Web controller stamps) is the only thing that clears
  // the stop latch. Returns whether it cleared.
  function onInserted(message) {
    const source = message?.source
    if (closed || source?.kind !== "user" || typeof source.rpcId !== "string" || !source.rpcId) return false
    stopped = false
    fence()
    return true
  }

  // A turn aborted before its first step can put its claims back in nextTurn.
  // Removing a message publishes another session event. Wait until the current
  // event has finished publishing, then check both the agent and the message.
  function removeReturnedClaim(id) {
    if (closed || !live()) return
    try {
      const { nextTurn } = agent.inbox
      if (Array.isArray(nextTurn)) {
        let returned = false
        for (let i = 0; i < nextTurn.length; i++) {
          const item = own(nextTurn, i)
          if (own(item, "id") !== id) continue
          if (own(own(item, "source"), "kind") !== CHAT_SOURCE_KIND) return
          returned = true
          break
        }
        if (!returned || agent.inbox.remove(id) === true) return
      }
    } catch { /* warn without reporting inbox contents */ }
    try { ctx.logger?.warn?.("sessionyard: could not remove a returned message after Stop") } catch { /* advisory */ }
  }

  function onTurnEnd(reason) {
    if (closed) return
    const id = handedId
    handedId = null
    if (reason?.kind !== "aborted" || reason.reason?.kind !== "user") return
    latch()
    if (id !== null) queueMicrotask(() => removeReturnedClaim(id))
  }

  // `agent/inbox/claimed`: the only source of `handed`.
  function onClaimed(message) {
    if (!pending || message?.id !== pending.id) return
    handedId = pending.id
    finish("handed")
  }

  // `agent/inbox/discarded` for our id that we did not cause: a plain cancel
  // removed it before any claim, so nothing ran.
  function onDiscarded(message) {
    if (pending && message?.id === pending.id) finish("deferred", "stopped")
  }

  // Run `step` in DSH's true idle phase. `entered`: it ran. `refused`: a turn or another maintenance task owns the agent, and
  // nothing ran. `late`: DSH did not call it, against its contract. A synchronous throw ends the task in this block: DSH
  // releases the phase, and starts the turn that `step` asked for, before `runMaintenance` returns.
  function admit(step) {
    let entered = false
    let task
    try {
      task = agent.runMaintenance(() => {
        entered = true
        step()
        throw RELEASED
      })
    } catch { return entered ? "entered" : "refused" }
    Promise.resolve(task).catch(() => {}) // RELEASED
    return entered ? "entered" : "late"
  }

  // Called while this package's task can own the phase, before another plugin can start one: inside the task of `admit`, after
  // every steer, and right after the call for an agent that stayed idle, with `own` still parked. Inside the task the message is
  // not skipped: while it is parked it is no notice, and nothing is cancelled. Once it has left the inbox (another plugin took it
  // out in its `agent/inbox/inserted` listener, with or without a discard event, or the steer threw), DSH keeps the wake, and
  // would run a turn for a parked notice alone.
  // A cancel with the cause `disposed` ends this package's own task without the wake and leaves the inbox as it is. Anything
  // else that is parked has its own claim on that turn. DSH keeps the first cause of a cancel: after one that the listener made
  // itself with another cause, the wake stays and the turn runs. With no activity the cancel does nothing.
  function dropWake(own) {
    try {
      const { nextStep, nextTurn } = agent.inbox
      if (agent.status === "idle" && nextTurn.length === 0 && onlyPlanModeNotices(nextStep, own)) {
        agent.cancel({ kind: "disposed" }, { keepInbox: true })
      }
    } catch { /* DSH runs the turn */ }
  }

  // `deadline` is the end of the reservation on the wall clock: the replay guard keeps the attempt id until then. `left`, when the
  // lifecycle gives it, returns what is left of the reservation in milliseconds, counted as `pollOnce` counts it (reservation.js),
  // and alone bounds the hand-over: a wall clock that was stepped moves nothing. Without it (`undefined` or `null`), `deadline` is
  // counted on the wall clock. Any other `left` that is no function is a wiring mistake: the delivery fails, and no wall clock stands in.
  function sendChat(token, { content, attemptId, deadline, left = null, muted } = {}) {
    const settled = (outcome, reason) => Promise.resolve({ outcome, reason })
    if (disabled || closed) return settled("failed", "native_unavailable")
    const blocked = state(token)
    if (blocked) return settled("deferred", blocked)
    if (muted !== false) return settled("deferred", muted === true ? "muted" : "unknown")
    if (typeof content !== "string" || !content || Buffer.byteLength(CHAT_PREFIX + content, "utf8") > MAX_CONTEXT_BYTES ||
        typeof attemptId !== "string" || !UUID.test(attemptId) || !Number.isFinite(deadline) ||
        (left !== null && typeof left !== "function")) {
      return settled("failed", "native_unavailable")
    }
    const remaining = left ?? (() => deadline - now())
    // A reservation that is already over proves nothing about a hand-over that
    // never ran; neither does a repeated attempt id.
    if (remaining() <= 0) return settled("uncertain", "transport_ambiguous")
    for (const [id, expires] of attempts) if (expires <= now()) attempts.delete(id)
    if (attempts.has(attemptId)) return settled("uncertain", "transport_ambiguous")
    if (attempts.size >= MAX_ATTEMPTS) return settled("failed", "native_unavailable")
    attempts.set(attemptId, deadline)

    // From here to the end of the executor nothing awaits. `state` above is the
    // pre-check, and the steer and the post-check share its synchronous block.
    // The empty task shows that the phase is free and that DSH calls a task at once.
    const phase = admit(() => {})
    if (phase !== "entered") return phase === "refused" ? settled("deferred", "busy") : settled("failed", "native_unavailable")
    return new Promise(resolve => {
      const record = { id: randomUUID(), resolve, timer: null }
      // Set BEFORE the steer: the claim event fires inside the call.
      pending = record
      const steered = admit(() => {
        if (pending !== record) return // called late: the attempt is settled
        // The last look at the budget, with nothing between it and the steer: a pause since the entry check can have spent it.
        if (remaining() <= 0) { finish("uncertain", "transport_ambiguous"); return }
        try {
          agent.steer({
            id: record.id,
            role: "user",
            source: { kind: CHAT_SOURCE_KIND },
            content: [{ type: "text", text: CHAT_PREFIX + content }],
          })
        } catch {
          // A steer that throws is not a session that is busy: the server counts `failed`,
          // so a harness that always refuses ends the batch's attempts.
          if (pending === record) retract("native_unavailable", "failed")
        }
        dropWake() // a message that is still parked keeps the wake: it is no notice
      })
      if (pending !== record) return // claimed (handed), discarded or taken back inside the call
      // The empty task still holds the phase, so a wake could come after a removal: nothing was parked.
      if (steered !== "entered") { finish("failed", "native_unavailable"); return }
      let status = null
      try { status = agent.status } catch { /* unreadable, so not a state this package knows */ }
      if (status === "idle") {
        // The steer asked for a turn and none started: DSH still holds the phase of this task, against its contract, or another
        // plugin's cancel dropped the wake. It counts, like the timings that the empty task finds. The wake goes before the
        // message: the discard event of the removal is the first moment at which another plugin can own the phase.
        dropWake(record.id)
        retract("native_unavailable", "failed")
        return
      }
      if (status !== "running") { retract("unknown"); return }
      // Running but not yet claimed: wait for the claim event, bounded.
      record.timer = setTimeoutImpl(() => { if (pending === record) retract("busy") },
        Math.max(0, Math.min(HANDOFF_TIMEOUT_MS, remaining())))
    })
  }

  // The lifecycle calls this shape: one rendered notice and its attempt id.
  function deliver(batch, deadline, left) {
    const { content, attemptId } = batch ?? {}
    return sendChat(capture(), { content, attemptId, deadline, left, muted: false })
  }

  // Reload or disposal: the stale object can never deliver again.
  function dispose() {
    closed = true
    retract("stale_binding")
    attempts.clear()
  }

  return {
    capture,
    chatState: () => state(),
    state,
    peek,
    running,
    heartbeatState,
    deliver,
    sendChat,
    onInserted,
    onTurnEnd,
    onClaimed,
    onDiscarded,
    disable: disableChat,
    dispose,
  }
}
