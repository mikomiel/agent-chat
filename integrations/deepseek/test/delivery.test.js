import test from "node:test"
import assert from "node:assert/strict"
import { CHAT_SOURCE_KIND, createDelivery, normalizeTitle } from "../lib/delivery.js"

const ATTEMPT = "44444444-4444-4444-8444-444444444444"
const DEADLINE = 1000 + 5000

function fakeAgent({ status = "idle", removeResult = true, removeThrows = false,
  throwSteer = false, runningAfterSteer = true, beforeSteer = null } = {}) {
  const steers = []
  const removed = []
  const agent = {
    id: "native-1",
    status,
    session: { id: "native-1", header: {} },
    inbox: {
      nextStep: [],
      nextTurn: [],
      remove(id) {
        removed.push(id)
        if (removeThrows) throw new Error("remove refused")
        return removeResult
      },
    },
    steer(message) {
      steers.push(message)
      if (beforeSteer) beforeSteer(message)
      if (throwSteer) throw new Error("native steer refused")
      if (runningAfterSteer) agent.status = "running"
    },
    runMaintenance: async task => await task(),
  }
  return { agent, steers, removed }
}

// `registry` is the DSH surface: `rc.1` is 0.2.2-rc.1 (roots() and isOwnedBy());
// `rc.2+` is 0.2.2-rc.2 and later (get() and list() only).
function fakeCtx(agent, { plan = { active: false, pending: false }, planUnreadable = false,
  title, titleThrows = false, titleOwner = true, registry = "rc.1" } = {}) {
  const get = id => (id === agent.id ? agent : undefined)
  return {
    agents: registry === "rc.1"
      ? { get, isOwnedBy: () => false, roots: () => [agent] }
      : { get, list: () => [agent] },
    logger: { warn() {} },
    get(name) {
      if (name === "sessionProjections") {
        if (planUnreadable) return { snapshot() { throw new Error("plan unit unavailable") } }
        return { snapshot: () => ({ values: { plan } }) }
      }
      if (name === "sessionTitle") {
        if (!titleOwner) return undefined
        return {
          get: () => {
            if (titleThrows) throw new Error("title read failed")
            return title === undefined ? undefined : { title }
          },
        }
      }
      return undefined
    },
  }
}

const options = { now: () => 1000, setTimeoutImpl: () => 1, clearTimeoutImpl: () => {} }

function setup(agentOptions, ctxOptions) {
  const fake = fakeAgent(agentOptions)
  const ctx = fakeCtx(fake.agent, ctxOptions)
  return { ...fake, ctx, delivery: createDelivery(ctx, fake.agent, options) }
}

test("a new delivery object starts stopped; only a Web prompt clears it", () => {
  const { delivery } = setup()
  assert.equal(delivery.state(), "stopped")
  assert.equal(delivery.onInserted({ source: { kind: "plugin:other" } }), false)
  assert.equal(delivery.state(), "stopped")
  assert.equal(delivery.onInserted({ source: { kind: "user" } }), false)
  assert.equal(delivery.state(), "stopped")
  assert.equal(delivery.onInserted({ source: { kind: "user", rpcId: "" } }), false)
  assert.equal(delivery.state(), "stopped")
  assert.equal(delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } }), true)
  assert.equal(delivery.state(), null)
})

test("Plan Mode refuses delivery and is reported as its own heartbeat bit", () => {
  const { delivery, steers } = setup({}, { plan: { active: true, pending: false } })
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  assert.equal(delivery.state(), "plan")
  assert.deepEqual(delivery.heartbeatState(), {
    native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false,
  })
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.equal(steers.length, 0)
  return result.then(value => assert.deepEqual(value, { outcome: "deferred", reason: "plan" }))
})

test("a pending Plan Mode selection also refuses delivery", () => {
  const { delivery } = setup({}, { plan: { active: false, pending: true } })
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  assert.equal(delivery.state(), "plan")
})

test("an unreadable plan projection latches stopped and reports unknown", () => {
  const { delivery } = setup({}, { planUnreadable: true })
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  assert.equal(delivery.state(), "unknown")
  assert.deepEqual(delivery.heartbeatState(), {
    native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false,
  })
  assert.equal(delivery.state(), "stopped")
})

test("an idle empty agent is eligible", () => {
  const { delivery } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  assert.equal(delivery.state(), null)
})

test("a parked inbox item or a running turn reports busy", () => {
  const { delivery, agent } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  agent.inbox.nextStep.push({ id: "parked" })
  assert.equal(delivery.state(), "busy")
  agent.inbox.nextStep.length = 0
  agent.status = "running"
  assert.equal(delivery.state(), "busy")
})

test("a real claim event is the only source of handed", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.equal(steers.length, 1)
  assert.equal(steers[0].role, "user")
  assert.deepEqual(steers[0].source, { kind: "plugin:agent-chat" })
  assert.match(steers[0].content[0].text, /^SessionYard message\(s\) delivered by the native adapter\.\n/)
  delivery.onClaimed({ id: steers[0].id })
  assert.deepEqual(await result, { outcome: "handed", reason: null })
})

test("a claim that fires inside steer still resolves handed", async () => {
  const hook = {}
  const fake = fakeAgent({ beforeSteer: message => hook.beforeSteer?.(message) })
  const ctx = fakeCtx(fake.agent)
  const delivery = createDelivery(ctx, fake.agent, options)
  hook.beforeSteer = message => delivery.onClaimed({ id: message.id })
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(result, { outcome: "handed", reason: null })
  assert.equal(fake.removed.length, 0)
})

test("a steer throw retracts the item and fails, which the server counts", async () => {
  const fake = setup({ throwSteer: true })
  fake.delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await fake.delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(result, { outcome: "failed", reason: "native_unavailable" })
  assert.equal(fake.removed.length, 1)
})

test("a steer throw with a failed removal is uncertain, never replayed", async () => {
  const fake = setup({ throwSteer: true, removeResult: false })
  fake.delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await fake.delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(result, { outcome: "uncertain", reason: "transport_ambiguous" })
})

test("a steer that leaves the agent idle is retracted, which counts: no turn started", async () => {
  const fake = setup({ runningAfterSteer: false })
  fake.delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await fake.delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(result, { outcome: "failed", reason: "native_unavailable" })
  assert.equal(fake.removed.length, 1)
})

for (const [name, change] of [
  ["cannot be read", agent => Object.defineProperty(agent, "status", { get() { throw new Error("status unavailable") } })],
  ["is not one this package knows", agent => { agent.status = "compacting" }],
]) {
  test(`a steer after which the status ${name} is retracted as unknown, which counts`, async () => {
    const fake = setup({ runningAfterSteer: false, beforeSteer: () => change(fake.agent) })
    fake.delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
    const result = await fake.delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
    assert.deepEqual(result, { outcome: "deferred", reason: "unknown" })
    assert.equal(fake.removed.length, 1)
  })
}

test("a status that cannot be read after a steer whose removal fails is uncertain", async () => {
  const fake = setup({ runningAfterSteer: false, removeResult: false, beforeSteer: () => { fake.agent.status = "compacting" } })
  fake.delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await fake.delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(result, { outcome: "uncertain", reason: "transport_ambiguous" })
})

test("an unclaimed steer is retracted when the handoff timer expires", async () => {
  let timer = null
  const fake = fakeAgent()
  const ctx = fakeCtx(fake.agent)
  const delivery = createDelivery(ctx, fake.agent, {
    now: () => 1000, setTimeoutImpl: fn => { timer = fn; return 1 }, clearTimeoutImpl: () => {},
  })
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.equal(typeof timer, "function")
  timer()
  assert.deepEqual(await result, { outcome: "deferred", reason: "busy" })
  assert.equal(fake.removed.length, 1)
})

test("a discard of our own steered id defers as stopped", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  delivery.onDiscarded({ id: steers[0].id })
  assert.deepEqual(await result, { outcome: "deferred", reason: "stopped" })
})

test("a mute or an unknown mute defers without steering", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const muted = await delivery.sendChat(delivery.capture(), { content: "notice", attemptId: ATTEMPT, deadline: DEADLINE, muted: true })
  assert.deepEqual(muted, { outcome: "deferred", reason: "muted" })
  const unknown = await delivery.sendChat(delivery.capture(), { content: "notice", attemptId: ATTEMPT, deadline: DEADLINE })
  assert.deepEqual(unknown, { outcome: "deferred", reason: "unknown" })
  assert.equal(steers.length, 0)
})

test("an expired reservation is uncertain and never steers", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await delivery.deliver({ content: "notice", attemptId: ATTEMPT }, 1000)
  assert.deepEqual(result, { outcome: "uncertain", reason: "transport_ambiguous" })
  assert.equal(steers.length, 0)
})

// The lifecycle counts a reservation on a clock that a suspend does not stop and hands the delivery that count as `left()`, beside
// `deadline`, the end of the reservation on the wall clock, which only the replay guard keeps. `left` alone bounds the hand-over.
test("a reservation that the lifecycle counts as spent never steers, whatever the deadline on the wall clock says", async () => {
  const { delivery, agent, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  let probes = 0
  const { runMaintenance } = agent
  agent.runMaintenance = task => { probes += 1; return runMaintenance(task) }
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE, () => 0)
  assert.equal(steers.length, 0)
  assert.equal(probes, 0, "the entry check refuses before the phase is probed")
  assert.deepEqual(await result, { outcome: "uncertain", reason: "transport_ambiguous" })
})

test("a deadline that is past on the wall clock does not end a reservation that the lifecycle counts as running", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, 500, () => 5_000)
  assert.equal(steers.length, 1)
  delivery.onClaimed({ id: steers[0].id })
  assert.deepEqual(await result, { outcome: "handed", reason: null })
})

// The wall clock counts only when no `left` is given. Any other `left` that is no function is a wiring mistake: it fails, it never falls back.
test("a left that is no function fails the delivery and steers nothing", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  for (const left of [5_000, "5000", {}, 0, false]) {
    const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE, left)
    assert.equal(steers.length, 0, `left ${JSON.stringify(left)}`)
    assert.deepEqual(await result, { outcome: "failed", reason: "native_unavailable" }, `left ${JSON.stringify(left)}`)
  }
})

test("the wait for the claim event ends with what the lifecycle counts as left, not with a deadline that is further away", async () => {
  const delays = []
  const fake = fakeAgent()
  const delivery = createDelivery(fakeCtx(fake.agent), fake.agent, {
    now: () => 1000, setTimeoutImpl: (_fn, ms) => { delays.push(ms); return 1 }, clearTimeoutImpl: () => {},
  })
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  void delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE, () => 2_000)
  assert.deepEqual(delays, [2_000], "the 5 seconds that the deadline leaves are cut to what is left")
})

// The last look at the budget comes inside the task that steers. A pause that spends the reservation after the entry check, here
// while the phase is probed, leaves nothing steered, and the batch settles as an expired reservation does.
test("a pause that spends the reservation after the entry check steers nothing", async () => {
  const { delivery, agent, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  let spent = false
  const { runMaintenance } = agent
  agent.runMaintenance = task => { spent = true; return runMaintenance(task) }
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE, () => (spent ? 0 : 5_000))
  assert.equal(steers.length, 0)
  assert.deepEqual(await result, { outcome: "uncertain", reason: "transport_ambiguous" })
})

test("an attempt id is never replayed", async () => {
  const fake = setup()
  const { delivery, steers } = fake
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const first = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  delivery.onClaimed({ id: steers[0].id })
  assert.deepEqual(await first, { outcome: "handed", reason: null })
  fake.agent.status = "idle"
  const replay = await delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(replay, { outcome: "uncertain", reason: "transport_ambiguous" })
  assert.equal(steers.length, 1)
})

test("a throwing removal after a steer throw is uncertain", async () => {
  const fake = setup({ throwSteer: true, removeThrows: true })
  fake.delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const result = await fake.delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(result, { outcome: "uncertain", reason: "transport_ambiguous" })
})

test("content outside the notice budget or a malformed attempt id fails without steering", async () => {
  const { delivery, steers } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const oversized = await delivery.deliver({ content: "x".repeat(9000), attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(oversized, { outcome: "failed", reason: "native_unavailable" })
  const malformed = await delivery.deliver({ content: "notice", attemptId: "not-a-uuid" }, DEADLINE)
  assert.deepEqual(malformed, { outcome: "failed", reason: "native_unavailable" })
  assert.equal(steers.length, 0)
})

const userStop = { kind: "aborted", reason: { kind: "user" } }

async function claimedTurn() {
  const state = setup()
  const { delivery, steers } = state
  delivery.onInserted({ source: { kind: "user", rpcId: "first" } })
  const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  delivery.onClaimed(steers[0])
  assert.deepEqual(await result, { outcome: "handed", reason: null })
  return { ...state, message: steers[0] }
}

test("Stop removes only the returned chat claim after turn/end finishes publishing", async () => {
  const { agent, delivery, message } = await claimedTurn()
  const other = { ...message, id: "another-notice" }
  const prompt = { id: "prompt", source: { kind: "user", rpcId: "next" } }
  const queue = agent.inbox.nextTurn
  queue.push(message, prompt, other)
  assert.equal(delivery.onInserted(message), false)
  let publishing = true
  agent.inbox.remove = id => {
    if (publishing) throw new Error("cannot append from a turn/end listener")
    const [item] = queue.splice(queue.findIndex(row => row.id === id), 1)
    delivery.onDiscarded(item)
    return true
  }
  delivery.onTurnEnd(userStop)
  assert.equal(delivery.state(), "stopped")
  publishing = false
  await Promise.resolve()
  assert.deepEqual(queue, [prompt, other])
  assert.equal(delivery.state(), "stopped")
  assert.equal(delivery.onInserted(queue.shift()), true)
})

test("a completed turn, a different source or a retired agent cannot lose an inbox item", async () => {
  for (const kind of ["complete", "other abort", "source", "disposed", "replacement", "absent"]) {
    const { agent, ctx, delivery, message, removed } = await claimedTurn()
    if (kind !== "absent") agent.inbox.nextTurn.push(kind === "source"
      ? { ...message, source: { kind: "user", rpcId: "input" } } : message)
    if (kind === "complete") delivery.onTurnEnd({ kind: "completed" })
    if (kind === "other abort") delivery.onTurnEnd({ kind: "aborted", reason: { kind: "hook" } })
    delivery.onTurnEnd(userStop)
    if (kind === "disposed") delivery.dispose()
    if (kind === "replacement") ctx.agents.get = () => ({ ...agent })
    await Promise.resolve()
    assert.deepEqual(removed, [], kind)
  }
})

test("a refused or unreadable return keeps Stop latched and logs no message content", async () => {
  for (const kind of ["refused", "throws", "unreadable"]) {
    const { agent, ctx, delivery, message } = await claimedTurn()
    const warnings = []
    ctx.logger.warn = text => warnings.push(text)
    agent.inbox.nextTurn = kind === "unreadable" ? undefined : [message]
    agent.inbox.remove = () => {
      if (kind === "throws") throw new Error("private prompt")
      return false
    }
    delivery.onTurnEnd(userStop)
    await Promise.resolve()
    assert.equal(delivery.state(), "stopped")
    assert.deepEqual(warnings, ["sessionyard: could not remove a returned message after Stop"])
  }
})

test("an operator Stop latches the stop until the next Web prompt", () => {
  const { delivery } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  assert.equal(delivery.state(), null)
  delivery.onTurnEnd({ kind: "aborted", reason: { kind: "user" } })
  assert.equal(delivery.state(), "stopped")
  delivery.onTurnEnd({ kind: "aborted", reason: { kind: "plugin" } })
  assert.equal(delivery.state(), "stopped")
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-2" } })
  assert.equal(delivery.state(), null)
})

test("dispose retracts a pending delivery and refuses further ones", async () => {
  const { delivery, steers, removed } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const pending = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  delivery.dispose()
  assert.deepEqual(await pending, { outcome: "deferred", reason: "stale_binding" })
  assert.equal(removed.length, 1)
  const after = await delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
  assert.deepEqual(after, { outcome: "failed", reason: "native_unavailable" })
  assert.equal(steers.length, 1)
})

test("disable reports offline and refuses delivery", async () => {
  const { delivery } = setup()
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  delivery.disable()
  assert.equal(delivery.state(), "offline")
  assert.deepEqual(delivery.heartbeatState(), {
    native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false,
  })
  assert.deepEqual(await delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE),
    { outcome: "failed", reason: "native_unavailable" })
})

test("the optional title is normalized and omitted when unusable or absent", () => {
  const withTitle = setup({}, { title: " \u0000synthetic\u202e title " })
  assert.equal(withTitle.delivery.heartbeatState().title, "synthetic title")
  const absent = setup({}, { titleOwner: false })
  assert.equal("title" in absent.delivery.heartbeatState(), false)
  const throwing = setup({}, { titleThrows: true })
  assert.equal("title" in throwing.delivery.heartbeatState(), false)
  const unset = setup({}, { title: undefined })
  assert.equal("title" in unset.delivery.heartbeatState(), false)
  assert.equal(normalizeTitle("a".repeat(200)), "a".repeat(128))
  assert.equal(normalizeTitle("\u202e\u0000"), undefined)
  assert.equal(normalizeTitle("emoji \ud83d cut"), "emoji \ufffd cut")
  assert.equal(normalizeTitle("emoji \ud83d cut").isWellFormed(), true)
  assert.equal(normalizeTitle(42), undefined)
})

for (const registry of ["rc.1", "rc.2+"]) {
  test(`the delivery needs only get() from the registry (${registry} registry)`, async () => {
    const { delivery, steers, ctx } = setup({}, { registry })
    delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
    assert.equal(delivery.state(), null)
    const result = delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
    delivery.onClaimed({ id: steers[0].id })
    assert.deepEqual(await result, { outcome: "handed", reason: null })
    // Once the registry no longer returns this agent object, the delivery is stale.
    ctx.agents.get = () => undefined
    assert.equal(delivery.state(), "stale_binding")
    const after = await delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)
    assert.deepEqual(after, { outcome: "deferred", reason: "stale_binding" })
    assert.equal(steers.length, 1)
  })
}

// `peek` is the receipts' read: `state`'s classification with no side effect (#130).

test("peek classifies exactly as state does, in every state the delivery has", () => {
  const prompt = { source: { kind: "user", rpcId: "rpc-1" } }
  const cases = [
    ["stopped", {}, {}, delivery => delivery, "stopped"],
    ["idle", {}, {}, delivery => delivery.onInserted(prompt), null],
    ["running", { status: "running" }, {}, delivery => delivery.onInserted(prompt), "busy"],
    ["a parked inbox item", {}, {}, (delivery, fake) => { delivery.onInserted(prompt); fake.agent.inbox.nextStep.push({}) }, "busy"],
    ["Plan Mode", {}, { plan: { active: true, pending: false } }, delivery => delivery.onInserted(prompt), "plan"],
    ["a pending Plan Mode selection", {}, { plan: { active: false, pending: true } }, delivery => delivery.onInserted(prompt), "plan"],
    ["an unreadable plan projection", {}, { planUnreadable: true }, delivery => delivery.onInserted(prompt), "unknown"],
    ["a status that is not a state", { status: "paused" }, {}, delivery => delivery.onInserted(prompt), "unknown"],
    ["offline", {}, {}, delivery => { delivery.onInserted(prompt); delivery.disable() }, "offline"],
    ["a delivery that was disposed", {}, {}, delivery => { delivery.onInserted(prompt); delivery.dispose() }, "stale_binding"],
  ]
  for (const [name, agentOptions, ctxOptions, prepare, expected] of cases) {
    const fake = setup(agentOptions, ctxOptions)
    prepare(fake.delivery, fake)
    assert.equal(fake.delivery.peek(), expected, `${name}: peek`)
    assert.equal(fake.delivery.state(), expected, `${name}: state`)
  }
})

// The receipts ask `peek({ running: true })`: whether a turn runs now. An idle agent with a parked inbox item or a steer in
// flight is busy for the delivery, which must not start a second turn, and runs no turn.
test("peek with running answers busy only while a turn runs; the delivery's own classification is unchanged", () => {
  const prompt = { source: { kind: "user", rpcId: "rpc-1" } }
  const cases = [
    ["a running turn", { status: "running" }, () => {}, "busy", "busy"],
    ["a running turn with a parked item", { status: "running" }, fake => { fake.agent.inbox.nextTurn.push({}) }, "busy", "busy"],
    ["an idle agent with a parked prompt", {}, fake => { fake.agent.inbox.nextTurn.push({}) }, "busy", null],
    ["an idle agent with a parked step", {}, fake => { fake.agent.inbox.nextStep.push({}) }, "busy", null],
    ["an idle agent", {}, () => {}, null, null],
  ]
  for (const [name, agentOptions, prepare, delivery, receipts] of cases) {
    const fake = setup(agentOptions)
    fake.delivery.onInserted(prompt)
    prepare(fake)
    assert.equal(fake.delivery.peek({ running: true }), receipts, `${name}: peek with running`)
    assert.equal(fake.delivery.peek(), delivery, `${name}: peek`)
    assert.equal(fake.delivery.state(), delivery, `${name}: state`)
  }
  for (const [name, ctxOptions, expected] of [["Plan Mode", { plan: { active: true, pending: false } }, "plan"], ["an unreadable plan projection", { planUnreadable: true }, "unknown"]]) {
    const fake = setup({ status: "running" }, ctxOptions)
    fake.delivery.onInserted(prompt)
    assert.equal(fake.delivery.peek({ running: true }), expected, `${name}: not busy, as before`)
  }
  const stopped = setup({ status: "running" })
  assert.equal(stopped.delivery.peek({ running: true }), "stopped", "a running turn before any Web prompt is still stopped")
})

test("peek never latches, warns or fences: a state it cannot read is unknown and nothing else changes", () => {
  const fake = fakeAgent()
  const warnings = []
  const projection = { readable: false }
  const ctx = fakeCtx(fake.agent)
  const read = ctx.get
  ctx.logger = { warn: message => warnings.push(message) }
  ctx.get = name => (name === "sessionProjections" && !projection.readable ? { snapshot() { throw new Error("plan unit unavailable") } } : read(name))
  const delivery = createDelivery(ctx, fake.agent, options)
  delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  const token = delivery.capture()
  assert.equal(delivery.peek(), "unknown")
  assert.equal(delivery.peek(), "unknown", "and asked again")
  assert.deepEqual(warnings, [], "no warning")
  projection.readable = true
  assert.equal(delivery.state(token), null, "the token from before is still current, and nothing latched")
  // The delivery's own question latches on the same unreadable state, as it always has.
  projection.readable = false
  assert.equal(delivery.state(), "unknown")
  assert.equal(warnings.length, 1)
  projection.readable = true
  assert.equal(delivery.state(), "stopped", "and only a later Web prompt restores it")
  assert.equal(delivery.state(token), "stale_binding", "the latch fenced the old token")
})

// ---- DSH's own Plan Mode notice, parked in the inbox (#208) -----------------------------------------------------------------
// `dshAgent` follows the agent loop of DSH 0.2.2-rc.5 (`ReactLoopAgent` and `ReactLoopInbox` in `@deepseek-ai/dsh-agent-loop`),
// for the tests whose result depends on what a parked item does. The doubles above leave the inbox alone.
//   inject(item)      appends to nextStep and starts no turn.
//   steer(item)       appends to nextStep, then wakes the agent. An idle agent runs: its first step claims all of nextStep in
//                     order, then one item of nextTurn, with one claim event for each, before steer returns. A maintenance task
//                     parks the item instead: the status stays idle, and the task keeps the wake request.
//   runMaintenance(t) throws while a turn or another task owns the agent. Else it calls `t` at once, and the task ends when its
//                     promise settles, which a synchronous throw of `t` does inside the call.
//   cancel(cause, o)  clears the inbox and the wake request unless `keepInbox`, and aborts the running activity. A task that
//                     ends with the cause `disposed` does not wake the agent.
//   inbox.remove(id)  removes that one item from either list and fires its discard event.
//   endMaintenance()  the task ends: with a wake requested and anything parked, the agent runs.
// `turns` lists the ids that the first step of each turn claimed, in claim order. `maintenance` starts the double inside a task
// of another plugin, `lateRelease` ends a task one turn of the event loop late, `lateWake` does so only for a task that a wake
// was asked of, and `lateFrom` is the number of the first task that is called late: none is what the source does.
function dshAgent({ maintenance = false, throwsAfterInsert = false, lateRelease = false, lateWake = false, lateFrom = Infinity } = {}) {
  let tasks = 0
  const events = { inserted() {}, claimed() {}, discarded() {} } // what the extension routes to the delivery
  const steers = []
  const discards = []
  const turns = []
  let phase = maintenance ? "maintenance" : "idle"
  let wakeRequested = false
  let aborted = null // the cause of the first cancel of the activity
  let activity = null // the abort controller of the maintenance task
  const park = message => { agent.inbox.nextStep.push(message); events.inserted(message) }
  const wake = () => {
    if (phase === "maintenance" && aborted !== "disposed") wakeRequested = true
    if (phase !== "idle") return
    phase = "running"
    const claimed = [...agent.inbox.nextStep.splice(0), ...agent.inbox.nextTurn.splice(0, 1)]
    turns.push(claimed.map(message => message.id))
    for (const message of claimed) events.claimed(message)
  }
  const endMaintenance = () => {
    phase = "idle"
    const asked = wakeRequested && aborted !== "disposed"
    wakeRequested = false
    aborted = null
    if (asked && agent.inbox.nextStep.length + agent.inbox.nextTurn.length > 0) wake()
  }
  const agent = {
    id: "native-1",
    get status() { return phase === "running" ? "running" : "idle" },
    session: { id: "native-1", header: {} },
    runMaintenance(task) {
      if (phase !== "idle") throw new Error('agent "native-1" already has active work')
      phase = "maintenance"
      activity = new AbortController()
      const { signal } = activity
      return (async () => {
        try {
          tasks += 1
          if (tasks >= lateFrom) await later()
          return await task(signal)
        } finally {
          if (lateRelease || (lateWake && wakeRequested)) await later()
          endMaintenance()
        }
      })()
    },
    inbox: {
      nextStep: [],
      nextTurn: [],
      remove(id) {
        for (const list of [agent.inbox.nextTurn, agent.inbox.nextStep]) {
          const at = list.findIndex(message => message.id === id)
          if (at < 0) continue
          const [message] = list.splice(at, 1)
          discards.push(message.id)
          events.discarded(message)
          return true
        }
        return false
      },
    },
    inject: park,
    cancel(cause, { keepInbox = false } = {}) {
      if (!keepInbox) { agent.inbox.nextStep.length = 0; agent.inbox.nextTurn.length = 0; wakeRequested = false }
      if (phase === "idle") return
      aborted ??= cause.kind
      activity?.abort()
    },
    steer(message) {
      steers.push(message)
      park(message)
      if (throwsAfterInsert) throw new Error("native steer refused")
      wake()
    },
  }
  return { agent, events, steers, discards, turns, endMaintenance, endTurn() { phase = "idle" } }
}
const later = () => new Promise(resolve => setImmediate(resolve))

// The delivery under test, with the inbox events routed to it as the extension routes them, after a Web prompt.
function dshSetup(agentOptions, ctxOptions, { prompted = true } = {}) {
  const dsh = dshAgent(agentOptions)
  const ctx = fakeCtx(dsh.agent, ctxOptions)
  const warnings = []
  ctx.logger = { warn: message => warnings.push(message) }
  const delivery = createDelivery(ctx, dsh.agent, options)
  dsh.events.inserted = message => delivery.onInserted(message)
  dsh.events.claimed = message => delivery.onClaimed(message)
  dsh.events.discarded = message => delivery.onDiscarded(message)
  if (prompted) delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } })
  return { ...dsh, ctx, delivery, warnings }
}

// What DSH's plan-mode service builds when Plan Mode is switched while the agent is idle. In the 0.2.2-rc.5 source it parks one
// only when the last request described the other mode. So `/plan`, `/plan off` and `/plan` again between two requests park the
// same text twice, and a notice for each direction cannot wait together.
const ENTERED = "The user switched this session to plan mode."
const LEFT = "The user switched this session back to the default mode."
const planNotice = (id, text = LEFT) => ({
  id, role: "user", content: [{ type: "text", text }], source: { kind: "plan-mode", form: "notice", summary: text },
})
const operatorPrompt = id => ({
  id, role: "user", content: [{ type: "text", text: "a question" }], source: { kind: "user", rpcId: "rpc-9" },
})
const ids = list => list.map(item => item.id)
const deliverNow = delivery => delivery.deliver({ content: "notice", attemptId: ATTEMPT }, DEADLINE)

test("a Plan Mode notice that DSH parked is not work: an idle agent is eligible and peers are shown it idle", () => {
  const { delivery, agent, turns } = dshSetup()
  assert.equal(delivery.state(), null)
  agent.inject(planNotice("notice-1"))
  assert.deepEqual(turns, [], "parking starts no turn")
  assert.equal(agent.status, "idle")
  assert.equal(delivery.state(), null)
  assert.deepEqual(delivery.heartbeatState(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: true })
  agent.inject(operatorPrompt("prompt-1"))
  assert.equal(delivery.state(), "busy", "an operator item beside it is work")
  assert.deepEqual(delivery.heartbeatState(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: true })
})

test("two notices are not work either: the rule counts any number of them", () => {
  const { delivery, agent } = dshSetup()
  agent.inject(planNotice("notice-1", ENTERED))
  agent.inject(planNotice("notice-2", ENTERED))
  assert.equal(delivery.state(), null)
})

for (const [name, notices] of [
  ["one notice", [planNotice("notice-1")]],
  ["two notices", [planNotice("notice-1", ENTERED), planNotice("notice-2", ENTERED)]],
]) {
  test(`a delivery beside ${name}: one step claims them in order before the message, and the message is handed`, async () => {
    const { delivery, agent, steers, turns, events } = dshSetup()
    for (const notice of notices) agent.inject(notice)
    const fired = []
    const claimed = events.claimed
    events.claimed = message => { fired.push(message.id); claimed(message) }
    const result = await deliverNow(delivery)
    assert.deepEqual(result, { outcome: "handed", reason: null })
    assert.equal(steers.length, 1)
    assert.deepEqual(turns, [[...ids(notices), steers[0].id]], "one turn, the notices first and the message last")
    assert.deepEqual(fired, turns[0], "a claim event for each, and the notices' events settle nothing")
    assert.deepEqual(agent.inbox.nextStep, [])
    assert.equal(agent.status, "running")
  })
}

test("the check runs again right before the steer: an operator prompt that arrived after the poll's check blocks it", async () => {
  const { delivery, agent, steers } = dshSetup()
  agent.inject(planNotice("notice-1"))
  assert.equal(delivery.state(), null, "the poll's check")
  agent.inject(operatorPrompt("prompt-1"))
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "busy" })
  assert.equal(steers.length, 0)
  assert.deepEqual(ids(agent.inbox.nextStep), ["notice-1", "prompt-1"])
})

test("an item in nextTurn keeps the agent busy, also beside a notice, and nothing is steered", async () => {
  const { delivery, agent, steers } = dshSetup()
  agent.inject(planNotice("notice-1"))
  agent.inbox.nextTurn.push(operatorPrompt("prompt-1"))
  assert.equal(delivery.state(), "busy")
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "busy" })
  assert.equal(steers.length, 0)
})

// Everything that is not certain to be DSH's own Plan Mode notice is work, or cannot be read, and keeps the agent busy.
const NOT_A_NOTICE = [
  ["an operator prompt", operatorPrompt("item")],
  ["a notice of a background job", { id: "item", source: { kind: "tool-jobs", form: "notice", summary: "a job ended" } }],
  ["a notice that a subagent settled", { id: "item", source: { kind: "subagent-settled", form: "notice", summary: "a child ended", stopReason: "end", senderSessionId: "child-1" } }],
  ["a notice of a model change", { id: "item", source: { kind: "model-selection", form: "notice", summary: "model changed" } }],
  ["a Plan Mode item without the form", { id: "item", source: { kind: "plan-mode" } }],
  ["a Plan Mode item of another form", { id: "item", source: { kind: "plan-mode", form: "reminder" } }],
  ["a Plan Mode item whose form has another case", { id: "item", source: { kind: "plan-mode", form: "Notice" } }],
  ["a notice form without the kind", { id: "item", source: { form: "notice" } }],
  ["a notice of a kind that only starts like it", { id: "item", source: { kind: "plan-mode-2", form: "notice" } }],
  ["a notice of a kind with another case", { id: "item", source: { kind: "Plan-Mode", form: "notice" } }],
  ["a user item that names the form", { id: "item", source: { kind: "user", form: "notice", rpcId: "rpc-9" } }],
  ["an item with no source", { id: "item", role: "user" }],
  ["an item with a null source", { id: "item", source: null }],
  ["an item with a text source", { id: "item", source: "plan-mode" }],
  ["an empty object", {}],
  ["null", null],
  ["undefined", undefined],
  ["a number", 42],
  ["a text", "plan-mode"],
]
for (const [name, item] of NOT_A_NOTICE) {
  test(`${name} in nextStep keeps the agent busy, alone or beside a notice, and nothing is steered`, async () => {
    for (const parked of [[item], [planNotice("notice-1"), item], [item, planNotice("notice-1")]]) {
      const { delivery, agent, steers, warnings } = dshSetup()
      agent.inbox.nextStep.push(...parked)
      assert.equal(delivery.state(), "busy")
      assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "busy" })
      assert.equal(steers.length, 0)
      assert.deepEqual(warnings, [], "busy is not an unclassifiable state: no warning")
    }
  })
}

test("a hole in nextStep is an item that cannot be read: busy, alone or beside a notice", () => {
  const { delivery, agent } = dshSetup()
  agent.inbox.nextStep.length = 1
  assert.equal(delivery.state(), "busy")
  agent.inbox.nextStep.push(planNotice("notice-1"))
  assert.equal(0 in agent.inbox.nextStep, false)
  assert.equal(delivery.state(), "busy")
})

// The slots are read by index, each in its own guard. A slot that throws is one more item that cannot be read, and what the
// list's iterator or its prototype says about the parked items does not count.
test("a slot of nextStep that cannot be read keeps the agent busy, with no warning and no latch", () => {
  const { delivery, agent, warnings } = dshSetup()
  agent.inbox.nextStep.push(planNotice("notice-1"))
  Object.defineProperty(agent.inbox.nextStep, 1, { configurable: true, get() { throw new Error("slot unreadable") } })
  assert.equal(delivery.state(), "busy")
  assert.deepEqual(warnings, [])
  agent.inbox.nextStep.length = 1
  assert.equal(delivery.state(), null, "nothing latched: no Web prompt is needed once the slot is gone")
})

test("an iterator that leaves out a parked prompt does not make the agent ready", async () => {
  const { delivery, agent, steers } = dshSetup()
  agent.inbox.nextStep.push(planNotice("notice-1"), operatorPrompt("prompt-1"))
  agent.inbox.nextStep[Symbol.iterator] = function* () { yield agent.inbox.nextStep[0] }
  assert.equal(delivery.state(), "busy")
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "busy" })
  assert.equal(steers.length, 0)
})

test("an accessor in a slot is not called: it cannot put a prompt into a slot that was checked before it", async () => {
  const { delivery, agent, steers, warnings } = dshSetup()
  const list = agent.inbox.nextStep
  list.push(planNotice("notice-1"))
  let called = 0
  Object.defineProperty(list, 1, { configurable: true, get() { called += 1; list[0] = operatorPrompt("prompt-1"); return planNotice("notice-2") } })
  assert.equal(delivery.state(), "busy")
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "busy" })
  assert.equal(steers.length, 0)
  assert.equal(called, 0)
  assert.deepEqual(warnings, [])
  list.length = 1
  assert.equal(delivery.state(), null, "nothing latched")
})

test("a notice that a hole inherits is not a parked notice: the agent is busy", () => {
  const { delivery, agent } = dshSetup()
  agent.inbox.nextStep.length = 1
  Object.setPrototypeOf(agent.inbox.nextStep, Object.assign(Object.create(Array.prototype), { 0: planNotice("notice-1") }))
  assert.equal(agent.inbox.nextStep[0].id, "notice-1", "reading the hole gives the inherited notice")
  assert.equal(delivery.state(), "busy")
})

for (const [name, item] of [
  ["an item whose source cannot be read", { id: "item", get source() { throw new Error("source unreadable") } }],
  ["an item whose kind cannot be read", { id: "item", source: { get kind() { throw new Error("kind unreadable") } } }],
  ["an item whose form cannot be read", { id: "item", source: { kind: "plan-mode", get form() { throw new Error("form unreadable") } } }],
  ["an item whose source is an accessor", { id: "item", get source() { return { kind: "plan-mode", form: "notice" } } }],
  ["an item whose kind is an accessor", { id: "item", source: { get kind() { return "plan-mode" }, form: "notice" } }],
  ["an item whose form is an accessor", { id: "item", source: { kind: "plan-mode", get form() { return "notice" } } }],
  ["an item that inherits its source", Object.create({ source: { kind: "plan-mode", form: "notice" } })],
]) {
  test(`${name} is not a notice: the agent is busy, with no warning and no latch`, () => {
    const { delivery, agent, warnings } = dshSetup()
    agent.inbox.nextStep.push(planNotice("notice-1"), item)
    assert.equal(delivery.state(), "busy")
    assert.deepEqual(delivery.heartbeatState(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: true })
    assert.deepEqual(warnings, [])
    agent.inbox.nextStep.length = 0
    assert.equal(delivery.state(), null, "nothing latched: no Web prompt is needed once the inbox is empty")
  })
}

test("an inbox that cannot be read is still unknown: it latches the stop and logs one warning", () => {
  const { delivery, agent, warnings } = dshSetup()
  Object.defineProperty(agent.inbox, "nextStep", { get() { throw new Error("inbox unreadable") } })
  assert.equal(delivery.state(), "unknown")
  assert.equal(warnings.length, 1)
  assert.equal(delivery.state(), "stopped")
})

for (const [name, plan] of [
  ["Plan Mode on", { active: true, pending: false }],
  ["a Plan Mode selection that waits", { active: false, pending: true }],
]) {
  test(`${name} with a notice parked is still plan: nothing is steered`, async () => {
    const { delivery, agent, steers } = dshSetup({}, { plan })
    agent.inject(planNotice("notice-on", ENTERED))
    assert.equal(delivery.state(), "plan")
    assert.deepEqual(delivery.heartbeatState(), { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
    assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "plan" })
    assert.equal(steers.length, 0)
  })
}

test("a parked notice is no Web prompt: it clears no stop latch, and the stop is answered first", () => {
  const { delivery, agent } = dshSetup({}, {}, { prompted: false })
  assert.equal(delivery.onInserted(planNotice("notice-1")), false)
  agent.inject(planNotice("notice-2"))
  assert.equal(delivery.state(), "stopped")
  assert.equal(delivery.onInserted({ source: { kind: "user", rpcId: "rpc-1" } }), true)
  assert.equal(delivery.state(), null)
})

test("peek and state agree with a parked notice, and peek with running keeps its meaning", () => {
  const cases = [
    ["a parked notice", fake => fake.agent.inject(planNotice("notice-1")), null, null],
    ["a notice and an operator prompt", fake => { fake.agent.inject(planNotice("notice-1")); fake.agent.inject(operatorPrompt("prompt-1")) }, "busy", null],
    ["a running turn and a notice", fake => { fake.agent.steer(operatorPrompt("prompt-1")); fake.agent.inject(planNotice("notice-1")) }, "busy", "busy"],
  ]
  for (const [name, prepare, expected, whileRunning] of cases) {
    const fake = dshSetup()
    prepare(fake)
    assert.equal(fake.delivery.peek(), expected, `${name}: peek`)
    assert.equal(fake.delivery.state(), expected, `${name}: state`)
    assert.equal(fake.delivery.peek({ running: true }), whileRunning, `${name}: peek with running`)
  }
})

// DSH keeps a wake that a steer asked of a maintenance task, and no removal withdraws it. So a steer that lands in the task of
// another plugin would make DSH run a turn for a parked notice alone, whether the notice came before the steer or after it.
for (const [name, before, after] of [
  ["a notice parked before the attempt", [planNotice("notice-off")], []],
  ["a notice parked after the attempt", [], [planNotice("notice-off")]],
  ["two notices around the attempt", [planNotice("notice-on", ENTERED)], [planNotice("notice-off")]],
]) {
  test(`a maintenance task of another plugin refuses the steer, with ${name}: nothing is parked, no turn follows the task, and a later attempt is handed`, async () => {
    const { delivery, agent, steers, discards, turns, endMaintenance, events } = dshSetup({ maintenance: true })
    const inserted = []
    const route = events.inserted
    for (const notice of before) agent.inject(notice)
    events.inserted = message => { inserted.push(message.id); return route(message) }
    assert.equal(delivery.state(), null, "the task reads idle")
    assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "busy" })
    assert.deepEqual([steers, inserted, discards, turns], [[], [], [], []], "nothing was steered, inserted or removed")
    for (const notice of after) agent.inject(notice)
    endMaintenance()
    await later()
    assert.deepEqual(turns, [], "no turn runs for the notice alone")
    assert.deepEqual(ids(agent.inbox.nextStep), ids([...before, ...after]))
    const next = await delivery.deliver({ content: "notice", attemptId: ATTEMPT.replace("4", "5") }, DEADLINE)
    assert.deepEqual(next, { outcome: "handed", reason: null })
    assert.deepEqual(turns, [[...ids([...before, ...after]), steers[0].id]])
  })
}

test("the steer, its turn and its claim are one synchronous block: no stop or disposal can come between them", async () => {
  for (const interrupt of [delivery => delivery.disable(), delivery => delivery.dispose(), delivery => delivery.onTurnEnd({ kind: "aborted", reason: { kind: "user" } })]) {
    const { delivery, agent, steers, turns } = dshSetup()
    agent.inject(planNotice("notice-off"))
    const result = deliverNow(delivery)
    assert.deepEqual(turns, [["notice-off", steers[0].id]], "the turn runs before the call returns")
    interrupt(delivery)
    assert.deepEqual(await result, { outcome: "handed", reason: null })
  }
})

test("another plugin can run its own maintenance as soon as the turn of the steer ends", async () => {
  const { delivery, agent, endTurn } = dshSetup()
  assert.deepEqual(await deliverNow(delivery), { outcome: "handed", reason: null })
  endTurn()
  assert.equal(await agent.runMaintenance(() => Promise.resolve("done")), "done")
})

for (const [name, timing] of [
  ["holds the phase after the call", { lateRelease: true }],
  ["calls a task late", { lateFrom: 1 }],
  ["calls the task of the steer late", { lateFrom: 2 }],
]) {
  test(`a harness that ${name} is refused before anything is parked, which counts, and no turn follows`, async () => {
    const { delivery, agent, steers, discards, turns } = dshSetup(timing)
    agent.inject(planNotice("notice-off"))
    const result = deliverNow(delivery)
    delivery.disable() // would remove the message and leave its wake, if one had been parked
    assert.deepEqual(await result, { outcome: "failed", reason: "native_unavailable" })
    for (let count = 0; count < 4; count += 1) await later()
    assert.deepEqual([steers, discards, turns], [[], [], []])
    assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
  })
}

// Only the steer shows this timing: the empty task asks for no wake.
test("a harness that still holds the phase of the steer's task after the call: the message is taken back, which counts, and no turn follows", async () => {
  const { delivery, agent, steers, discards, turns } = dshSetup({ lateWake: true })
  agent.inject(planNotice("notice-off"))
  assert.deepEqual(await deliverNow(delivery), { outcome: "failed", reason: "native_unavailable" })
  for (let count = 0; count < 4; count += 1) await later()
  assert.deepEqual(discards, [steers[0].id])
  assert.deepEqual(turns, [], "no turn runs for the notice alone")
  assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
})

test("such a harness keeps the turn for an item that another plugin parked inside the steer", async () => {
  const { delivery, agent, turns, events } = dshSetup({ lateWake: true })
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => {
    route(message)
    if (message.source.kind === CHAT_SOURCE_KIND) agent.inject({ id: "foreign-1", source: { kind: "plugin:foreign" } })
  }
  assert.deepEqual(await deliverNow(delivery), { outcome: "failed", reason: "native_unavailable" })
  await later()
  assert.deepEqual(turns, [["notice-off", "foreign-1"]])
})

test("a maintenance task that another plugin starts in the discard event of the message is not cancelled", async () => {
  const { delivery, agent, steers, discards, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => {
    route(message)
    if (message.source.kind === CHAT_SOURCE_KIND) agent.cancel({ kind: "disposed" }, { keepInbox: true }) // drops the wake
  }
  let foreign = null
  const removed = events.discarded
  events.discarded = message => { removed(message); foreign ??= agent.runMaintenance(async signal => { await later(); return signal.aborted }) }
  assert.deepEqual(await deliverNow(delivery), { outcome: "failed", reason: "native_unavailable" })
  assert.deepEqual(discards, [steers[0].id])
  assert.equal(await foreign, false, "the task of the other plugin runs to its end")
  assert.deepEqual(turns, [])
  assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
})

test("another plugin that takes the message out in its inserted listener leaves no turn for a parked notice", async () => {
  const { delivery, agent, steers, discards, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => { route(message); if (message.source.kind === CHAT_SOURCE_KIND) agent.inbox.remove(message.id) }
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "stopped" })
  await later()
  assert.deepEqual(discards, [steers[0].id])
  assert.deepEqual(turns, [], "no turn runs for the notice alone")
  assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
  events.inserted = route
  assert.deepEqual(await delivery.deliver({ content: "notice", attemptId: ATTEMPT.replace("4", "5") }, DEADLINE), { outcome: "handed", reason: null })
  assert.deepEqual(turns, [["notice-off", steers[1].id]])
})

test("another plugin that takes the message out with no discard event leaves no turn for a parked notice, and the outcome is uncertain", async () => {
  const { delivery, agent, steers, discards, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => {
    route(message)
    if (message.source.kind !== CHAT_SOURCE_KIND) return
    const at = agent.inbox.nextStep.findIndex(item => item.id === message.id)
    agent.inbox.nextStep.splice(at, 1) // no discard event
  }
  assert.deepEqual(await deliverNow(delivery), { outcome: "uncertain", reason: "transport_ambiguous" })
  await later()
  assert.equal(steers.length, 1)
  assert.deepEqual([discards, turns], [[], []], "nothing was discarded and no turn runs for the notice alone")
  assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
})

test("an item whose id is an accessor is never read after the steer: a task that its getter would start is never started or cancelled", async () => {
  const { delivery, agent, steers, discards, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  let calls = 0
  let foreign = null
  const trap = {}
  Object.defineProperty(trap, "id", {
    enumerable: true,
    get() {
      calls += 1
      foreign ??= agent.runMaintenance(async signal => { await later(); return signal.aborted })
      return steers[0]?.id
    },
  })
  const route = events.inserted
  events.inserted = message => {
    route(message)
    if (message.source?.kind !== CHAT_SOURCE_KIND) return
    agent.cancel({ kind: "disposed" }, { keepInbox: true }) // drops the wake, so the agent stays idle after the steer
    agent.inbox.nextStep.push(trap) // parked with no event
  }
  assert.deepEqual(await deliverNow(delivery), { outcome: "failed", reason: "native_unavailable" })
  await later()
  assert.equal(calls, 0, "the getter never ran")
  assert.equal(foreign, null)
  assert.deepEqual(discards, [steers[0].id])
  assert.deepEqual(turns, [])
  assert.equal(agent.inbox.nextStep.length, 2, "the notice and the foreign item stay parked")
})

// A limit: DSH keeps the cause of the first cancel of an activity, and only `disposed` drops the wake.
test("another plugin that first cancels the task as the user and then takes the message out: one outcome, and DSH runs the turn", async () => {
  const { delivery, agent, steers, discards, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => {
    route(message)
    if (message.source.kind !== CHAT_SOURCE_KIND) return
    agent.cancel({ kind: "user" }, { keepInbox: true })
    agent.inbox.remove(message.id)
  }
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "stopped" })
  await later()
  assert.deepEqual(discards, [steers[0].id])
  assert.deepEqual(turns, [["notice-off"]])
})

test("another plugin that cancels the task as the user and leaves the message: its turn claims it", async () => {
  const { delivery, agent, steers, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => { route(message); if (message.source.kind === CHAT_SOURCE_KIND) agent.cancel({ kind: "user" }, { keepInbox: true }) }
  assert.deepEqual(await deliverNow(delivery), { outcome: "handed", reason: null })
  assert.deepEqual(turns, [["notice-off", steers[0].id]])
})

for (const [name, act] of [
  ["parks an item for the next step", agent => agent.inject({ id: "foreign-1", source: { kind: "plugin:foreign" } })],
  ["queues an item for the next turn", agent => agent.inbox.nextTurn.push({ id: "foreign-1", source: { kind: "plugin:foreign" } })],
]) {
  test(`another plugin that takes the message out and ${name} keeps the turn for its own item`, async () => {
    const { delivery, agent, turns, events } = dshSetup()
    agent.inject(planNotice("notice-off"))
    const route = events.inserted
    events.inserted = message => {
      route(message)
      if (message.source.kind !== CHAT_SOURCE_KIND) return
      agent.inbox.remove(message.id)
      act(agent)
    }
    assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "stopped" })
    assert.deepEqual(turns, [["notice-off", "foreign-1"]])
  })
}

for (const [name, interrupt] of [
  ["chat is disabled", (delivery) => delivery.disable()],
  ["the delivery is disposed", (delivery) => delivery.dispose()],
  ["the operator's stop is reported", (delivery) => delivery.onTurnEnd({ kind: "aborted", reason: { kind: "user" } })],
]) {
  test(`${name} inside the inserted event of the steer: the message is taken back and no turn runs for a parked notice`, async () => {
    const { delivery, agent, steers, discards, turns, events } = dshSetup()
    agent.inject(planNotice("notice-off"))
    const route = events.inserted
    events.inserted = message => { route(message); if (message.source.kind === CHAT_SOURCE_KIND) interrupt(delivery) }
    const { outcome } = await deliverNow(delivery)
    assert.equal(outcome, "deferred")
    await later()
    assert.deepEqual(discards, [steers[0].id])
    assert.deepEqual(turns, [])
    assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
  })
}

test("a Web prompt inside the inserted event of the steer takes the message back, and its own turn runs", async () => {
  const { delivery, agent, steers, discards, turns, events } = dshSetup()
  agent.inject(planNotice("notice-off"))
  const route = events.inserted
  events.inserted = message => {
    route(message)
    if (message.source.kind === CHAT_SOURCE_KIND) agent.steer(operatorPrompt("prompt-1"))
  }
  assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "stale_binding" })
  assert.deepEqual(discards, [steers[0].id])
  assert.deepEqual(turns, [["notice-off", "prompt-1"]])
})

test("an agent without runMaintenance cannot be classified: chat stops for it with one warning, and nothing is steered", async () => {
  for (const change of [agent => { delete agent.runMaintenance }, agent => Object.defineProperty(agent, "runMaintenance", { get() { throw new Error("unreadable") } })]) {
    const { delivery, agent, steers, warnings } = dshSetup()
    change(agent)
    assert.deepEqual(await deliverNow(delivery), { outcome: "deferred", reason: "unknown" })
    assert.equal(steers.length, 0)
    assert.equal(warnings.length, 1)
    assert.equal(delivery.state(), "stopped")
  }
})

test("a steer that throws after it was parked is removed by its own id: the notice stays, and the attempt fails", async () => {
  const { delivery, agent, steers, discards } = dshSetup({ throwsAfterInsert: true })
  agent.inject(planNotice("notice-off"))
  assert.deepEqual(await deliverNow(delivery), { outcome: "failed", reason: "native_unavailable" })
  assert.equal(steers.length, 1)
  assert.deepEqual(discards, [steers[0].id])
  assert.deepEqual(ids(agent.inbox.nextStep), ["notice-off"])
})
