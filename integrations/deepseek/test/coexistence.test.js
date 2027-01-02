import nodeTest from "node:test"
import assert from "node:assert/strict"
import { createDelivery, CHAT_SOURCE_KIND } from "../lib/delivery.js"
import { createLifecycle } from "../lib/lifecycle.js"
import { CHAT_PREFIX } from "../lib/channel.js"

// Issue #164: another plugin steers the same DSH agent and starts its turns. The producers are independent: they share no
// protocol and have no priority. The real lifecycle and the real native half run over a double that models one agent with two
// producers: a steer enters the inbox, an idle agent starts a turn and claims the inbox before `steer` returns, and a running
// one claims it at its next step. A maintenance task refuses another one, and a steer inside it wakes the agent when it ends,
// unless the task was cancelled with the cause `disposed`.
// The worker double keeps the ledger's rule (agent_chat/deliveries.py).
const config = {
  chatEnabled: true, directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token", python: "/usr/bin/python3",
}
const ROOM = "33333333-3333-4333-8333-333333333333"
const HANDED = { outcome: "handed", reason: null }
const UNCERTAIN = { outcome: "uncertain", reason: "transport_ambiguous" }
const HANDOFF_MS = 5_000
const POLL_MS = 2_000
const HEARTBEAT_MS = 30_000
const uid = number => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`
const flush = async () => { for (let index = 0; index < 4; index += 1) await new Promise(resolve => setImmediate(resolve)) }
// A delivery that never settles fails its test instead of holding the run.
const test = (name, fn) => nodeTest(name, { timeout: 10_000 }, fn)

// A batch is offered again only after `failed` or `deferred`, until three of its attempts count (a `busy`, `plan`, `stopped`
// or `muted` deferral does not), never after `handed` or `uncertain`, and never while an attempt is open. `violations` lists
// every request that breaks the rule. The backoff between attempts is not modelled. With `gated` set, nothing is offered
// while the last heartbeat reported a state that blocks delivery, as in the core. `on` runs when an operation is asked, before
// its answer.
function ledger(ids, on) {
  const done = new Set()
  const violations = []
  const claims = []
  const settled = []
  const beats = [] // the state of each heartbeat, as the package reports it to the server
  let batch = null // { ids, counted, open }: the newest batch while it can still be offered or settled
  let attempts = 0
  const offer = () => {
    if (batch) return batch.open || batch.counted >= 3 ? [] : batch.ids
    return ids.filter(id => !done.has(id))
  }
  const books = {
    violations, claims, settled, beats, gated: false,
    answer(op, fields) {
      on(op)
      if (op === "heartbeat") beats.push(fields.state)
      const last = beats.at(-1)
      const blocked = books.gated && (!last || last.stopped || last.plan_mode || last.native_state === "unknown")
      if (op === "pending") return { messages: blocked ? [] : offer() }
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
  return books
}

// A joined agent after a Web prompt, idle, with one message waiting. `on[op]` runs once, when that operation is asked.
async function session(on = {}) {
  const handlers = new Map()
  const bus = { on(name, fn) { handlers.set(name, [...(handlers.get(name) ?? []), fn]) } }
  const fire = (name, payload) => { for (const fn of handlers.get(name) ?? []) fn(payload) }
  const transcript = [] // the messages the agent claimed, in order
  const steered = [] // this package's steers
  const state = { plan: false, now: 1_000 }
  const timers = []
  const intervals = [] // the lifecycle's own timers: the heartbeat and the delivery poll
  const inserted = [] // a foreign plugin's listeners on agent/inbox/inserted
  let delivery = null
  let claimed = 0
  let task = null // the maintenance task that owns the agent: { wake, disposed }
  const agent = {
    id: "native-1", status: "idle", session: { id: "native-1", header: {} },
    inbox: {
      nextStep: [], nextTurn: [],
      remove(id) {
        const at = agent.inbox.nextStep.findIndex(message => message.id === id)
        if (at < 0) return false
        const [message] = agent.inbox.nextStep.splice(at, 1)
        delivery?.onDiscarded(message)
        return true
      },
    },
    steer(message) {
      if (message.source.kind === CHAT_SOURCE_KIND) steered.push(message)
      agent.inbox.nextStep.push(message)
      delivery.onInserted(message)
      for (const fn of inserted.splice(0)) fn(message)
      if (task) task.wake = true
      else if (agent.status === "idle") { agent.status = "running"; native.step() }
    },
    runMaintenance(job) {
      if (task || agent.status !== "idle") throw new Error("the agent already has active work")
      task = { wake: false, disposed: false }
      return (async () => { try { return await job() } finally { native.endMaintenance() } })()
    },
    cancel(cause, { keepInbox }) {
      assert.equal(keepInbox, true, "nothing that is parked is dropped")
      if (task && cause.kind === "disposed") task.disposed = true
    },
  }
  const native = {
    agent,
    foreign: (extra = {}) => ({ id: `foreign-${transcript.length}`, role: "user", source: { kind: "plugin:foreign" }, content: [{ type: "text", text: "foreign" }], ...extra }),
    limit: Infinity, // how many inputs one step claims
    // DSH's `agent.inject`: the item waits for the next step of a turn that something else starts, and nothing wakes the agent.
    park(message) { agent.inbox.nextStep.push(message); delivery.onInserted(message) },
    start() { agent.status = "running" },
    endMaintenance() {
      const { wake, disposed } = task
      task = null
      if (wake && !disposed && agent.status === "idle" && agent.inbox.nextStep.length) { native.start(); native.step() }
    },
    // The running agent's next step claims the inbox.
    step() {
      for (const message of agent.inbox.nextStep.splice(0, native.limit)) { claimed += 1; transcript.push(message); delivery.onClaimed(message) }
    },
    end() { agent.status = "idle"; agent.inbox.nextTurn.length = 0; if (agent.inbox.nextStep.length) { native.start(); native.step(); agent.status = "idle" } },
    onInserted: fn => inserted.push(fn),
    claimed: () => claimed,
  }
  const ctx = {
    agents: { get: id => (id === agent.id ? agent : undefined), list: () => [agent] },
    logger: { warn() {} },
    get: name => (name === "sessionProjections" ? { snapshot: () => ({ values: { plan: { active: state.plan, pending: false } } }) } : undefined),
  }
  const clock = {
    now: () => state.now,
    setTimeoutImpl: (fn, ms) => { const timer = { fn, at: state.now + ms, live: true }; timers.push(timer); return timer },
    clearTimeoutImpl: timer => { if (timer) timer.live = false },
  }
  delivery = createDelivery(ctx, agent, clock)
  const books = ledger([uid(1)], op => { const fn = on[op]; delete on[op]; fn?.(native, state) })
  let close
  const closed = new Promise(resolve => { close = resolve })
  const worker = {
    ready: Promise.resolve({
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: ROOM, host: "synthetic-host", harness: "deepseek", instance_file: "/tmp/agent-chat-state/boot-1.json",
    }),
    closed,
    request: (op, fields) => Promise.resolve(books.answer(op, fields)),
    stop() { close({ code: 0, signal: null }); return closed },
  }
  const hold = on.pending // the join's own poll asks while the agent is still stopped
  delete on.pending
  const lifecycle = createLifecycle(bus, delivery, config, {
    startProcess: () => worker, now: clock.now, random: () => 0,
    setTimeoutImpl: () => 0, clearTimeoutImpl: () => {}, setIntervalImpl: (fn, ms) => { intervals.push({ fn, ms }); return 0 },
    clearIntervalImpl: () => {},
  })
  fire("session_start", { nativeSessionId: "native-1" })
  await flush()
  if (hold) on.pending = hold
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  fire("input", { source: "local" })
  const ours = () => transcript.filter(message => message.content[0].text.startsWith(CHAT_PREFIX) && message.source.kind === CHAT_SOURCE_KIND)
  return {
    lifecycle, delivery, native, state, steered, books, transcript, ours, intervals,
    advance(ms) {
      state.now += ms
      for (const timer of timers.filter(item => item.live && item.at <= state.now)) { timer.live = false; timer.fn() }
    },
    // Nothing more is claimed, settled, steered or shown, idle or in a turn.
    async quiet() {
      const before = [books.claims.length, books.settled.length, steered.length, ours().length]
      native.end()
      await lifecycle.poll()
      native.start()
      await lifecycle.poll()
      native.end()
      await lifecycle.poll()
      assert.deepEqual([books.claims.length, books.settled.length, steered.length, ours().length], before)
      assert.deepEqual(books.violations, [])
    },
  }
}

test("control: with no other producer an idle agent is steered the batch once and it settles handed", async () => {
  const s = await session()
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

// ---- a foreign steer or turn between the idle check and the steer -----------------------------------------------------------

for (const [op, claims] of [["pending", 0], ["claim", 1], ["status", 1]]) {
  for (const [what, act] of [
    ["starts a turn", native => native.start()],
    ["steers the agent, and its turn starts", native => native.agent.steer(native.foreign())],
    ["leaves an item parked for the next step of an idle agent", native => native.agent.inbox.nextStep.push(native.foreign())],
    ["leaves an item parked for the next turn of an idle agent", native => native.agent.inbox.nextTurn.push(native.foreign())],
  ]) {
    test(`another plugin ${what} while the ${op} request is out: nothing is steered into it, and the batch is handed once after it`, async () => {
      const s = await session({ [op]: act })
      await s.lifecycle.poll()
      assert.deepEqual(s.steered, [], "nothing was steered beside the foreign input")
      assert.equal(s.books.claims.length, claims)
      assert.deepEqual(s.books.settled, claims ? [{ outcome: "deferred", reason: "busy" }] : [])
      await s.lifecycle.poll()
      assert.equal(s.books.claims.length, claims, "no claim while the foreign input is there")
      s.native.end()
      await s.lifecycle.poll()
      assert.equal(s.steered.length, 1)
      assert.equal(s.ours().length, 1)
      assert.deepEqual(s.books.settled.at(-1), HANDED)
      assert.equal(s.books.settled.length, claims + 1)
      await s.quiet()
    })
  }
}

test("another plugin turns Plan Mode on while the claim is out: nothing is delivered in it, and the batch is handed once afterwards", async () => {
  const s = await session({ claim: (_native, state) => { state.plan = true } })
  await s.lifecycle.poll()
  await s.lifecycle.poll()
  assert.deepEqual(s.steered, [])
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "plan" }])
  s.state.plan = false
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "plan" }, HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

// ---- a foreign producer that acts inside this package's steer ---------------------------------------------------------------

test("another plugin answers this package's inserted event with a steer of its own, and the first step claims only that: not handed until this package's own claim, once", async () => {
  const s = await session()
  s.native.onInserted(own => {
    s.native.agent.inbox.nextStep.unshift(s.native.foreign({ source: own.source, content: own.content }))
    s.native.limit = 1
  })
  const polling = s.lifecycle.poll()
  await flush()
  assert.equal(s.native.claimed(), 1)
  assert.deepEqual(s.books.settled, [], "the foreign claim inside the call proves nothing")
  s.native.limit = Infinity
  s.native.step()
  await polling
  assert.equal(s.native.claimed(), 2)
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.steered.length, 1)
  await s.quiet()
})

// A foreign turn starts inside the call, so the agent runs and this package's message waits for the next step of that turn.
async function raced() {
  const s = await session()
  s.native.onInserted(() => s.native.start())
  const polling = s.lifecycle.poll()
  await flush()
  assert.equal(s.steered.length, 1)
  assert.equal(s.native.claimed(), 0)
  assert.deepEqual(s.books.settled, [], "running is not proof: not handed before the claim event")
  return { s, polling, own: s.steered[0] }
}

test("foreign claim and discard events of a similar shape do not settle the delivery: only the claim of this delivery's id does, once", async () => {
  const { s, polling, own } = await raced()
  for (const message of [
    { ...own, id: "foreign-1" }, // the same source and text under another id
    { ...own, id: undefined },
    { ...own, id: own.id.toUpperCase() + "x" },
    { source: own.source, content: own.content, role: "user" },
    undefined,
  ]) {
    s.delivery.onClaimed(message)
    s.delivery.onDiscarded(message)
  }
  s.delivery.onInserted(s.native.foreign()) // a plugin's input is not a Web prompt: it fences nothing
  await flush()
  assert.deepEqual(s.books.settled, [], "none of them is this delivery's event")
  s.native.step()
  await polling
  assert.deepEqual(s.books.settled, [HANDED])
  s.delivery.onClaimed(own) // a repeat of the exact event
  s.delivery.onDiscarded(own)
  await flush()
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

test("the foreign turn reaches no step within the hand-off's 5 seconds: the steer is taken back, deferred busy, and the batch is handed once after the turn", async () => {
  const { s, polling, own } = await raced()
  s.advance(HANDOFF_MS - 1)
  await flush()
  assert.deepEqual(s.books.settled, [])
  s.advance(1)
  await polling
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "busy" }])
  assert.deepEqual(s.native.agent.inbox.nextStep, [], "the message is out of the inbox, so no later step runs it")
  s.native.step()
  s.native.end()
  assert.deepEqual(s.ours(), [])
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "busy" }, HANDED])
  assert.equal(s.ours().length, 1)
  assert.notEqual(s.ours()[0].id, own.id)
  await s.quiet()
})

test("the foreign plugin cancels the inbox with this package's message in it: deferred, and the batch is handed once after the turn", async () => {
  const { s, polling, own } = await raced()
  assert.equal(s.native.agent.inbox.remove(own.id), true)
  await polling
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "stopped" }])
  s.native.end()
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "stopped" }, HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

test("the foreign plugin takes this package's message out of the inbox with no event: uncertain, never handed, and not steered again", async () => {
  const { s, polling } = await raced()
  s.native.agent.inbox.nextStep.length = 0
  s.advance(HANDOFF_MS)
  await polling
  assert.deepEqual(s.books.settled, [UNCERTAIN])
  await s.quiet()
})

test("maintenance that another plugin runs refuses the steer: nothing enters the inbox, deferred busy, and the batch is handed once afterwards", async () => {
  const s = await session()
  let end
  const maintenance = s.native.agent.runMaintenance(() => new Promise(resolve => { end = resolve }))
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "busy" }])
  assert.deepEqual(s.steered, [], "nothing was steered into the task")
  assert.deepEqual(s.native.agent.inbox.nextStep, [])
  end()
  await maintenance
  assert.equal(s.native.agent.status, "idle", "no turn follows the task")
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "busy" }, HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

// ---- DSH's own Plan Mode notice, parked while the agent is idle (#208) ------------------------------------------------------
// DSH's plan-mode service parks it with `agent.inject` when Plan Mode is switched between turns and the last request described
// the other mode: it waits for the next step of a turn that something else starts, and no turn starts for it. The rig's steer
// claims every item of nextStep in order, as the first step of a DSH turn does. Nothing here is a prompt: the lifecycle's own
// timers are the only thing that asks again.
const LEFT = "The user switched this session back to the default mode."
const planNotice = (id, text) => ({ id, role: "user", source: { kind: "plan-mode", form: "notice", summary: text }, content: [{ type: "text", text }] })
const operatorPrompt = native => native.foreign({ id: "prompt-1", source: { kind: "user", rpcId: "rpc-9" } })
const tick = async (s, ms) => { s.intervals.find(timer => timer.ms === ms).fn(); await flush() }

test("another plugin removes this package's message in its inserted listener with the notice parked: deferred, no turn for the notice alone, and the batch is handed once afterwards", async () => {
  const s = await session()
  s.native.park(planNotice("notice-off", LEFT))
  s.native.onInserted(own => { assert.equal(s.native.agent.inbox.remove(own.id), true) })
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "stopped" }])
  assert.equal(s.native.agent.status, "idle")
  assert.deepEqual(s.transcript, [], "nothing ran")
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "stopped" }, HANDED])
  assert.deepEqual(s.transcript.map(message => message.id), ["notice-off", s.steered[1].id])
  await s.quiet()
})

test("Plan Mode and then `/plan off` with the notice parked: no claim in Plan Mode, and the first poll after the next heartbeat hands the batch, with no prompt", async () => {
  const s = await session()
  await tick(s, HEARTBEAT_MS) // the state after the Web prompt is published
  s.books.gated = true
  s.state.plan = true // Plan Mode is on, and an earlier turn has already told the model
  for (let count = 0; count < 3; count += 1) await tick(s, POLL_MS)
  assert.deepEqual(s.books.claims, [], "the question is offered at every poll and never claimed in Plan Mode")
  await tick(s, HEARTBEAT_MS) // the server learns of Plan Mode and offers nothing
  s.state.plan = false // `/plan off`: the logged change, then the notice, with no input and no agent event
  s.native.park(planNotice("notice-off", LEFT))
  await tick(s, POLL_MS)
  assert.deepEqual(s.steered, [], "the server still holds Plan Mode")
  await tick(s, HEARTBEAT_MS)
  await tick(s, POLL_MS)
  assert.deepEqual(s.books.settled, [HANDED])
  assert.deepEqual(s.transcript.map(message => message.id), ["notice-off", s.steered[0].id], "one step: the notice, then the message")
  assert.deepEqual(s.native.agent.inbox.nextStep, [])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})

test("a parked notice is reported to peers as idle, not busy; another parked item is busy, and Plan Mode is plan_mode", async () => {
  const s = await session()
  const beat = async () => { await tick(s, HEARTBEAT_MS); return s.books.beats.at(-1) }
  s.native.park(planNotice("notice-off", LEFT))
  assert.deepEqual(await beat(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: true })
  s.native.agent.inbox.nextTurn.push(operatorPrompt(s.native))
  assert.deepEqual(await beat(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: true })
  s.native.agent.inbox.nextTurn.length = 0
  s.state.plan = true
  assert.deepEqual(await beat(), { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
})

test("a notice is parked and an operator prompt arrives while the claim request is out: nothing is steered into it, and the batch is handed once after its turn", async () => {
  const s = await session({ claim: native => native.agent.inbox.nextTurn.push(operatorPrompt(native)) })
  s.native.park(planNotice("notice-off", LEFT))
  await s.lifecycle.poll()
  assert.equal(s.books.claims.length, 1, "the notice alone did not hold the claim")
  assert.deepEqual(s.steered, [], "the check right before the steer saw the prompt")
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "busy" }])
  s.native.end()
  await s.lifecycle.poll()
  assert.deepEqual(s.books.settled, [{ outcome: "deferred", reason: "busy" }, HANDED])
  assert.equal(s.ours().length, 1)
  await s.quiet()
})
