import nodeTest from "node:test"
import assert from "node:assert/strict"
import { createMember, createRegistry } from "../lib/owner.js"
import { createContext } from "../lib/context.js"
import { createLifecycle } from "../lib/lifecycle.js"
import { createDelivery, inboxIDOf } from "../lib/delivery.js"
import { CHAT_SOURCE } from "../lib/channel.js"

// Issue #164: another plugin admits inputs to the same session and extends its executions. The producers are independent: they
// share no protocol and have no priority. A real owner, manager, lifecycle, context and delivery table run over a double that
// models one session with two producers: an execution promotes every input in its inbox, in order, runs the idle hooks, and runs
// again while an input is left. The worker double keeps the ledger's rule (agent_chat/deliveries.py). Time is moved by hand.
const config = {
  chatEnabled: true, delivery: true, directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token", python: "/usr/bin/python3",
}
const ROOM = "33333333-3333-4333-8333-333333333333"
const SESSION = "ses_a"
const HANDED = { outcome: "handed", reason: null }
const UNCERTAIN = { outcome: "uncertain", reason: "transport_ambiguous" }
const RESERVATION_MS = 20_000
const uid = number => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`
const attemptID = number => uid(800 + number)
const flush = async () => { for (let index = 0; index < 16; index += 1) await new Promise(resolve => setImmediate(resolve)) }
// A delivery that never settles fails its test instead of holding the run.
const test = (name, fn) => nodeTest(name, { timeout: 10_000 }, fn)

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
        batch = { ids: fields.messages, counted: batch ? batch.counted : 0, open: attemptID(attempts) }
        return {
          dispatch: true, attempt_id: batch.open, reservation_ms: RESERVATION_MS,
          messages: fields.messages.map(id => ({ id, kind: "message", room_id: ROOM, history_after: "42" })),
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
      return op === "receipts" ? { receipts: [] } : op === "status" ? { muted: false } : {}
    },
  }
}

function fakeClock(start = 1000) {
  let time = start
  const timers = []
  return {
    now: () => time,
    setTimeoutImpl(fn, delay) {
      const timer = { at: time + delay, fn, live: true, unref() {} }
      timers.push(timer)
      return timer
    },
    clearTimeoutImpl(timer) { if (timer) timer.live = false },
    advance(ms) {
      time += ms
      for (const timer of timers.filter(item => item.live && item.at <= time)) { timer.live = false; timer.fn() }
    },
  }
}

// A joined session with `ids` waiting. `on[op]` runs once, when that operation is asked.
async function session(t, ids, on = {}) {
  const clock = fakeClock()
  const books = ledger(ids, op => { const fn = on[op]; delete on[op]; fn?.() })
  let close
  const closed = new Promise(resolve => { close = resolve })
  let active = false
  const worker = {
    closed,
    ready: Promise.resolve({
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: ROOM, host: "synthetic-host", harness: "opencode", instance_file: "/tmp/agent-chat-state/boot-1.json",
    }),
    request(op, fields) {
      if (active) { books.violations.push({ op, overlap: true }); return Promise.reject(Object.assign(new Error("CHAT_WORKER_BUSY"), { code: "CHAT_WORKER_BUSY" })) }
      active = true
      return new Promise(resolve => resolve(books.answer(op, fields))).finally(() => { active = false })
    },
    stop() { close({ code: 0, signal: null }); return closed },
  }
  const inbox = [] // inputs the host accepted and has not promoted
  const transcript = [] // promoted inputs, in order
  const hooks = []
  const entries = new Map()
  const host = {
    session: {
      get: async ({ sessionID }) => ({ id: sessionID, agent: "build" }),
      synthetic: async input => { inbox.push(input); return { id: input.id } },
      instructions: {
        entry: {
          put: async ({ key, value }) => { entries.set(key, value) },
          list: async () => [...entries].map(([key, value]) => ({ key, value })),
          remove: async ({ key }) => { entries.delete(key) },
        },
      },
      hook: async (_name, callback) => { hooks.push(callback); return { dispose: async () => {} } },
    },
    event: {
      subscribe: ({ signal }) => (async function* () {
        yield { type: "server.connected" }
        await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }))
      })(),
    },
  }
  const quietTimers = { setTimeoutImpl: () => ({}), clearTimeoutImpl: () => {} }
  const member = createMember(host, config, {
    createContext: (ctx, id, options) => createContext(ctx, id, { ...options, ...quietTimers }),
    createLifecycle: (bus, native, cfg, options) => createLifecycle(bus, native, cfg, {
      ...options, now: clock.now, ...quietTimers, setIntervalImpl: () => 0, clearIntervalImpl: () => {},
    }),
    startProcess: () => worker,
  }, {
    managerOptions: { setTimeoutImpl: clock.setTimeoutImpl, clearTimeoutImpl: clock.clearTimeoutImpl, monotonic: clock.now, delivery: createDelivery(clock) },
  })
  const registry = createRegistry()
  const detach = registry.attach(member)
  t.after(() => detach())
  let sequence = 0
  const event = (type, data = {}) => registry.dispatch({ id: `event-${sequence++}`, type, data: { sessionID: SESSION, ...data } })
  await flush()
  event("session.created")
  await flush()
  const ours = list => list.filter(input => input.metadata?.source === CHAT_SOURCE)
  const native = {
    inbox,
    event,
    foreign: () => ({ id: `msg_foreign_${sequence++}`, text: "foreign", metadata: { source: "foreign" } }),
    started: () => event("session.execution.started"),
    async promote(input = inbox.shift()) {
      transcript.push(input)
      event("session.inbox.delivered", { inboxID: input.id })
      await flush()
    },
    idle: () => hooks[0]({ sessionID: SESSION, background: [] }),
    // One execution. `foreign(round)` is the other plugin's idle hook, which runs beside this package's.
    async execution(foreign = () => {}) {
      native.started()
      await flush()
      for (let round = 1; round <= 20; round += 1) {
        while (inbox.length) await native.promote()
        await Promise.all([foreign(round), native.idle()])
        await flush()
        if (!inbox.length) return
      }
      assert.fail("the execution never ends")
    },
  }
  return {
    clock, books, native, transcript,
    more: id => ids.push(id), // another message is stored
    admitted: () => ours([...transcript, ...inbox]).map(input => input.id),
    shown: () => ours(transcript).map(input => input.id),
    async quiet() {
      const before = [books.claims.length, books.settled.length, ours([...transcript, ...inbox]).length]
      await native.execution()
      clock.advance(RESERVATION_MS)
      await flush()
      await native.execution()
      assert.deepEqual([books.claims.length, books.settled.length, ours([...transcript, ...inbox]).length], before)
      assert.deepEqual(books.violations, [])
    },
  }
}

test("control: with no other producer one execution is given the batch once and it settles handed", async t => {
  const s = await session(t, [uid(1)])
  await s.native.execution()
  assert.deepEqual(s.books.settled, [HANDED])
  assert.deepEqual(s.shown(), [inboxIDOf(attemptID(1))])
  await s.quiet()
})

test("another plugin's inputs are promoted before and after this package's in one execution: each promotion is its own, and the batch is handed once", async t => {
  const s = await session(t, [uid(1)])
  s.native.started()
  await s.native.idle()
  s.native.inbox.unshift(s.native.foreign())
  s.native.inbox.push(s.native.foreign())
  await s.native.promote()
  assert.deepEqual(s.books.settled, [], "the foreign promotion proves nothing")
  await s.native.promote()
  assert.deepEqual(s.books.settled, [HANDED])
  await s.native.promote()
  assert.deepEqual(s.books.settled, [HANDED])
  assert.deepEqual(s.transcript.map(input => input.metadata.source), ["foreign", CHAT_SOURCE, "foreign"])
  await s.quiet()
})

test("another plugin's idle hook admits an input beside this package's: one more run promotes both, and the batch is handed once", async t => {
  const s = await session(t, [uid(1)])
  await s.native.execution(round => { if (round === 1) s.native.inbox.push(s.native.foreign()) })
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.transcript.length, 2)
  await s.quiet()
})

// ---- the cap, with executions that another plugin extends --------------------------------------------------------------------

test("another plugin extends an execution ten times while nothing waits: the runs spend nothing of this package's allowance", async t => {
  const s = await session(t, [])
  let waiting = 0
  await s.native.execution(round => {
    if (round <= 10) s.native.inbox.push(s.native.foreign())
    if (round >= 10 && waiting < 3) s.more(uid(++waiting)) // the first messages come in the tenth run
  })
  assert.deepEqual(s.books.settled, [HANDED, HANDED, HANDED])
  assert.deepEqual(s.books.claims, [[uid(1)], [uid(2)], [uid(3)]])
  await s.quiet()
})

test("another plugin extends an execution past the cap: three deliveries in it, the rest is not claimed, and the next execution hands it once", async t => {
  const s = await session(t, [uid(1)])
  let rounds = 0
  await s.native.execution(round => {
    rounds = round
    if (round > 1 && round <= 5) s.more(uid(round))
    if (round <= 8) s.native.inbox.push(s.native.foreign()) // its inputs and their promotions clear no count
  })
  assert.equal(rounds, 9)
  assert.deepEqual(s.books.claims, [[uid(1)], [uid(2)], [uid(3)]])
  assert.deepEqual(s.books.settled, [HANDED, HANDED, HANDED])
  await s.native.execution()
  assert.deepEqual(s.books.claims.slice(3), [[uid(4), uid(5)]])
  assert.deepEqual(s.books.settled, [HANDED, HANDED, HANDED, HANDED])
  assert.equal(new Set(s.shown()).size, 4)
  assert.equal(s.shown().length, 4)
  const last = s.transcript.filter(input => input.metadata.source === CHAT_SOURCE).at(-1)
  for (const id of [uid(4), uid(5)]) assert.ok(last.text.includes(id), `the last input shows ${id}`)
  await s.quiet()
})

// ---- an execution that another plugin starts ---------------------------------------------------------------------------------

test("another plugin starts an execution while the claim is out: the batch is admitted once and handed by its own event", async t => {
  const s = await session(t, [uid(1)], { claim: () => s.native.started() })
  await s.native.idle()
  await flush()
  assert.deepEqual(s.admitted(), [inboxIDOf(attemptID(1))])
  assert.deepEqual(s.books.settled, [])
  await s.native.promote()
  assert.deepEqual(s.books.settled, [HANDED])
  await s.quiet()
})

test("another plugin starts an execution, and its idle hook runs, while this package's input waits: nothing more is admitted, and the batch is handed once", async t => {
  const s = await session(t, [uid(1)])
  s.native.started()
  await s.native.idle()
  s.native.started()
  await flush()
  assert.deepEqual(s.books.settled, [], "a foreign start does not end the open attempt")
  await s.native.idle()
  assert.deepEqual(s.admitted(), [inboxIDOf(attemptID(1))])
  assert.equal(s.books.claims.length, 1)
  await s.native.promote()
  assert.deepEqual(s.books.settled, [HANDED])
  await s.quiet()
})

test("another plugin's work holds this package's input past its reservation: uncertain, not admitted again, and the late promotion changes nothing", async t => {
  const s = await session(t, [uid(1)])
  s.native.started()
  await s.native.idle()
  s.native.inbox.unshift(s.native.foreign())
  await s.native.promote()
  s.clock.advance(RESERVATION_MS - 1)
  await flush()
  assert.deepEqual(s.books.settled, [])
  s.clock.advance(1)
  await flush()
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  await s.native.promote()
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  assert.deepEqual(s.shown(), [inboxIDOf(attemptID(1))])
  await s.quiet()
})
