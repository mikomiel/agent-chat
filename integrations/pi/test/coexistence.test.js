import nodeTest from "node:test"
import assert from "node:assert/strict"
import { createAgentChat } from "../lib/lifecycle.js"
import { CHAT_PREFIX } from "../lib/channel.js"

// Issue #164: another extension steers and starts turns in the same Pi session. The producers are independent: they share no
// protocol and have no priority. The real lifecycle runs over a harness double that models one Pi session with two producers:
// while a turn streams a steer is queued, and `message_start` is emitted when the turn takes it; an idle session starts a turn
// and takes it at once. The worker double keeps the ledger's rule (agent_chat/deliveries.py).
const config = {
  chatEnabled: true, directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token", python: "/usr/bin/python3",
}
const ROOM = "33333333-3333-4333-8333-333333333333"
const HANDED = { outcome: "handed", reason: null }
const UNCERTAIN = { outcome: "uncertain", reason: "transport_ambiguous" }
const HANDOFF_MS = 5_000
// A delivery that never settles fails its test instead of holding the run.
const test = (name, fn) => nodeTest(name, { timeout: 10_000 }, fn)
const uid = number => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`
const flush = async () => { for (let index = 0; index < 4; index += 1) await new Promise(resolve => setImmediate(resolve)) }

// A batch is offered again only after `failed` or `deferred`, until three of its attempts count (a `busy`, `plan`, `stopped`
// or `muted` deferral does not), never after `handed` or `uncertain`, and never while an attempt is open. `violations` lists
// every request that breaks the rule. The backoff between attempts is not modelled. `on` runs when an operation is asked,
// before its answer.
function ledger(ids, on) {
  const done = new Set()
  const violations = []
  const claims = []
  const settled = []
  let batch = null // { ids, counted, open }: the newest batch while it can still be offered or settled
  let attempts = 0
  const offer = () => {
    if (batch) return batch.open || batch.counted >= 3 ? [] : batch.ids
    return ids.filter(id => !done.has(id))
  }
  return {
    violations, claims, settled,
    answer(op, fields) {
      on(op)
      if (op === "pending") return { messages: offer() }
      if (op === "claim") {
        const offered = offer()
        claims.push(fields.messages)
        if (!fields.messages.length || !fields.messages.every(id => offered.includes(id))) {
          violations.push({ op, messages: fields.messages })
          return { refused: "DELIVERY_CLOSED" }
        }
        attempts += 1
        batch = { ids: fields.messages, counted: batch ? batch.counted : 0, open: uid(800 + attempts) }
        return {
          dispatch: true, attempt_id: batch.open, reservation_ms: 20_000,
          messages: fields.messages.map(id => ({
            id, kind: "question", room_id: ROOM, history_after: "1234", body: "synthetic body",
            sender_session_id: uid(900), created_at: "2026-01-01T00:00:00Z",
          })),
        }
      }
      if (op === "settle") {
        settled.push(fields.result)
        if (!batch || batch.open !== fields.attempt) violations.push({ op, attempt: fields.attempt })
        else if (["failed", "deferred"].includes(fields.result.outcome)) {
          batch.open = null
          if (!["busy", "plan", "stopped", "muted"].includes(fields.result.reason)) batch.counted += 1
        }
        else { for (const id of batch.ids) done.add(id); batch = null }
        return {}
      }
      return op === "status" ? { muted: false } : {}
    },
  }
}

// A joined session after local input, idle, with `ids` waiting. `on[op]` runs once, when that operation is asked.
async function session(ids, on = {}) {
  const handlers = new Map()
  const emit = (name, ...args) => { for (const fn of handlers.get(name) ?? []) fn(...args) }
  const steers = [] // queued while a turn streams
  const transcript = [] // what reached the model, in order
  const state = { streaming: false, plan: false, now: 1_000 }
  const timers = []
  const take = message => { transcript.push(message); emit("message_start", { message }) }
  const native = {
    // sendMessage with deliverAs "steer" and triggerTurn, as both extensions call it.
    send(payload) {
      const message = { ...payload, role: "custom" }
      if (state.streaming) return steers.push(message)
      state.streaming = true
      return queueMicrotask(() => take(message))
    },
    start() { state.streaming = true },
    // The turn's tool calls are done: Pi takes the queued steers.
    drain() { for (const message of steers.splice(0)) take(message) },
    end() { native.drain(); state.streaming = false; emit("agent_settled", { aborted: false }) },
    // An abort that drops what is queued.
    abort() { steers.length = 0; state.streaming = false; emit("agent_settled", { aborted: true }) },
    emit,
  }
  const sent = []
  const pi = {
    on(name, fn) { handlers.set(name, [...(handlers.get(name) ?? []), fn]) },
    registerCommand() {},
    sendMessage(payload, options) { sent.push({ payload, options }); native.send(payload) },
  }
  const ctx = {
    mode: "tui", signal: undefined, isIdle: () => !state.streaming,
    sessionManager: {
      getSessionId: () => "native-1", getSessionName: () => "synthetic",
      getEntries: () => [{ type: "custom", customType: "plan-mode", data: { enabled: state.plan } }],
    },
    ui: { notify() {}, setStatus() {} },
  }
  const books = ledger(ids, op => { const fn = on[op]; delete on[op]; fn?.(native, state) })
  let close
  const closed = new Promise(resolve => { close = resolve })
  const worker = {
    ready: Promise.resolve({
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: ROOM, host: "synthetic-host", harness: "pi", instance_file: "/tmp/agent-chat-state/boot-1.json",
    }),
    closed,
    request: (op, fields) => Promise.resolve(books.answer(op, fields)),
    stop() { close({ code: 0, signal: null }); return closed },
  }
  const lifecycle = createAgentChat(pi, config, {
    startProcess: () => worker, now: () => state.now, random: () => 0,
    setTimeoutImpl: (fn, ms) => { const timer = { fn, at: state.now + ms, live: true, unref() {} }; timers.push(timer); return timer },
    clearTimeoutImpl: timer => { if (timer) timer.live = false },
    setIntervalImpl: () => 0, clearIntervalImpl: () => {},
    lease: { clock: () => 0, wall: () => 0, setTimeoutImpl: () => 0, clearTimeoutImpl: () => {} },
  })
  emit("session_start", {}, ctx)
  await flush() // joined, and stopped until local input
  emit("input", { source: "interactive" }, ctx)
  const s = {
    lifecycle, native, state, sent, books, transcript,
    more: id => ids.push(id), // another message is stored
    ours: () => transcript.filter(message => typeof message.content === "string" && message.content.startsWith(CHAT_PREFIX)),
    advance(ms) {
      state.now += ms
      for (const timer of timers.filter(item => item.live && item.at <= state.now)) { timer.live = false; timer.fn() }
    },
    // Nothing more is claimed, settled, sent or shown, idle or in a turn.
    async quiet() {
      const before = [books.claims.length, books.settled.length, sent.length, s.ours().length]
      if (state.streaming) native.end()
      await lifecycle.poll()
      native.start()
      await lifecycle.poll()
      native.end()
      await lifecycle.poll()
      assert.deepEqual([books.claims.length, books.settled.length, sent.length, s.ours().length], before)
      assert.deepEqual(books.violations, [])
    },
  }
  return s
}

test("control: with no other producer an idle session is sent the batch once and it settles handed", async () => {
  const s = await session([uid(1)])
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

// ---- a foreign steer or turn between the idle check and the send ------------------------------------------------------------

for (const [op, claims] of [["pending", 0], ["claim", 1], ["status", 1]]) {
  for (const [what, act] of [
    ["starts a turn", native => native.start()],
    ["sends a steer that starts a turn", native => native.send({ customType: "foreign", content: "foreign", display: true, details: {} })],
  ]) {
    test(`another extension ${what} while the ${op} request is out: nothing is sent into it, and the batch is handed once after the turn`, async () => {
      const s = await session([uid(1)], { [op]: act })
      await s.lifecycle.poll()
      assert.deepEqual(s.sent, [], "nothing was sent into the foreign turn")
      assert.equal(s.books.claims.length, claims)
      assert.deepEqual(s.books.settled, claims ? [{ outcome: "deferred", reason: "busy" }] : [])
      await s.lifecycle.poll()
      assert.equal(s.books.claims.length, claims, "no claim while the foreign turn runs")
      s.native.end()
      await s.lifecycle.poll()
      assert.equal(s.sent.length, 1)
      assert.equal(s.ours().length, 1)
      assert.deepEqual(s.books.settled.at(-1), HANDED)
      assert.equal(s.books.settled.length, claims + 1)
      await s.quiet()
    })
  }
}

test("another extension turns Plan Mode on while the claim is out: nothing is delivered in it, and the batch is handed once afterwards", async () => {
  // The entry count is absent here, so the state is read every time.
  const s = await session([uid(1)], { claim: (_native, state) => { state.plan = true } })
  await s.lifecycle.poll()
  await s.lifecycle.poll()
  assert.deepEqual(s.sent, [])
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "plan" }])
  s.state.plan = false
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "plan" }, HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

// `isIdle()` is asked in the same synchronous step as the send, but Pi can start another extension's turn inside that call.
// Then this message is a queued steer of that turn.
// `before` runs in that turn, ahead of this package's message.
function startInsideSend(s, before = () => {}) {
  const send = s.native.send
  s.native.send = payload => { s.native.start(); s.native.send = send; before(); return send(payload) }
}
async function raced(before) {
  const s = await session([uid(1)])
  startInsideSend(s, () => before?.(s.native))
  const polling = s.lifecycle.poll()
  await flush()
  assert.equal(s.sent.length, 1)
  assert.deepEqual(s.sent[0].options, { deliverAs: "steer", triggerTurn: true })
  assert.deepEqual(s.ours(), [], "the message is queued behind the foreign turn's tool calls")
  assert.deepEqual(s.books.settled, [], "not handed before Pi takes it")
  return { s, polling }
}

// ---- which event confirms the delivery --------------------------------------------------------------------------------------

test("a foreign message event of a similar shape does not confirm the delivery: only the event with this delivery's own details object does, once", async () => {
  const { s, polling } = await raced()
  const own = s.sent[0].payload
  for (const message of [
    { ...own, role: "custom", details: structuredClone(own.details) }, // equal, not identical
    { ...own, role: "custom", details: Object.freeze({ ...own.details }) },
    { ...own, role: "custom", details: undefined },
    { ...own, role: "custom", customType: "foreign" }, // the same object under another type
    { ...own, role: "user" },
    { role: "custom", customType: "agent-chat", content: own.content },
    undefined,
  ]) s.native.emit("message_start", { message })
  await flush()
  assert.deepEqual(s.books.settled, [], "none of them is this delivery's event")
  s.native.drain()
  await polling
  assert.deepEqual(s.books.settled, [HANDED])
  s.native.emit("message_start", { message: { ...own, role: "custom" } }) // a repeat of the exact event
  await flush()
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

test("foreign steers queued before and after this package's are taken in the same turn: handed once, in order", async () => {
  const steer = native => native.send({ customType: "agent-chat", content: "foreign", display: true, details: { attemptId: uid(801) } })
  const { s, polling } = await raced(steer)
  steer(s.native)
  s.native.drain()
  await polling
  assert.deepEqual(s.transcript.map(message => message.content === "foreign"), [true, false, true])
  assert.deepEqual(s.books.settled, [HANDED])
  await s.quiet()
})

// ---- a foreign turn that is longer than the hand-off ------------------------------------------------------------------------

test("a foreign turn takes the steer only after the hand-off's 5 seconds: uncertain, never handed or sent again, and the late event changes nothing", async () => {
  const { s, polling } = await raced()
  s.advance(HANDOFF_MS - 1)
  await flush()
  assert.deepEqual(s.books.settled, [])
  s.advance(1)
  await polling
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  s.native.drain() // the message reaches the model at last
  await flush()
  assert.equal(s.ours().length, 1)
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  await s.quiet()
})

test("a foreign turn is aborted before it takes the steer, and the steer is dropped: uncertain, never reported as delivered, and not sent again", async () => {
  const { s, polling } = await raced()
  s.native.abort()
  s.native.emit("input", { source: "interactive" }, undefined)
  await flush()
  assert.deepEqual(s.books.settled, [], "an abort proves nothing about the queued message")
  s.advance(HANDOFF_MS)
  await polling
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  assert.deepEqual(s.ours(), [])
  await s.quiet()
})

test("the event of an earlier delivery, taken late, does not confirm the next one", async () => {
  const { s, polling } = await raced()
  s.advance(HANDOFF_MS)
  await polling
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  const late = { ...s.sent[0].payload, role: "custom" }
  s.native.abort() // the late one is dropped here and shown by hand below
  s.native.emit("input", { source: "interactive" }, undefined)
  s.more(uid(2))
  startInsideSend(s)
  const next = s.lifecycle.poll()
  await flush()
  assert.equal(s.sent.length, 2)
  s.native.emit("message_start", { message: late })
  await flush()
  assert.deepEqual(s.books.settled, [UNCERTAIN], "the older event is not the newer delivery's")
  s.native.drain()
  await next
  assert.deepEqual(s.books.settled, [UNCERTAIN, HANDED])
  await s.quiet()
})
