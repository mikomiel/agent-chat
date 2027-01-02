import test from "node:test"
import assert from "node:assert/strict"
import { mkdtempSync, rmSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { createThread } from "../lib/appserver.js"
import { fakeAppServer } from "./fake-app-server.js"
import {
  settle, hookDouble, rig, turn, IDLE, wakeDouble, deliverable, idleSession, settleVocabulary, reading, lastBeat,
  CLEAR_BEAT, WAKE_POLL_MS, eventually, controlSocket,
} from "./receiver-doubles.js"

// ---- the wake acts on the reading it takes right before the add ------------------------------------------------

// The cached state cleared the wake, but the wake's own reading of the thread, taken on its connection a moment before
// the add, is newer. When nothing newer than the clearing read arrived, that reading decides, and the state adopts it.
for (const [label, fresh, reason, state] of [
  ["the thread active", reading("busy", { status: "busy", plan: null }), "busy", "busy"],
  ["the thread in Plan Mode", reading("plan", { plan: true }), "plan", "plan"],
  ["the last turn interrupted", reading("stopped", { stopped: true, plan: null }), "stopped", "stopped"],
  ["the reading incomplete", reading("unknown", { plan: null }), "unknown", "unknown"],
  ["the thread gone from the loaded list", reading("offline", { status: "offline", plan: null }), "offline", null],
  ["the provider changed", reading("stale_binding", {}), "stale_binding", null],
  ["the thread a child", reading("child", { status: "unknown", plan: null }), "offline", null],
]) {
  test(`a wake whose own reading before the add shows ${label} sends no add, settles deferred as ${reason}, and the state adopts it`, async () => {
    const thread = wakeDouble({ fresh })
    const r = await rig({ handlers: deliverable(), thread })
    await idleSession(r)
    await r.clock.advance(2000)
    assert.equal(thread.wakes.length, 1, "the wake went as far as its own reading")
    assert.deepEqual(thread.adds, [], "no add frame was written")
    const [settled] = r.worker.ops("settle")
    assert.deepEqual(settled.result, { outcome: "deferred", reason })
    assert.ok(settleVocabulary(settled.result))
    assert.equal(r.receiver.state(), state)
    assert.notEqual(r.receiver.state(), "offline", "the session is not ended by a reading that only declines a wake")
  })
}

// The reading as lib/appserver.js gives it for another provider: the status is not known. That reading unbinds the thread, so it
// is dropped at once: the state follows the hooks, the heartbeat stays idle, no poll reads or wakes, and the next tick binds.
test("a wake whose own reading shows another provider unbinds the thread: the state follows the hooks, and the next tick binds before any wake", async () => {
  const thread = wakeDouble({ fresh: { reason: "stale_binding", observed: { status: "unknown", stopped: false, plan: null } } })
  const r = await rig({ thread, handlers: deliverable() })
  await idleSession(r)
  await r.clock.advance(2000)
  assert.equal(thread.wakes.length, 1, "the wake went as far as its own reading")
  assert.deepEqual(thread.adds, [])
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "stale_binding" })
  assert.equal(r.receiver.state(), null, "the hooks said idle")
  assert.deepEqual(r.worker.ops("heartbeat").filter(entry => entry.state.native_state !== "idle"), [], "nothing but idle was reported")
  thread.calls.length = 0
  await r.clock.advance(10_000) // past the cool-down
  assert.deepEqual(thread.calls, [], "unbound: no poll reads or wakes")
  assert.equal(thread.wakes.length, 1)
  await r.clock.advance(18_000) // the heartbeat tick
  assert.equal(thread.calls[0], "bind")
})

// A bind that leaves the route undecided drops the answer held in `observed` (which carries a mode of its own): no read comes
// while the route is undecided, so the state and the heartbeat follow the hooks with no hook event in between to discard it.
test("a bind that leaves the route undecided drops the read's answer: state and heartbeat follow the hooks at once, with no hook event", async () => {
  let binds = 0
  const thread = Object.assign(wakeDouble({ route: false, bind: () => ({ status: ++binds < 3 ? "bound" : "unprobed" }), observation: reading("plan", { plan: true }) }), { replaced: () => true })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000) // the tick binds again (still decided) and reads: Plan Mode
  assert.equal(r.receiver.state(), "plan")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
  await r.clock.advance(30_000) // the tick binds again: the probe is silent, so the route is undecided. No hook event arrives.
  assert.equal(binds, 3)
  assert.equal(r.receiver.state(), null, "the hooks said idle, in default mode")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

// A read that was out across a bind that left the route undecided comes back after it, with no hook event in between, and
// changes nothing: no read is adopted while the route is undecided, and when a later bind decided it again the later read
// (busy, a refusal) moved the epoch past it.
for (const rebound of [false, true]) {
  test(`a read that was out across a bind that left the route undecided and lands after it, with no hook event, changes nothing${rebound ? ", though a later bind decided the route again" : ""}`, async () => {
    const binds = rebound ? ["bound", "bound", "unprobed", "bound"] : ["bound", "bound", "unprobed", "unprobed"]
    let asked = 0
    let release
    let reads = 0
    const thread = Object.assign(wakeDouble({
      route: false,
      bind: () => ({ status: binds[asked++] ?? binds.at(-1) }),
      observation: () => (++reads === 1
        ? new Promise(resolve => { release = () => resolve(reading("plan", { plan: true })) })
        : { reason: "busy", observed: { status: "busy", stopped: false, plan: null } }),
    }), { replaced: () => true })
    const r = await rig({ thread })
    await idleSession(r)
    await r.clock.advance(30_000) // the tick binds (decided) and its read is out
    await r.clock.advance(30_000) // the next tick binds: undecided
    if (rebound) await r.clock.advance(30_000) // the next one binds: decided again, and reads busy
    assert.equal(reads, rebound ? 2 : 1)
    release()
    await settle()
    const expected = rebound ? "busy" : null
    assert.equal(r.receiver.state(), expected, "no hook event came: the state is what the hooks and the reads since the drop say")
    assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, rebound
      ? { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false }
      : { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
  })
}

// The read that clears a wake is one of these reads too: when it lands after a bind left the route undecided it is not current, so
// it clears nothing, whatever it shows. Only a decided route wakes.
test("a read that would clear a wake but lands after a bind left the route undecided claims nothing and wakes nothing", async () => {
  let binds = 0
  let release
  const thread = Object.assign(wakeDouble({
    bind: () => ({ status: ++binds === 1 ? "bound" : "unprobed" }),
    observation: () => new Promise(resolve => { release = () => resolve(IDLE) }),
  }), { replaced: () => true })
  const r = await rig({ thread, handlers: deliverable() })
  await idleSession(r)
  await r.clock.advance(2000) // the wake poll finds a pending message, and its clearing read is out
  assert.equal(typeof release, "function")
  thread.route = false // the route is off, so the next tick binds again
  await r.clock.advance(28_000)
  assert.equal(binds, 2, "the tick bound again and the probe stayed silent: the route is undecided")
  release()
  await settle()
  assert.deepEqual(r.worker.ops("claim"), [], "nothing is claimed")
  assert.deepEqual(thread.wakes, [], "nothing is woken")
})

// A wake that was cleared while the route was decided does not go out once a bind has left it undecided, even when the wake's own
// reading finds the thread clear: only a decided route wakes.
test("a wake cleared while the route was decided sends no add once a bind has left it undecided: deferred as unknown", async () => {
  let binds = 0
  let release
  let hold = false
  const thread = Object.assign(wakeDouble({
    bind: () => ({ status: ++binds === 1 ? "bound" : "unprobed" }),
    fresh: IDLE,
  }), { replaced: () => true })
  const r = await rig({ thread, handlers: deliverable({ status: () => (hold ? new Promise(resolve => { release = () => resolve({ muted: false }) }) : { muted: false }) }) })
  await idleSession(r)
  hold = true
  await r.clock.advance(2000) // the wake poll clears the wake and claims, and the status call is held
  assert.equal(typeof release, "function")
  thread.route = false // the route is off, so the next tick binds again
  await r.clock.advance(28_000)
  assert.equal(binds, 2, "the tick bound again and the probe stayed silent: the route is undecided")
  release() // the wake goes on: its own reading finds the thread clear
  await settle()
  assert.equal(thread.wakes.length, 1, "the wake reached its own reading")
  assert.deepEqual(thread.adds, [], "no add frame was written")
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "unknown" })
  assert.ok(settleVocabulary(r.worker.ops("settle")[0].result))
})

// The wake's own reading can be taken after a bind has left the route undecided (the claim and the status call come between).
// The wake is refused as unknown (see the previous test), and a Plan Mode reading that it took is adopted by nothing.
test("a wake's own reading that starts after a bind left the route undecided is not kept: the state follows the hooks", async () => {
  let binds = 0
  let release
  let hold = false
  const thread = Object.assign(wakeDouble({
    bind: () => ({ status: ++binds === 1 ? "bound" : "unprobed" }),
    fresh: reading("plan", { plan: true }),
  }), { replaced: () => true })
  const r = await rig({ thread, handlers: deliverable({ status: () => (hold ? new Promise(resolve => { release = () => resolve({ muted: false }) }) : { muted: false }) }) })
  await idleSession(r)
  hold = true
  await r.clock.advance(2000) // the wake poll clears the wake and claims, and the status call is held
  assert.equal(typeof release, "function")
  thread.route = false // the route is off, so the next tick binds again
  await r.clock.advance(28_000)
  assert.equal(binds, 2, "the tick bound again and the probe stayed silent: the route is undecided")
  release() // the wake goes on: its reading shows Plan Mode
  await settle()
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "unknown" }, "no decided route: the wake is refused as unknown")
  assert.deepEqual(thread.adds, [])
  assert.equal(r.receiver.state(), null, "but with no decided route it is not kept: the hooks said idle")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

test("the reading before the add is the newest word only while nothing newer reached the receiver: a refusal that arrived first keeps its own reason", async () => {
  const thread = wakeDouble({ fresh: reading("busy", { status: "busy", plan: null }) })
  let armed = false
  let r = null
  r = await rig({ thread, handlers: deliverable({ status: () => {
    if (armed) { armed = false; void r.receiver.handle({ op: "interrupt" }, hookDouble()) }
    return { muted: false }
  } }) })
  await idleSession(r)
  armed = true
  await r.clock.advance(2000)
  assert.deepEqual(thread.adds, [])
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "stopped" }, "the hook event is newer than the clearing read, and says what it says")
})

// A read that started after the clearing read (the heartbeat's, here) is newer than the wake's own reading: even when it found
// the thread clear, the wake's reading is not the newest word, so the wake is refused as unknown and nothing is added.
test("a newer read that started after the clearing read refuses the wake as unknown", async () => {
  let release
  let hold = false
  const thread = wakeDouble()
  const r = await rig({ thread, handlers: deliverable({ status: () => (hold ? new Promise(resolve => { release = () => resolve({ muted: false }) }) : { muted: false }) }) })
  await idleSession(r)
  hold = true
  await r.clock.advance(2000) // the wake poll clears the wake and claims, and the status call is held
  assert.equal(typeof release, "function")
  thread.calls.length = 0
  await r.clock.advance(28_000) // the heartbeat tick reads the thread: idle, and current
  assert.deepEqual(thread.calls, ["observe"])
  assert.equal(r.receiver.state(), null, "the heartbeat read found the thread clear")
  release()
  await settle()
  assert.equal(thread.wakes.length, 1, "the wake reached its own reading")
  assert.deepEqual(thread.adds, [], "no add frame was written")
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "unknown" })
})

// The clearing read itself can be overtaken: a read that started while it was out (the heartbeat's, here) is the newer word,
// whatever both found. The overtaken clearing read clears nothing, so no attempt is spent, and the wake waits for the next one.
test("a clearing read that a newer read overtook clears nothing: no claim, and the wake waits for the cool-down", async () => {
  let release
  let reads = 0
  const thread = wakeDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(IDLE) }) : IDLE) })
  const r = await rig({ thread, handlers: deliverable() })
  await idleSession(r)
  await r.clock.advance(2000) // the wake poll found a pending message, and its clearing read is out
  assert.equal(typeof release, "function")
  await r.clock.advance(28_000) // the heartbeat tick starts a newer read, which lands at once
  assert.equal(reads, 2, "a newer read started and landed")
  release() // the clearing read lands, overtaken
  await settle()
  assert.deepEqual(r.worker.ops("claim"), [], "an overtaken clearing read spends no attempt")
  assert.deepEqual(r.worker.ops("settle"), [])
  assert.deepEqual(thread.wakes, [])
  await r.clock.advance(8000)
  assert.deepEqual(r.worker.ops("claim"), [], "the cool-down is 10 s")
  await r.clock.advance(2000)
  assert.equal(r.worker.ops("claim").length, 1, "the next clearing read is current and clears the wake")
})

const STOPPED_PLAN_UNKNOWN = reading("stopped", { stopped: true, plan: null })

// The old worker's tick is reading the thread when the worker is retired by a wake poll's refused pending read (no hook
// event, so the read is still current when it comes back). The replacement's join is held open.
async function retiredByPoll() {
  let release
  let reads = 0
  let refuse = false
  let open
  const second = { promise: new Promise(resolve => { open = resolve }) }
  const thread = wakeDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(STOPPED_PLAN_UNKNOWN) }) : IDLE) })
  const r = await rig({ thread, gate: boot => (boot === 2 ? second : undefined), handlers: deliverable({ pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) }) })
  await idleSession(r)
  await r.clock.advance(30_000) // the tick starts and waits on its read
  assert.equal(reads, 1)
  refuse = true
  await r.clock.advance(2000) // a wake poll finds the lease gone: the worker is retired
  assert.equal(r.worker.state.stops, 1)
  refuse = false
  await r.clock.advance(3750) // the rejoin starts, and its join stays open
  assert.equal(r.worker.bootIds.length, 2)
  return { r, release: () => release(), open: () => open(), reads: () => reads }
}

test("a tick's read whose worker a wake poll retired comes back before the replacement has read anything and leaves the state it found", async () => {
  const { r, release, open } = await retiredByPoll()
  release()
  await settle()
  assert.equal(r.receiver.state(), null, "the old read's stopped is not the replacement's state")
  open()
  await settle()
  assert.deepEqual(lastBeat(r), { ...CLEAR_BEAT, wake_ready: true }, "the replacement's first heartbeat does not carry it")
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), null)
  assert.deepEqual(lastBeat(r), { ...CLEAR_BEAT, wake_ready: true })
})

test("a tick's read whose worker a wake poll retired comes back after the replacement has read and leaves the replacement's reading", async () => {
  const { r, release, open, reads } = await retiredByPoll()
  open()
  await settle()
  await r.clock.advance(30_000) // the replacement's own tick reads, and finds the thread clear
  assert.equal(reads(), 2)
  assert.equal(r.receiver.state(), null)
  release() // the old read lands last
  await settle()
  assert.equal(r.receiver.state(), null, "it overwrote nothing: no stopped, no refusal, no new generation")
  await r.clock.advance(30_000)
  assert.deepEqual(lastBeat(r), { ...CLEAR_BEAT, wake_ready: true })
})

// The bind commits the provider and the route, and it is the thread's own state, not the worker's. A retired worker's bind
// that lands after the replacement's must not put its own answer over the replacement's. This one runs the product's thread
// A worker that was retired owns nothing, and neither does the read it started: its Plan Mode is not the replacement's state.
test("a tick's read whose worker a wake poll retired shows Plan Mode, comes back late, and leaves the replacement nothing of it", async () => {
  let release
  let reads = 0
  let refuse = false
  let open
  const second = { promise: new Promise(resolve => { open = resolve }) }
  const thread = wakeDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(reading("plan", { plan: true })) }) : IDLE) })
  const r = await rig({ thread, gate: boot => (boot === 2 ? second : undefined), handlers: deliverable({ pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) }) })
  await idleSession(r)
  await r.clock.advance(30_000) // the tick starts and waits on its read
  refuse = true
  await r.clock.advance(2000) // a wake poll finds the lease gone: the worker is retired
  assert.equal(r.worker.state.stops, 1)
  refuse = false
  await r.clock.advance(3750) // the rejoin starts, and its join stays open
  assert.equal(r.worker.bootIds.length, 2)
  release()
  await settle()
  assert.equal(r.receiver.state(), null, "the old read's Plan Mode is not the replacement's")
})
// over a fake app-server socket; the receiver's timers stay virtual, the socket's are real.
test("a retired tick's bind whose negative probe lands after the replacement's positive probe leaves the route true and threadBound true", async () => {
  const waitFor = async (check, what) => {
    for (let waited = 0; !check() && waited < 3000; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
    assert.ok(check(), `${what} never happened`)
  }
  const dir = mkdtempSync(join(tmpdir(), "acr-"))
  const probes = { count: 0, free: null }
  const record = { id: "session-1", parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai", status: { type: "idle" } }
  const handler = (message, connection) => {
    switch (message.method) {
      case "thread/loaded/list": return { result: { data: ["session-1"], nextCursor: null } }
      case "thread/read": return { result: { thread: record } }
      case "thread/turns/list": return { result: { data: [{ id: "t1", status: "completed" }], nextCursor: null } }
      case "thread/resume": return { result: { thread: record, collaborationMode: { mode: "default", settings: {} } } }
      case "thread/queue/delete": {
        probes.count += 1
        if (probes.count === 1) { connection.socket.destroy(); return undefined } // the first bind never learns the answer: hook-only
        if (probes.count === 2) return new Promise(resolve => { probes.free = () => resolve({ result: { deleted: true } }) }) // the old tick's probe: held, then negative
        return { result: { deleted: false } } // the replacement's probe: positive
      }
      default: return { error: { code: -32601, message: "no" } }
    }
  }
  const path = join(dir, "s.sock")
  const server = await fakeAppServer(path, handler)
  try {
    const real = createThread({ path, threadId: "session-1" })
    const thread = Object.assign(Object.create(real), { opened: [] })
    let refuse = false
    const r = await rig({ thread, handlers: { heartbeat: () => (refuse ? { refused: "STALE_INSTANCE" } : {}) } })
    await waitFor(() => r.worker.bootIds.length === 1, "the first join")
    assert.equal(thread.route, null, "the first bind left the route undecided")
    await r.begin()
    await r.clock.advance(30_000) // the tick binds again: its probe is held
    await waitFor(() => probes.count === 2, "the old tick's probe")
    refuse = true
    await r.op(turn()) // the lease is gone: the worker is retired
    assert.equal(r.worker.state.stops, 1)
    refuse = false
    await r.clock.advance(3750) // the rejoin binds: its probe answers
    await waitFor(() => r.worker.bootIds.length === 2, "the rejoin")
    assert.equal(thread.route, true, "the replacement decided the route")
    await waitFor(() => server.state.open === 1, "the replacement's connection to close, leaving only the held one")
    probes.free() // the old tick's negative answer arrives last
    await waitFor(() => server.state.open === 0, "the old bind to finish and close its connection")
    await settle()
    assert.equal(thread.route, true, "the retired bind's answer is not the thread's route")
    assert.equal(thread.provider, "openai")
    // threadBound follows the route: the replacement's tick reads the thread (it never binds again), which the wire shows.
    await r.op({ op: "stop", permission_mode: "default" }) // the turn ended: nothing is known to run, so the tick reads
    const before = server.methods().filter(method => method === "thread/resume").length
    await r.clock.advance(30_000)
    await waitFor(() => server.methods().filter(method => method === "thread/resume").length > before, "the replacement's own read")
    assert.equal(probes.count, 3, "nothing probed again")
  } finally {
    await server.close()
    rmSync(dir, { recursive: true, force: true })
  }
})
test("a bind that finds the socket untrusted after a join whose probe did not finish does not end chat, wakes nothing, and hook delivery is unchanged", async () => {
  let answer = { status: "unprobed" }
  const thread = wakeDouble({ bind: () => answer, route: null })
  const r = await rig({ handlers: deliverable(), thread })
  assert.equal(r.worker.bootIds.length, 1, "the join came with a main thread whose probe did not finish")
  await idleSession(r)
  answer = { status: "untrusted" }
  await r.clock.advance(30_000) // the tick binds again and the socket is refused
  assert.notEqual(r.receiver.state(), "offline", "chat is not latched off")
  assert.deepEqual(thread.wakes, [], "the route is not decided, so no wake")
  const busy = await r.op(turn())
  assert.match(busy.sent[0].context, /"id":/, "busy delivery through the hook is unchanged")
})

// ---- a suspend between the claim and the add ------------------------------------------------------------------------
// The receiver takes the claim on both of its clocks and hands the thread its wall clock and the wall-clock end of the
// reservation; the real thread checks both right before the add. Here the thread is built from exactly the options that the
// receiver opens it with, and the status call is where the host is suspended: the wall clock jumps 45 s, the monotonic 1 s.
for (const [label, wallStep, sent] of [
  ["a suspend between the status call and the add sends no add and settles failed", 45_000, false],
  ["a wall clock stepped back an hour between the status call and the add does not block the wake", -3_600_000, true],
  ["a wall clock that moves with the monotonic one between the status call and the add leaves the wake as it was", 1_000, true],
]) {
  test(label, async () => {
    const dir = mkdtempSync(join(tmpdir(), "acs-"))
    const path = join(dir, "s.sock")
    const queued = []
    const server = await fakeAppServer(path, controlSocket(false, queued))
    let wallTime = 1_800_000_000_000
    let skewMs = 0
    let armedNow = false
    let real = null
    const opened = []
    const thread = new Proxy({}, {
      get(_target, key) {
        if (key === "opened") return opened
        real ??= createThread(opened[0])
        const value = real[key]
        return typeof value === "function" ? value.bind(real) : value
      },
    })
    try {
      const r = await rig({
        thread, config: { appServer: `unix://${path}` }, skew: () => skewMs, wall: () => wallTime,
        handlers: deliverable({ status: () => {
          if (armedNow) { armedNow = false; skewMs += 1_000; wallTime += wallStep }
          return { muted: false }
        } }),
      })
      await eventually(() => r.worker.bootIds.length === 1, "the join, after a real bind")
      assert.equal(thread.route, true)
      assert.equal(opened[0].wall(), wallTime, "the thread reads the receiver's wall clock")
      await idleSession(r)
      armedNow = true
      await r.clock.advance(WAKE_POLL_MS)
      await eventually(() => r.worker.ops("settle").length === 1, "the wake's settle")
      assert.equal(armedNow, false, "the clocks moved at the status call")
      assert.equal(queued.length, sent ? 1 : 0, sent ? "the add went out" : "no add went out")
      assert.deepEqual(r.worker.ops("settle")[0].result, sent ? { outcome: "handed", reason: null } : { outcome: "failed", reason: "native_unavailable" })
    } finally {
      await server.close()
      rmSync(dir, { recursive: true, force: true })
    }
  })
}

// ---- a mute that commits during the wake's fresh reading -----------------------------------------------------------
// Mute is the ledger's state, and the wake's fresh reading can take seconds. The wake asks the status again after it, as a
// hook asks right before its write, so a mute committed meanwhile sends no add. The thread is the real one, built from the
// options the receiver opens it with, against a control socket that commits the mute while it answers the fresh reading.
for (const [label, mute] of [
  ["a mute committed during the wake's fresh reading sends no add and settles deferred as muted", true],
  ["a wake with no mute asks the status exactly twice and is handed", false],
]) {
  test(label, async () => {
    const dir = mkdtempSync(join(tmpdir(), "acm-"))
    const path = join(dir, "s.sock")
    const queued = []
    let muted = false
    let statuses = 0
    let reading = false
    const base = controlSocket(false, queued)
    const server = await fakeAppServer(path, message => {
      if (reading && message.method === "thread/turns/list") { reading = false; if (mute) muted = true } // the fresh reading
      return base(message)
    })
    let real = null
    const opened = []
    const thread = new Proxy({}, {
      get(_target, key) {
        if (key === "opened") return opened
        real ??= createThread(opened[0])
        const value = real[key]
        return typeof value === "function" ? value.bind(real) : value
      },
    })
    try {
      let armedNow = false
      const r = await rig({
        thread, config: { appServer: `unix://${path}` },
        handlers: deliverable({ status: () => {
          if (armedNow) { statuses += 1; if (statuses === 1) reading = true } // the next turns/list is the wake's fresh reading
          return { muted }
        } }),
      })
      await eventually(() => r.worker.bootIds.length === 1, "the join, after a real bind")
      await idleSession(r)
      armedNow = true
      await r.clock.advance(WAKE_POLL_MS)
      await eventually(() => r.worker.ops("settle").length === 1, "the wake's settle")
      assert.equal(statuses, 2, "one status before the wake and one after its fresh reading")
      assert.equal(server.methods().filter(method => method === "thread/queue/add").length, mute ? 0 : 1)
      assert.deepEqual(r.worker.ops("settle")[0].result, mute ? { outcome: "deferred", reason: "muted" } : { outcome: "handed", reason: null })
    } finally {
      await server.close()
      rmSync(dir, { recursive: true, force: true })
    }
  })
}
