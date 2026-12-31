import test from "node:test"
import assert from "node:assert/strict"
import { mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { createAgentChat } from "../extensions/sessionyard.js"
import { createDelivery } from "../lib/delivery.js"
import { createLifecycle } from "../lib/lifecycle.js"

// Issue #371: a session with no native activity for `idleReleaseSeconds` gives its live place back. The plugin, its lifecycle and
// its delivery are the real ones; DSH, the worker and the clocks are doubles.
const flush = async () => { for (let index = 0; index < 5; index += 1) await new Promise(resolve => setImmediate(resolve)) }
const attempt = "44444444-4444-4444-8444-444444444444"
const message = {
  id: "55555555-5555-4555-8555-555555555555", kind: "question", room_id: "33333333-3333-4333-8333-333333333333",
  history_after: "history-cursor-1", sender_session_id: "peer-1", created_at: "2026-01-01T00:00:00Z",
}

// `tick(ms)` moves the clocks and runs the 30 s heartbeat tick once, then one poll tick. Worker n joins as boot n. `worker(n)` may
// replace its `ready`, or hold its close back with `holdClose` until `workers[n - 1].release()`.
async function session(t, { config = { idleReleaseSeconds: 600 }, answer = () => ({}), worker = () => ({}) } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "sessionyard-idle-"))
  const file = join(dir, "chat.json")
  writeFileSync(file, JSON.stringify({
    chatEnabled: true, directory: dir, serverOrigin: "https://chat.example", hostToken: "synthetic-host-token", python: "/usr/bin/python3", ...config,
  }), { mode: 0o600 })
  const handlers = new Map()
  const fire = (name, ...args) => handlers.get(name)(...args)
  const [workers, starts, notices] = [[], [], []]
  const [timeouts, intervals] = [new Map(), new Map()] // delay -> function
  let time = 0
  let lifecycle
  const startProcess = (_config, identity) => {
    const number = starts.push(identity)
    const { ready, holdClose = false } = worker(number)
    let release
    const closed = new Promise(resolve => { release = (exit = { code: 0, signal: null }) => resolve(exit) })
    const record = {
      stops: 0, requests: [], closed, release,
      ready: ready ?? Promise.resolve({
        session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
        room_id: message.room_id, host: "synthetic-host", harness: "deepseek", instance_file: `/tmp/agent-chat-state/boot-${number}.json`,
      }),
      request(op) { record.requests.push(op); return Promise.resolve(answer(op)) },
      stop() { record.stops += 1; if (!holdClose) release(); return closed },
    }
    workers.push(record)
    return record
  }
  const agent = {
    id: "native-1", status: "idle", session: { id: "native-1", header: {} },
    inbox: { nextStep: [], nextTurn: [], remove: () => true },
    steer(steered) { status("running"); fire("agent/inbox/claimed", { agent, message: steered }) },
    runMaintenance: async task => await task(),
  }
  const status = value => { agent.status = value; fire("agent/status", { agent, status: value }) }
  const ctx = { logger: { info: text => notices.push(text), warn: text => notices.push(text) }, inject: (_deps, callback) => { ctx.callback = callback } }
  createAgentChat({
    env: { AGENT_CHAT_DEEPSEEK_CONFIG: file },
    loadParts: async () => ({
      createDelivery,
      startProcess,
      createLifecycle: (bus, delivery, received, options) => (lifecycle = createLifecycle(bus, delivery, received, {
        ...options, now: () => 1000, since: () => time, mono: () => time, random: () => 0,
        setTimeoutImpl: (fn, ms) => { timeouts.set(ms, fn); return ms }, clearTimeoutImpl: ms => { timeouts.delete(ms) },
        setIntervalImpl: (fn, ms) => { intervals.set(ms, fn); return ms }, clearIntervalImpl: ms => { intervals.delete(ms) },
      })),
    }),
  })(ctx)
  const dispose = ctx.callback({
    agents: { get: id => (id === agent.id ? agent : undefined), list: () => [agent] },
    get: name => (name === "sessionProjections" ? { snapshot: () => ({ values: { plan: { active: false, pending: false } } }) } : undefined),
    on(name, fn) { handlers.set(name, fn); return () => {} },
  })
  t.after(() => { dispose(); rmSync(dir, { recursive: true, force: true }) })
  fire("agent/created", { agent })
  await flush()
  return {
    agent, status, workers, starts, notices, timeouts, intervals,
    lifecycle: () => lifecycle,
    prompt: () => fire("agent/inbox/inserted", { agent, message: { source: { kind: "user", rpcId: "rpc-1" } } }),
    turnEnd: (reason = { kind: "completed" }) => fire("session/event", agent.session, { type: "turn/end", data: { reason } }),
    async tick(ms = 30_000) {
      await flush() // a request that an event sent has its answer, so that it does not block the release
      time += ms
      intervals.get(30_000)?.()
      await flush()
      intervals.get(2_000)?.()
      await flush()
    },
    // One model step. `texts` holds what the plugin added to it, or null while the step still waits.
    async step(number = 1, messages = [{ id: "prompt-1", role: "user" }]) {
      const result = { texts: null }
      void fire("agent/pre-step", { agent, turn: 1, step: number }, async () => ({ kind: "enter", messages }))
        .then(decision => { result.texts = decision.messages.slice(messages.length).map(added => added.content[0].text) })
      await flush()
      return result
    },
  }
}

test("idle release: the instance ends at the limit, heartbeats and polls do not extend the time, and nothing is latched or announced", async t => {
  const s = await session(t)
  s.prompt()
  const told = s.notices.length
  for (let passed = 0; passed < 570_000; passed += 30_000) await s.tick()
  assert.ok(["heartbeat", "pending"].every(op => s.workers[0].requests.filter(sent => sent === op).length > 10))
  assert.equal(s.workers[0].stops, 0)
  await s.tick()
  assert.equal(s.workers[0].stops, 1)
  assert.equal(s.lifecycle().context(), null)
  assert.equal(s.lifecycle().state(), null, "not latched")
  assert.equal(s.notices.length, told, "no failure message")
  assert.deepEqual([s.intervals.size, s.timeouts.size, s.starts.length], [0, 0, 1], "no tick and no rejoin timer")
})

test("idle release: 12 hours by default, and never with 0", async t => {
  for (const [config, stops] of [[{}, 1], [{ idleReleaseSeconds: 0 }, 0]]) {
    const s = await session(t, { config })
    await s.tick(43_199_999)
    assert.equal(s.workers[0].stops, 0)
    await s.tick(1)
    assert.equal(s.workers[0].stops, stops)
  }
})

// A delivery that was handed over needs no case of its own: DSH starts a turn for it.
test("idle release: a Web prompt and the end of a turn each restart the time", async t => {
  for (const name of ["prompt", "turnEnd"]) {
    const s = await session(t)
    await s.tick(570_000)
    s[name]()
    await s.tick(599_999)
    assert.equal(s.workers[0].stops, 0, name)
    await s.tick(1)
    assert.equal(s.workers[0].stops, 1, name)
  }
})

test("idle release: a running turn blocks it, also while chat is stopped for the agent", async t => {
  const s = await session(t)
  s.status("running")
  assert.equal(s.lifecycle().state(), "stopped", "no Web prompt yet")
  await s.tick(1_200_000)
  assert.equal(s.workers[0].stops, 0)
  s.status("idle")
  await s.tick(599_999)
  assert.equal(s.workers[0].stops, 0)
  await s.tick(1)
  assert.equal(s.workers[0].stops, 1)
})

// The server settles a claim of an ended instance as uncertain and never offers that batch again.
test("idle release: an open claim blocks it until it is settled", async t => {
  for (const held of ["claim", "settle"]) {
    let settle
    const answer = op => {
      const reply = op === "claim" ? { dispatch: true, attempt_id: attempt, reservation_ms: 30_000, messages: [message] } : {}
      if (op === held) return new Promise(resolve => { settle = () => resolve(reply) })
      if (op === "pending") return { messages: settle ? [] : [message.id] }
      return op === "status" ? { muted: false } : reply
    }
    const s = await session(t, { answer })
    s.prompt()
    await s.tick()
    assert.equal(s.workers[0].requests.at(-1), held)
    if (held === "settle") s.status("idle") // the turn that the message started has ended
    await s.tick(1_200_000)
    assert.equal(s.workers[0].stops, 0, held)
    settle()
    await flush()
    assert.equal(s.workers[0].requests.filter(op => op === "settle").length, 1, held)
    assert.equal(s.workers[0].stops, 0, held)
    await s.tick()
    assert.equal(s.workers[0].stops, 1, held)
  }
})

test("idle release: the next turn joins again with its binding in the first step, whoever started it, and spends no rejoin budget", async t => {
  let refusal = null
  const s = await session(t, { answer: op => (refusal && op === "heartbeat" ? { refused: refusal } : {}) })
  for (let round = 1; round <= 4; round += 1) { // one more than the three rejoins that an hour allows
    await s.tick(600_000)
    assert.equal(s.workers[round - 1].stops, 1)
    if (round === 1) s.prompt() // the later turns come from another plugin
    s.status("running")
    const { texts } = await s.step()
    assert.equal(texts.length, 1)
    assert.match(texts[0], new RegExp(`boot-${round + 1}\\.json`))
    assert.equal(s.starts.length, round + 1)
    assert.equal(s.timeouts.size, 0, "the bound of the wait is cleared")
    s.status("idle")
  }
  assert.deepEqual([...new Set(s.starts.map(start => start.nativeSessionId))], ["native-1"])
  assert.equal(new Set(s.starts.map(start => start.bootId)).size, 5)
  assert.equal(s.lifecycle().state(), null, "the stop latch stays cleared")
  refusal = "STALE_INSTANCE"
  await s.tick()
  assert.match(s.notices.at(-1), /reconnecting in/, "the budget is whole")
})

test("idle release: the join waits for the old worker's close, a turn waits for it at most 5 s, and a later step has the binding", async t => {
  const s = await session(t, { worker: number => ({ holdClose: number === 1 }) })
  await s.tick(600_000)
  s.status("running")
  const first = await s.step()
  assert.equal(first.texts, null)
  assert.equal(s.starts.length, 1, "no worker starts beside the one that is closing")
  s.timeouts.get(5_000)()
  await flush()
  assert.deepEqual(first.texts, [])
  assert.deepEqual((await s.step(2)).texts, [], "the turn does not wait again")
  s.workers[0].release()
  await flush()
  assert.match((await s.step(3)).texts[0], /boot-2\.json/)
})

test("idle release: a step waits for the join only, not for the first requests, and an empty first step does not wait", async t => {
  let held = false
  const s = await session(t, { answer: op => (held && op === "heartbeat" ? new Promise(() => {}) : {}), worker: number => ({ holdClose: number === 1 }) })
  await s.tick(600_000)
  held = true
  s.status("running")
  assert.deepEqual((await s.step(1, [])).texts, [])
  s.workers[0].release()
  assert.match((await s.step()).texts[0], /boot-2\.json/)
})

test("idle release: a join that the server refuses ends the wait of the turn and takes the usual back-off", async t => {
  const full = Object.assign(new Error("INSTANCE_LIMIT"), { code: "INSTANCE_LIMIT", operation: "join" })
  const s = await session(t, { worker: number => (number === 2 ? { ready: Promise.reject(full) } : {}) })
  await s.tick(600_000)
  s.status("running")
  assert.deepEqual((await s.step()).texts, [])
  s.status("idle")
  s.status("running")
  await flush()
  assert.equal(s.starts.length, 2, "a further turn does not join past the back-off")
  s.timeouts.get(2_500)()
  await flush()
  assert.match(s.lifecycle().context(), /boot-3\.json/)
})

test("idle release: a session whose chat is latched off stays latched, and no turn joins again", async t => {
  const s = await session(t)
  await s.lifecycle().disable()
  await s.tick(1_200_000)
  s.status("running")
  assert.deepEqual((await s.step()).texts, [])
  assert.equal(s.starts.length, 1)
  assert.equal(s.lifecycle().state(), "offline")
})

test("idle release: disposal still reports a worker of an earlier release that was killed", async t => {
  const s = await session(t, { worker: number => ({ holdClose: number === 1 }) })
  await s.tick(600_000)
  s.workers[0].release({ code: null, signal: "SIGKILL" })
  s.prompt()
  await flush()
  assert.equal(s.starts.length, 2)
  assert.deepEqual(await s.lifecycle().stop(), { code: 1, signal: null })
})
