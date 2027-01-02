import test from "node:test"
import assert from "node:assert/strict"
import { CHAT_PREFIX } from "../lib/channel.js"
import {
  uid, settle, hookDouble, rig, turn, IDLE, wakeDouble, deliverable, idleSession, reading, WAKE_POLL_MS,
} from "./receiver-doubles.js"

// ---- the wake poll after a session start ---------------------------------------------------------------------------
// The server answers `pending` with nothing while the published native_state is `unknown` (agent_chat/deliveries.py). A start
// resets the state to unknown and drops the read, so a poll that only asked `pending` would find nothing until the 30 s tick
// read the thread. The poll reads the thread and publishes what it found before it asks `pending`. The worker double here
// gates `pending` on the last published heartbeat, as the server does.
function publishedGate() {
  const gate = { published: null, ids: [] }
  gate.handlers = deliverable({
    heartbeat: fields => { gate.published = fields.state.native_state; return {} },
    pending: () => ({ messages: gate.published === "unknown" ? [] : gate.ids }),
  })
  return gate
}

test("after a session start the wake poll reads the thread and publishes it before it asks pending, so the next poll wakes", async () => {
  const gate = publishedGate()
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: gate.handlers })
  await r.begin()
  assert.equal(gate.published, "unknown", "the start left the published state unknown")
  thread.calls.length = 0
  await r.clock.advance(WAKE_POLL_MS)
  assert.ok(r.events.includes("heartbeat:idle"), "the poll published what it read")
  assert.deepEqual(thread.calls, ["observe"], "one read, with no message pending yet")
  assert.deepEqual(r.worker.ops("claim"), [])
  gate.ids = [uid(1)]
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(thread.wakes.length, 1, "the next poll finds the message and wakes")
  assert.ok(r.events.includes("settle:handed"))
})

// The case the refresh is for: the message is already waiting when the session starts. The poll publishes its read before it
// asks pending, so that same poll is offered the message and wakes.
test("after a session start a message already pending is woken by the first poll", async () => {
  const gate = publishedGate()
  gate.ids = [uid(1)]
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: gate.handlers })
  await r.begin()
  assert.equal(gate.published, "unknown", "the start left the published state unknown")
  thread.calls.length = 0
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(thread.wakes.length, 1, "the first poll wakes")
  assert.deepEqual(thread.calls, ["observe", "observe", "wake"], "the refresh, the clearing read, the wake")
  assert.ok(r.events.includes("settle:handed"))
})

// lib/appserver.js answers every failed read (no connection, a malformed answer) as offline, the same as a thread that is not loaded.
test("a refresh read that fails or finds the thread offline is not repeated inside WAKE_RETRY_MS", async () => {
  const thread = wakeDouble({ observation: { reason: "offline", observed: { status: "offline", stopped: false, plan: null } } })
  const r = await rig({ thread })
  await r.begin()
  thread.calls.length = 0
  await r.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(thread.calls, ["observe"])
  await r.clock.advance(8_000)
  assert.deepEqual(thread.calls, ["observe"], "four polls, and no read: the refresh backs off 10 s")
  await r.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(thread.calls, ["observe", "observe"], "the next one after the backoff reads again")
  assert.equal(r.receiver.state(), "unknown", "a dropped read leaves the reset state")
})

test("a hook event that lands while the refresh read is out drops that read: the heartbeat keeps the hook's state", async () => {
  let release
  const thread = wakeDouble({ observation: () => new Promise(resolve => { release = () => resolve(reading("plan", { plan: true })) }) })
  const r = await rig({ thread })
  await r.begin()
  await r.clock.advance(WAKE_POLL_MS) // the refresh read is out
  assert.equal(typeof release, "function")
  await r.op({ op: "stop", permission_mode: "default" }) // newer than the read
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: true })
  release() // the older read answers Plan Mode
  await settle()
  assert.equal(r.receiver.state(), null, "the read is not current: it is not kept")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: true }, "and nothing older is published")
})

test("polls that fire while a slow refresh read is out make one read: the poll is single flight", async () => {
  let release
  const thread = wakeDouble({ observation: () => new Promise(resolve => { release = () => resolve(IDLE) }) })
  const r = await rig({ thread })
  await r.begin()
  thread.calls.length = 0
  await r.clock.advance(3 * WAKE_POLL_MS) // three polls; the first one's read never answers
  assert.deepEqual(thread.calls, ["observe"])
  release()
  await settle()
  assert.equal(r.receiver.state(), null, "the one read answered, and it is kept")
})

// A heartbeat that the worker did not confirm published nothing: the server still holds the state before it. The poll asks
// for pending only once the current state is confirmed, and the next report sends it again instead of taking it as sent.
// The gate's server keeps the last state that it accepted.
test("a heartbeat after a start that answers SERVICE_UNAVAILABLE asks no pending, and the next poll publishes idle without waiting for the periodic heartbeat", async () => {
  const gate = { published: null, ids: [], outage: false }
  const handlers = deliverable({
    heartbeat: fields => {
      if (gate.outage) return { refused: "SERVICE_UNAVAILABLE" }
      gate.published = fields.state.native_state
      return {}
    },
    pending: () => ({ messages: gate.published === "unknown" ? [] : gate.ids }),
  })
  const thread = wakeDouble()
  const r = await rig({ thread, handlers })
  await r.begin()
  assert.equal(gate.published, "unknown", "the start published the reset")
  thread.calls.length = 0
  gate.outage = true
  gate.ids = [uid(1)]
  await r.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(thread.calls, ["observe"], "the poll read the thread")
  assert.deepEqual(r.events, ["heartbeat:idle"], "and tried to publish idle, which the worker refused")
  assert.equal(gate.published, "unknown", "the server keeps unknown")
  assert.deepEqual(r.worker.ops("pending"), [], "so the poll asks for no pending")
  gate.outage = false
  await r.clock.advance(8_000)
  assert.deepEqual(r.events, ["heartbeat:idle"], "the refused publication backs off WAKE_RETRY_MS")
  await r.clock.advance(WAKE_POLL_MS) // 12 s after the start, well before the 30 s heartbeat
  assert.deepEqual(r.events.slice(0, 3), ["heartbeat:idle", "heartbeat:idle", "pending"], "the next poll sends idle again before it asks")
  assert.equal(thread.adds.length, 1, "and wakes")
  assert.deepEqual(thread.calls, ["observe", "observe", "wake"], "one refresh read, then the clearing read and the wake")
  assert.ok(r.events.includes("settle:handed"))
})

// The cache still saves heartbeats: a state that the worker confirmed is not sent again by a report, whether the report
// comes after the confirmation or waits behind the heartbeat that carries it.
test("a state that a heartbeat confirmed is not sent again by later reports, nor by one that waited behind that heartbeat", async () => {
  let hold = null
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: { heartbeat: () => (hold ? hold.promise : {}) } })
  await r.begin()
  await r.clock.advance(WAKE_POLL_MS) // the poll publishes idle
  assert.deepEqual(r.events, ["heartbeat:idle", "pending"])
  await r.clock.advance(3 * WAKE_POLL_MS)
  assert.deepEqual(r.events, ["heartbeat:idle", "pending", "pending", "pending", "pending"], "the polls send no heartbeat for a state already published")
  await r.op({ op: "stop", permission_mode: "default" })
  assert.equal(r.worker.ops("heartbeat").length, 1, "nor does a Stop that leaves the state idle")
  await r.op(turn())
  assert.equal(r.worker.ops("heartbeat").length, 2, "a turn reports busy")
  let release
  hold = { promise: new Promise(resolve => { release = () => resolve({}) }) }
  void r.receiver.handle({ op: "stop", permission_mode: "default" }, hookDouble()) // idle is out, unconfirmed
  await settle()
  void r.receiver.handle({ op: "stop", permission_mode: "default" }, hookDouble()) // the same state, asked while it is out
  await settle()
  hold = null
  release()
  await settle()
  assert.deepEqual(r.worker.ops("heartbeat").map(entry => entry.state.native_state), ["idle", "busy", "idle"], "one heartbeat for the two reports")
})

// ---- a hook that arrives while a wake poll has not claimed -----------------------------------------------------------
// A wake poll holds the worker queue while its pending request is out. A prompt that arrives then makes the session busy, so
// the wake stops before it claims; the prompt waits for it once and delivers, or a turn with no tool call would never get
// the message. `held` holds the wake's request `op` (the hook's own requests pass) until `release`.
function holdWake(op) {
  const state = { armed: false, held: false, release: null }
  const hold = answer => (fields => {
    if (!state.armed || state.held) return answer(fields)
    state.held = true
    return new Promise(resolve => { state.release = () => resolve(answer(fields)) })
  })
  const base = deliverable()
  state.handlers = { ...base, [op]: hold(base[op]) }
  return state
}

test("a prompt that arrives while the wake's pending request is out gets the message as hook context: no add, one claim", async () => {
  const gate = holdWake("pending")
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: gate.handlers })
  await idleSession(r)
  gate.armed = true
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(r.worker.ops("pending").length, 1, "the wake's pending request is out")
  const hook = hookDouble({ events: r.events })
  let answered = false
  const prompt = r.receiver.handle(turn(), hook).then(() => { answered = true })
  await settle()
  assert.equal(answered, false, "the prompt waits for the wake that has not claimed")
  gate.release()
  await prompt
  assert.deepEqual(thread.wakes, [], "the wake saw the prompt's busy state and stopped before it claimed")
  assert.equal(r.worker.ops("claim").length, 1, "one claim: the hook's")
  assert.ok(hook.sent[0].context.includes(CHAT_PREFIX), "the message went to the prompt as hook context")
  assert.match(hook.sent[0].context, new RegExp(`"id":"${uid(1)}"`))
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "handed", reason: null }])
})

test("a prompt that arrives after a wake has claimed does not wait for it, and the wake settles deferred as busy", async () => {
  const gate = holdWake("claim")
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: gate.handlers })
  await idleSession(r)
  gate.armed = true
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(r.worker.ops("claim").length, 1, "the wake's claim is out")
  const hook = hookDouble({ events: r.events })
  let answered = false
  void r.receiver.handle(turn(), hook).then(() => { answered = true })
  await settle()
  assert.equal(answered, true, "the prompt answers with the claim still out")
  assert.deepEqual(hook.sent, [{ context: null }], "as before: nothing to deliver while a claim holds the queue")
  gate.release()
  await settle()
  assert.deepEqual(thread.adds, [], "the prompt since the clearing read refuses the add")
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "deferred", reason: "busy" }])
  assert.equal(r.worker.ops("claim").length, 1)
})

// A hook that could not claim anyway (no permission mode, so the state is unknown; Plan Mode) does not wait for the wake.
test("a prompt that cannot claim, with no permission mode or in Plan Mode, does not wait for a wake that has not claimed", async () => {
  for (const request of [turn({ permission_mode: undefined }), turn({ permission_mode: "plan" })]) {
    const gate = holdWake("pending")
    const thread = wakeDouble()
    const r = await rig({ thread, handlers: gate.handlers })
    await idleSession(r)
    gate.armed = true
    await r.clock.advance(WAKE_POLL_MS)
    let answered = false
    void r.receiver.handle(request, hookDouble({ events: r.events })).then(() => { answered = true })
    await settle()
    assert.equal(answered, true, `${request.permission_mode}: the prompt answers with the wake's pending still out`)
    gate.release()
    await settle()
  }
})

// The poll's refresh read after a start runs outside the worker queue: a prompt then delivers at once, as it always did.
test("a prompt during the wake poll's refresh read does not wait for the poll, and delivers at once", async () => {
  let release
  const thread = wakeDouble({ observation: () => new Promise(resolve => { release = () => resolve(IDLE) }) })
  const r = await rig({ thread, handlers: deliverable() })
  await r.begin()
  await r.clock.advance(WAKE_POLL_MS) // the refresh read is out
  assert.equal(typeof release, "function")
  const hook = hookDouble({ events: r.events })
  let answered = false
  void r.receiver.handle(turn(), hook).then(() => { answered = true })
  await settle()
  assert.equal(answered, true, "the prompt answered with the read still out")
  assert.match(hook.sent[0].context, new RegExp(`"id":"${uid(1)}"`), "and delivered")
  release()
  await settle()
  assert.deepEqual(thread.wakes, [])
  assert.equal(r.worker.ops("claim").length, 1)
})

// The poll's refresh read runs outside the worker queue, so another request can hold the queue meanwhile: here the periodic
// heartbeat. A prompt that arrives then does not wait for the poll: it takes today's path (state report queued, no claim)
// and answers at once.
test("a prompt during a slow refresh read, while a heartbeat holds the worker queue, does not wait for the poll", async () => {
  let releaseRead
  let reads = 0
  let releaseBeat = null
  let holdBeat = false
  const thread = wakeDouble({ observation: () => {
    reads += 1
    return reads === 1 ? new Promise(resolve => { releaseRead = () => resolve(IDLE) }) : IDLE
  } })
  const r = await rig({ thread, handlers: deliverable({
    heartbeat: () => (holdBeat ? new Promise(resolve => { holdBeat = false; releaseBeat = () => resolve({}) }) : {}),
  }) })
  await r.begin()
  await r.clock.advance(WAKE_POLL_MS) // the poll's refresh read is out, and stays out
  assert.equal(reads, 1)
  holdBeat = true
  await r.clock.advance(30_000 - WAKE_POLL_MS) // the periodic tick reads and sends its heartbeat, which stays out
  assert.equal(typeof releaseBeat, "function", "the heartbeat holds the worker queue")
  const hook = hookDouble({ events: r.events })
  let answered = false
  void r.receiver.handle(turn(), hook).then(() => { answered = true })
  await settle()
  assert.equal(answered, true, "the prompt answers without waiting for the refresh read or the heartbeat")
  assert.deepEqual(hook.sent, [{ context: null }], "as for any busy queue: no claim")
  assert.deepEqual(r.worker.ops("claim"), [])
  releaseBeat()
  releaseRead()
  await settle()
})

// The refresh read comes back while another request (the periodic heartbeat) holds the worker queue: the poll queues nothing
// behind it, so a prompt that arrives next answers at once on the usual path, and no claim happens until the queue is free
// and a later poll runs.
test("a refresh read that returns while a heartbeat holds the worker queue queues nothing, and a prompt then answers at once", async () => {
  let releaseRead
  let reads = 0
  let releaseBeat = null
  let holdBeat = false
  const thread = wakeDouble({ observation: () => {
    reads += 1
    return reads === 1 ? new Promise(resolve => { releaseRead = () => resolve(IDLE) }) : IDLE
  } })
  const r = await rig({ thread, handlers: deliverable({
    heartbeat: () => (holdBeat ? new Promise(resolve => { holdBeat = false; releaseBeat = () => resolve({}) }) : {}),
  }) })
  await r.begin()
  await r.clock.advance(WAKE_POLL_MS) // the poll's refresh read is out
  holdBeat = true
  await r.clock.advance(30_000 - WAKE_POLL_MS) // the periodic tick reads and sends its heartbeat, which stays out
  assert.equal(typeof releaseBeat, "function", "the heartbeat holds the worker queue")
  const beats = r.worker.ops("heartbeat").length
  releaseRead() // the refresh read returns first
  await settle()
  assert.equal(r.worker.ops("heartbeat").length, beats, "the poll queued no report behind the heartbeat")
  const hook = hookDouble({ events: r.events })
  let answered = false
  void r.receiver.handle(turn(), hook).then(() => { answered = true })
  await settle()
  assert.equal(answered, true, "the prompt answers at once")
  assert.deepEqual(hook.sent, [{ context: null }], "on the usual path for a busy queue: no claim")
  releaseBeat()
  await settle()
  assert.deepEqual(r.worker.ops("pending"), [], "nothing asked pending while the heartbeat held the queue")
  assert.deepEqual(r.worker.ops("claim"), [])
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(10_000) // past the backoff of the overtaken refresh read: a later poll runs
  assert.equal(thread.adds.length, 1, "a later poll wakes once the queue is free")
})

// The periodic heartbeat is queued while the wake's pending request is out; pending answers empty and the poll's trailing
// report waits behind that heartbeat. No claim is left to take over, so a prompt that arrives then does not wait.
test("a prompt that arrives after the wake's deliver ended, while its trailing report waits behind a heartbeat, does not wait", async () => {
  let releasePending = null
  let holdPending = false
  let releaseBeat = null
  let holdBeat = false
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: deliverable({
    pending: () => (holdPending ? new Promise(resolve => { holdPending = false; releasePending = () => resolve({ messages: [] }) }) : { messages: [] }),
    heartbeat: () => (holdBeat ? new Promise(resolve => { holdBeat = false; releaseBeat = () => resolve({}) }) : {}),
  }) })
  await idleSession(r)
  holdPending = true
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(typeof releasePending, "function", "the wake's pending request is out")
  holdBeat = true
  await r.clock.advance(30_000 - WAKE_POLL_MS) // the periodic tick reads and queues its heartbeat behind the wake
  assert.equal(releaseBeat, null, "the heartbeat waits behind the wake")
  releasePending() // pending answers empty: the wake's deliver ends, the heartbeat goes out, and the trailing report waits behind it
  await settle()
  assert.equal(typeof releaseBeat, "function", "the heartbeat holds the worker queue")
  const hook = hookDouble({ events: r.events })
  let answered = false
  void r.receiver.handle(turn(), hook).then(() => { answered = true })
  await settle()
  assert.equal(answered, true, "the prompt answers at once: no takeover wait")
  assert.deepEqual(hook.sent, [{ context: null }], "on the usual path for a busy queue")
  assert.deepEqual(r.worker.ops("claim"), [])
  releaseBeat()
  await settle()
})

test("a wake whose pending request outlives the prompt's patience leaves the prompt answering in time", async () => {
  const gate = holdWake("pending")
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: gate.handlers })
  await idleSession(r)
  gate.armed = true
  await r.clock.advance(WAKE_POLL_MS)
  const hook = hookDouble({ events: r.events })
  let answered = false
  const prompt = r.receiver.handle(turn({ patience_ms: 6000 }), hook).then(() => { answered = true })
  await r.clock.advance(3_400)
  assert.equal(answered, false, "the wait lasts the patience less the claim margin")
  await r.clock.advance(100)
  await settle()
  assert.equal(answered, true, "3.5 seconds in, with the claim margin left")
  await prompt
  assert.deepEqual(hook.sent, [{ context: null }], "nothing claimed")
  assert.deepEqual(r.worker.ops("claim"), [])
  gate.release()
  await settle()
  assert.deepEqual(thread.wakes, [], "the wake stops once its pending answers: the session is busy")
  assert.deepEqual(r.worker.ops("claim"), [])
})

// The queued turn runs like any other: its own prompt hook arrives (live, +78 ms after the add), and the turn ends with a Stop.
// The ledger no longer offers a message that was handed, so the prompt claims nothing again.
test("the prompt hook of a woken turn claims nothing again, and the state stays busy until the next Stop", async () => {
  let offered = false // the message arrives once the session is idle
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: deliverable({
    pending: () => ({ messages: offered ? [uid(1)] : [] }),
    settle: fields => { if (fields.result.outcome === "handed") offered = false; return {} },
  }) })
  await idleSession(r)
  offered = true
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(thread.adds.length, 1)
  assert.equal(r.receiver.state(), "busy")
  const prompt = await r.op(turn())
  assert.deepEqual(prompt.sent, [{ context: null }], "nothing to deliver, and the binding was already shown")
  await r.clock.advance(3 * WAKE_POLL_MS)
  assert.equal(r.worker.ops("claim").length, 1, "one claim: the wake's")
  assert.equal(r.receiver.state(), "busy", "busy until the turn ends")
  await r.op({ op: "stop", permission_mode: "default" })
  assert.equal(r.receiver.state(), null)
})
