import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { createThread } from "../lib/appserver.js"
import { createReceiver, runReceiver } from "../lib/receiver.js"
import { fakeAppServer } from "./fake-app-server.js"
import {
  baseConfig, APP_SERVER, settle, rig, turn, IDLE, threadDouble, deliverable, idleSession, REASONS, settleVocabulary,
  reading, eventually, controlSocket,
} from "./receiver-doubles.js"

// ---- app-server: thread reads and state ----------------------------------------------------------------------

test("the delivery vocabulary is the core's, and every reason this package can settle is in it", () => {
  assert.deepEqual(Object.keys(REASONS).sort(), ["deferred", "failed", "handed", "uncertain"])
  assert.ok(REASONS.deferred.includes("stale_binding"))
  for (const result of [
    { outcome: "handed", reason: null }, { outcome: "failed", reason: "native_unavailable" },
    { outcome: "uncertain", reason: "transport_ambiguous" }, { outcome: "deferred", reason: "busy" },
    ...["muted", "unknown", "offline", "plan", "stopped"].map(reason => ({ outcome: "deferred", reason })),
  ]) assert.ok(settleVocabulary(result), JSON.stringify(result))
})

test("with no clock injected the receiver runs on the monotonic clock, and nothing but a wake and a staged receipts notice reads the wall clock", t => {
  const wall = t.mock.method(Date, "now", () => 0) // a wall clock that was stepped back to the epoch
  createReceiver({ ...baseConfig, appServer: APP_SERVER }, { sessionId: "session-1", ownerPid: 4242 }, {
    openThread: () => threadDouble(),
  })
  assert.equal(wall.mock.callCount(), 0, "no clock of the receiver is the wall clock")
})

test("without an app-server the package is hook-only: no thread is opened and an idle session waits for its next turn", async () => {
  const r = await rig({ handlers: deliverable() })
  await idleSession(r)
  await r.clock.advance(30_000)
  assert.deepEqual(r.worker.ops("pending"), [])
  assert.equal(r.receiver.state(), null, "idle, from the hooks alone")
})

test("a delegated thread never joins: the thread is checked before the worker starts", async () => {
  const thread = threadDouble({ bind: { status: "child" } })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 0, "no worker, so no join")
  assert.equal(r.receiver.state(), "offline")
  const hook = await r.op({ op: "start", wait_ms: 5000 })
  assert.deepEqual(hook.sent, [{
    disabled: true, message: "SessionYard stopped (CHAT_CHILD_THREAD); the Codex session is unchanged.",
  }])
  assert.deepEqual((await r.op(turn())).sent, [{ disabled: true }])
})

test("a thread the app-server does not list yet does not join: each heartbeat period looks again, and a positive check joins", async () => {
  let answer = { status: "unloaded" }
  const thread = threadDouble({ bind: () => answer })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 0, "a thread that is not there verifies nothing, so no join")
  const hook = await r.op({ op: "start", wait_ms: 5000 })
  assert.deepEqual(hook.sent, [{ context: null }], "the start hook does not wait for a join that is not coming yet")
  await r.clock.advance(29_000)
  assert.equal(thread.calls.filter(call => call === "bind").length, 1, "the next look is a full heartbeat period away")
  for (let period = 0; period < 5; period += 1) await r.clock.advance(30_000)
  assert.equal(r.worker.bootIds.length, 0, "still nothing verified")
  assert.ok(thread.calls.filter(call => call === "bind").length >= 6, "and it kept looking, more often than the rejoin budget allows")
  answer = { status: "bound" }
  await r.clock.advance(30_000)
  assert.equal(r.worker.bootIds.length, 1, "bound, so the join follows the next look")
})

test("a thread that turns out to be a child at a later check ends chat and never joins", async () => {
  let answer = { status: "unloaded" }
  const thread = threadDouble({ bind: () => answer })
  const r = await rig({ thread })
  answer = { status: "child" }
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.bootIds.length, 0, "no worker, so no join")
})

test("a thread that turns out to be a child at a later heartbeat read ends chat and stops the worker", async () => {
  let observation = IDLE
  const thread = threadDouble({ observation: () => observation })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 1)
  observation = { reason: "child", observed: { status: "unknown", stopped: false, plan: null } }
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.state.stops, 1)
})

// A read that a hook event overtook says nothing about the thread now. The session start is such an event: what the read found
// is dropped, and the next read decides.
test("a child answer that lands after a session start does not disable chat, and a current child answer still does", async () => {
  let release
  let reads = 0
  let answer = IDLE
  const child = { reason: "child", observed: { status: "unknown", stopped: false, plan: null } }
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(child) }) : answer) })
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn())
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(30_000) // the tick's read is out
  assert.equal(reads, 1)
  await r.op({ op: "start", wait_ms: 5000 }) // the session start resets what the read was about
  release() // the child answer lands after the reset
  await settle()
  assert.notEqual(r.receiver.state(), "offline", "the stale answer did not disable chat")
  assert.equal(r.worker.state.stops, 0)
  await r.clock.advance(30_000) // the next read decides: the thread is no child
  assert.equal(reads, 2)
  assert.notEqual(r.receiver.state(), "offline")
  answer = child
  await r.clock.advance(30_000) // and a current child answer still ends chat
  assert.equal(reads, 3)
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.state.stops, 1)
})

// A heartbeat rebind is an answer like a read: one that a hook event (a session start) overtook commits nothing and never
// disables. The next tick binds again, and a current child answer still ends chat.
test("a rebind that a session start overtook does not disable chat on a child answer, and a current one still does", async () => {
  let release
  let held
  let binds = 0
  let answer = { status: "stale_binding" }
  const thread = threadDouble({ bind: options => {
    binds += 1
    if (binds !== 2) return answer
    held = options
    return new Promise(resolve => { release = () => resolve({ status: "child" }) })
  } })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 1, "a changed provider joins, unbound")
  await r.begin()
  await r.clock.advance(30_000) // the tick's rebind is out
  assert.equal(binds, 2)
  await r.op({ op: "start", wait_ms: 5000 })
  assert.equal(held.owns(), false, "the overtaken bind owns nothing it could commit")
  release()
  await settle()
  assert.notEqual(r.receiver.state(), "offline", "the stale child answer did not disable chat")
  assert.equal(r.worker.state.stops, 0)
  answer = { status: "child" }
  await r.clock.advance(30_000) // a current child answer still ends chat
  assert.equal(binds, 3)
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.state.stops, 1)
})

// The real thread against a fake app-server: the resume confirms Plan Mode and the newest-turn lookup then fails. The mode
// is kept over the Stop hook's default hint, and the running state is unknown, so the session is reported stopped.
test("a Stop hook with a default hint, then a resume that confirms Plan Mode and a failed newest-turn lookup, reports Plan Mode and unknown", async () => {
  const waitFor = async (check, what) => {
    for (let waited = 0; !check() && waited < 3000; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
    assert.ok(check(), `${what} never happened`)
  }
  const dir = mkdtempSync(join(tmpdir(), "acr-"))
  const record = {
    id: "session-1", parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai", status: { type: "idle" },
  }
  const answers = {
    "thread/loaded/list": () => ({ result: { data: ["session-1"], nextCursor: null } }),
    "thread/read": () => ({ result: { thread: record } }),
    "thread/resume": () => ({ result: { thread: record, collaborationMode: { mode: "plan", settings: {} } } }),
    "thread/turns/list": () => ({ error: { code: -32000, message: "no" } }),
  }
  const server = await fakeAppServer(join(dir, "s.sock"), message => answers[message.method]?.() ?? { error: { code: -32601, message: "no" } })
  try {
    const thread = Object.assign(createThread({ path: join(dir, "s.sock"), threadId: "session-1" }), { opened: [] })
    const r = await rig({ thread })
    await waitFor(() => r.worker.bootIds.length === 1, "the join")
    await r.begin()
    await r.op(turn())
    await r.op({ op: "stop", permission_mode: "default" })
    assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
    await r.clock.advance(30_000) // the tick reads the thread
    await waitFor(() => server.methods().includes("thread/turns/list"), "the newest-turn lookup")
    await waitFor(() => r.worker.ops("heartbeat").at(-1).state.plan_mode === true, "the tick's report")
    assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: true, wake_ready: false })
    assert.notEqual(r.receiver.state(), "offline")
  } finally {
    await server.close()
    rmSync(dir, { recursive: true, force: true })
  }
})

// A current read that finds another provider unbinds the thread, as a bind would: the state follows the hooks (not unknown
// and stopped), the worker stays, and the next tick binds again.
test("a heartbeat read that finds another provider unbinds the thread, follows the hooks and binds again at the next tick", async () => {
  const stale = { reason: "stale_binding", observed: { status: "unknown", stopped: false, plan: null } }
  const thread = threadDouble({ observation: stale })
  const r = await rig({ thread })
  await r.begin()
  await r.op({ op: "stop", permission_mode: "default" })
  thread.calls.length = 0
  await r.clock.advance(30_000) // the read finds provider B
  assert.deepEqual(thread.calls, ["observe"])
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
  assert.notEqual(r.receiver.state(), "offline")
  assert.equal(r.worker.state.stops, 0, "the worker stays")
  await r.clock.advance(30_000) // unbound: the next tick binds again
  assert.equal(thread.calls[1], "bind")
})

test("a provider answer from a read that a hook event overtook is dropped: the thread stays bound", async () => {
  let release
  let reads = 0
  const stale = { reason: "stale_binding", observed: { status: "unknown", stopped: false, plan: null } }
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(stale) }) : IDLE) })
  const r = await rig({ thread })
  await r.begin()
  await r.op({ op: "stop", permission_mode: "default" })
  thread.calls.length = 0
  await r.clock.advance(30_000) // the tick's read is out
  await r.op({ op: "stop", permission_mode: "default" }) // a hook event overtakes it
  release()
  await settle()
  await r.clock.advance(30_000)
  assert.deepEqual(thread.calls, ["observe", "observe"], "still bound: the next tick reads, it does not bind")
})

// The real thread against a fake app-server: once the bind fixed the provider, a heartbeat read whose record names none is no
// provider change. It is an incomplete record, so the read ends there as unknown, and that answer is kept: the thread stays
// bound (an unbinding read would drop it, and the state would follow the Stop hook to idle), and the next tick reads again
// instead of binding.
test("a heartbeat read whose record has no provider does not unbind the thread", async () => {
  const waitFor = async (check, what) => {
    for (let waited = 0; !check() && waited < 3000; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
    assert.ok(check(), `${what} never happened`)
  }
  const dir = mkdtempSync(join(tmpdir(), "acr-"))
  const full = {
    id: "session-1", parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai", status: { type: "idle" },
  }
  const { modelProvider: _dropped, ...bare } = full
  let record = full
  const answers = {
    "thread/loaded/list": () => ({ result: { data: ["session-1"], nextCursor: null } }),
    "thread/read": () => ({ result: { thread: record } }),
    "thread/resume": () => ({ result: { thread: full, collaborationMode: { mode: "default", settings: {} } } }),
    "thread/turns/list": () => ({ result: { data: [{ id: "t1", status: "completed" }], nextCursor: null } }),
  }
  const server = await fakeAppServer(join(dir, "s.sock"), message => answers[message.method]?.() ?? { error: { code: -32601, message: "no" } })
  const reads = () => server.methods().filter(method => method === "thread/read").length
  try {
    const thread = Object.assign(createThread({ path: join(dir, "s.sock"), threadId: "session-1" }), { opened: [] })
    const r = await rig({ thread })
    await waitFor(() => r.worker.bootIds.length === 1, "the join")
    await r.begin()
    await r.op({ op: "stop", permission_mode: "default" })
    record = bare
    const before = reads()
    await r.clock.advance(30_000)
    await waitFor(() => reads() === before + 1 && server.state.open === 0, "the first read")
    await settle()
    assert.equal(r.receiver.state(), "unknown", "the read was kept: the thread is still bound")
    await r.clock.advance(30_000)
    await waitFor(() => reads() === before + 2 && server.state.open === 0, "a second read")
    await settle()
    assert.equal(server.methods().includes("thread/resume"), false, "an incomplete read record ends the read before the resume")
    assert.equal(r.receiver.state(), "unknown", "a second read, not a bind: a bind would leave the thread unbound and the state idle")
  } finally {
    await server.close()
    rmSync(dir, { recursive: true, force: true })
  }
})

test("a changed provider leaves the thread unbound: the worker joins and hook delivery continues", async () => {
  const thread = threadDouble({ bind: { status: "stale_binding" } })
  const r = await rig({ handlers: deliverable(), thread })
  assert.equal(r.worker.bootIds.length, 1, "the thread is a main thread, so it joins")
  await r.begin()
  await r.clock.advance(30_000)
  assert.deepEqual(thread.calls.filter(call => call === "observe"), [], "an unbound thread is never read")
  assert.notEqual(r.receiver.state(), "offline")
  const busy = await r.op(turn())
  assert.match(busy.sent[0].context, /"id":/, "busy delivery through the hook is unchanged")
})

test("a bind that does not answer in time verifies nothing: no join yet, and the next heartbeat period asks again", async () => {
  let asked = 0
  const thread = threadDouble({ bind: () => (++asked === 1 ? new Promise(() => {}) : { status: "bound" }) })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 0)
  await r.clock.advance(3000)
  assert.equal(r.worker.bootIds.length, 0, "the timeout is not a positive check")
  await r.clock.advance(29_000)
  assert.equal(asked, 1)
  await r.clock.advance(1000)
  assert.equal(asked, 2)
  assert.equal(r.worker.bootIds.length, 1, "the second look answered bound")
})

// A bind that is still running when the receiver stops waiting is dropped. What it learns later counts for nothing:
// only the answer of a call that finishes inside the time allowed verifies the thread.
test("a bind that answers after its deadline verifies nothing, and a later `unloaded` does not join on its account", async () => {
  let late
  let asked = 0
  const thread = threadDouble({ bind: () => (++asked === 1
    ? new Promise(resolve => { late = () => { thread.provider = "openai"; resolve({ status: "bound" }) } }) // the real read records the provider as it goes
    : { status: "unloaded" }) })
  const r = await rig({ thread })
  await r.clock.advance(3000)
  assert.equal(r.worker.bootIds.length, 0, "the first bind missed its deadline")
  late() // it finishes after the receiver stopped waiting
  await settle()
  assert.equal(r.worker.bootIds.length, 0, "the late answer is dropped")
  await r.clock.advance(30_000)
  assert.equal(asked, 2)
  assert.equal(r.worker.bootIds.length, 0, "the next bind found the thread unloaded, so there is still nothing verified")
})

// Every worker start binds the thread again. What the first bind found does not carry over to a rejoin: the thread can be
// unloaded, or turn out to be a child, while the receiver waits out its backoff.
async function rejoining(second) {
  let answer = { status: "bound" }
  let refuse = true
  const thread = threadDouble({ bind: () => answer })
  const r = await rig({ thread, handlers: { pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) } })
  await r.begin()
  assert.equal(r.worker.bootIds.length, 1, "the first join is verified by the first bind")
  await r.op(turn()) // the lease is gone: the worker stops and the bounded rejoin starts
  assert.equal(r.worker.state.stops, 1)
  answer = second
  refuse = false
  await r.clock.advance(3750) // the rejoin fires
  return { r, thread, answer: next => { answer = next }, binds: () => thread.calls.filter(call => call === "bind").length }
}

test("a rejoin binds again: a thread that is no longer loaded starts no worker, and a later positive bind does", async () => {
  const { r, answer, binds } = await rejoining({ status: "unloaded" })
  assert.equal(binds(), 2, "the rejoin looked at the thread again")
  assert.equal(r.worker.bootIds.length, 1, "and no worker started on the strength of the first bind")
  await r.clock.advance(29_000)
  assert.equal(binds(), 2, "the next look is a heartbeat period away")
  assert.equal(r.worker.bootIds.length, 1)
  answer({ status: "bound" })
  await r.clock.advance(1000)
  assert.equal(binds(), 3)
  assert.equal(r.worker.bootIds.length, 2, "a bind that finds the thread joins it")
})

test("a rejoin binds again: a thread that has become a child ends chat the way the first join would, and starts no worker", async () => {
  const { r, binds } = await rejoining({ status: "child" })
  assert.equal(binds(), 2)
  assert.equal(r.worker.bootIds.length, 1, "no new worker")
  assert.equal(r.receiver.state(), "offline")
  assert.deepEqual((await r.op(turn())).sent, [{
    disabled: true, message: "SessionYard stopped (CHAT_CHILD_THREAD); the Codex session is unchanged.",
  }])
  await r.clock.advance(120_000)
  assert.equal(binds(), 2, "chat stays off: nothing looks again")
  assert.equal(r.worker.bootIds.length, 1)
})

// A retry inside a rejoin episode belongs to that episode: it spends no budget, but the two-hour window still ends it. A
// first join has no episode, so its retries have no end.
test("a rejoin whose thread stays unloaded ends with the rejoin episode window, which a first join does not have", async () => {
  const { r, binds } = await rejoining({ status: "unloaded" })
  await r.clock.advance(7_000_000) // inside the two hours counted from the first refusal: still looking
  assert.equal(r.receiver.state() === "offline", false)
  assert.ok(binds() > 200)
  await r.clock.advance(200_000)
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.bootIds.length, 1, "no worker ever started on the strength of the first bind")
  const hook = await r.op(turn())
  assert.match(hook.sent[0].message, /REJOIN_WINDOW/)
})

// A bind takes time, and the two-hour episode of a rejoin can end while it runs.
test("a bind that carries a rejoin past the two-hour episode starts no worker", async () => {
  let jump = 0
  let asked = 0
  // The rejoin's own bind is the second one: it takes the policy's clock to the end of the episode.
  const thread = threadDouble({ bind: () => { if (++asked === 2) jump = 7_200_000; return { status: "bound" } } })
  let refuse = true
  const r = await rig({ thread, skew: () => jump, handlers: { pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) } })
  await r.begin()
  await r.op(turn()) // the lease is gone: the episode starts, and the rejoin is scheduled
  refuse = false
  await r.clock.advance(3750) // the rejoin fires inside the episode; its bind ends after the episode
  assert.equal(asked, 2)
  assert.equal(r.worker.bootIds.length, 1, "no worker starts after the episode ended")
  assert.equal(r.receiver.state(), "offline")
  assert.match((await r.op(turn())).sent[0].message, /REJOIN_WINDOW/)
})

// The old worker's heartbeat tick can be waiting on an app-server read when the worker is retired. When the read
// returns during the replacement's join, the worker must not be asked anything: it answers busy, and chat would end.
test("a heartbeat tick that was reading when its worker was retired sends nothing to the replacement and disables nothing", async () => {
  let release
  let reads = 0
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(IDLE) }) : IDLE) })
  let refuse = false
  let open
  const second = { promise: new Promise(resolve => { open = resolve }) }
  const r = await rig({ thread, gate: boot => (boot === 2 ? second : undefined), handlers: { heartbeat: () => (refuse ? { refused: "STALE_INSTANCE" } : {}) } })
  await r.begin()
  await r.clock.advance(30_000) // the tick starts and waits on its read
  assert.equal(reads, 1)
  refuse = true
  await r.op(turn()) // a prompt's heartbeat finds the lease gone: the worker is retired
  assert.equal(r.worker.state.stops, 1)
  refuse = false
  await r.clock.advance(3750) // the rejoin starts, and its join stays open
  assert.equal(r.worker.bootIds.length, 2)
  release() // the old tick's read comes back during that join
  await settle()
  assert.equal(r.worker.state.busy, 0, "nothing was asked of a worker whose join is in flight")
  assert.notEqual(r.receiver.state(), "offline", "chat is not disabled")
  const heartbeats = r.worker.ops("heartbeat").length
  open()
  await settle()
  assert.notEqual(r.receiver.state(), "offline", "and the rejoin completes")
  assert.equal(r.worker.ops("heartbeat").length, heartbeats + 1, "with the replacement's own first heartbeat, and no other")
  assert.equal(r.worker.state.busy, 0)
  assert.match((await r.op(turn())).sent[0].context, /SessionYard is available/)
})

// The real thread against a fake app-server: the thread is still in the loaded list when the rejoin asks, but its read
// says it has unloaded since. Only a worker started on a positive read may join.
test("a rejoin whose read finds a listed thread unloaded starts no worker, and a later read that finds it loaded does", async () => {
  const waitFor = async (check, what) => {
    for (let waited = 0; !check() && waited < 3000; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
    assert.ok(check(), `${what} never happened`)
  }
  const dir = mkdtempSync(join(tmpdir(), "acr-"))
  let status = "idle"
  const answers = {
    "thread/loaded/list": () => ({ result: { data: ["session-1"], nextCursor: null } }),
    "thread/read": () => ({ result: { thread: {
      id: "session-1", parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai", status: { type: status },
    } } }),
  }
  const server = await fakeAppServer(join(dir, "s.sock"), message => answers[message.method]?.() ?? { error: { code: -32601, message: "no" } })
  const reads = () => server.methods().filter(method => method === "thread/read").length
  try {
    const thread = Object.assign(createThread({ path: join(dir, "s.sock"), threadId: "session-1" }), { opened: [] })
    let refuse = false
    const r = await rig({ thread, handlers: { pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) } })
    await waitFor(() => r.worker.bootIds.length === 1, "the first join")
    await r.begin()
    refuse = true
    await r.op(turn()) // the lease is gone: the rejoin is scheduled
    refuse = false
    status = "notLoaded"
    await r.clock.advance(3750) // the rejoin binds: listed, but read as notLoaded
    await waitFor(() => reads() === 2, "the rejoin's read")
    await settle()
    assert.equal(r.worker.bootIds.length, 1, "no worker starts on a read that says notLoaded")
    status = "idle"
    await r.clock.advance(30_000) // the next look finds it loaded
    await waitFor(() => r.worker.bootIds.length === 2, "the join after a positive read")
  } finally {
    await server.close()
    rmSync(dir, { recursive: true, force: true })
  }
})

// Positive evidence only. The real thread against a fake app-server: a record joins only when its origin is a non-empty string or an
// object and its status is one that a loaded thread documents. A record that shows less is no basis for a join, and nothing is
// asked of the app-server beyond the handshake, the list and the read.
const documented = (over = {}) => ({
  id: "session-1", parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai", status: { type: "idle" }, ...over,
})
const withoutStatus = () => { const record = documented(); delete record.status; return record }
for (const [label, record, joins] of [
  ["the documented shapes", documented(), true],
  ["an active thread", documented({ status: { type: "active", activeFlags: [] } }), true],
  ["a thread in systemError", documented({ status: { type: "systemError" } }), true],
  ["the record codex-cli 0.171.0 returns for a TUI attached with --remote", documented({
    sessionId: "session-1", forkedFromId: null, attachedToThreadId: null, source: "vscode", threadSource: "user", originator: "codex-tui",
    agentNickname: null, turns: [],
  }), true],
  ["an object origin", documented({ source: { custom: "x" } }), true],
  ["an empty origin", documented({ source: "" }), false],
  ["an array origin", documented({ source: ["cli"] }), false],
  ["an empty array origin", documented({ source: [] }), false],
  ["a numeric origin", documented({ source: 7 }), false],
  ["no status", withoutStatus(), false],
  ["a status without a type", documented({ status: {} }), false],
  ["a status type that is not known", documented({ status: { type: "future" } }), false],
  ["an empty status type", documented({ status: { type: "" } }), false],
  ["the status type unknown", documented({ status: { type: "unknown" } }), false],
  ["a status type that is not a string", documented({ status: { type: ["idle"] } }), false],
  ["a status that is only a string", documented({ status: "idle" }), false],
]) {
  test(`a thread read with ${label} ${joins ? "starts the worker" : "starts no worker and asks nothing more"}`, async () => {
    const waitFor = async (check, what) => {
      for (let waited = 0; !check() && waited < 3000; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
      assert.ok(check(), `${what} never happened`)
    }
    const dir = mkdtempSync(join(tmpdir(), "acr-"))
    const answers = {
      "thread/loaded/list": () => ({ result: { data: ["session-1"], nextCursor: null } }),
      "thread/read": () => ({ result: { thread: record } }),
    }
    const server = await fakeAppServer(join(dir, "s.sock"), message => answers[message.method]?.() ?? { error: { code: -32601, message: "no" } })
    try {
      const thread = Object.assign(createThread({ path: join(dir, "s.sock"), threadId: "session-1" }), { opened: [] })
      const r = await rig({ thread })
      if (joins) await waitFor(() => r.worker.bootIds.length === 1, "the join")
      else {
        await waitFor(() => server.methods().includes("thread/read"), "the read")
        await waitFor(() => server.state.open === 0, "the bind to end")
        await settle()
        assert.equal(r.worker.bootIds.length, 0, "no worker starts")
        assert.deepEqual(server.methods().filter(method => !["initialize", "thread/loaded/list", "thread/read"].includes(method)), [], "nothing else is asked")
      }
    } finally {
      await server.close()
      rmSync(dir, { recursive: true, force: true })
    }
  })
}

test("a bind whose read is not in after 3 seconds is aborted at once, so what it learns later is recorded nowhere", async () => {
  const signals = []
  const thread = threadDouble({ bind: options => { signals.push(options?.signal); return new Promise(() => {}) } })
  const r = await rig({ thread })
  await r.clock.advance(2999)
  assert.equal(signals[0]?.aborted, false, "still within the read deadline")
  await r.clock.advance(1)
  assert.equal(signals[0]?.aborted, true, "the deadline aborts the call's own token")
  assert.equal(r.worker.bootIds.length, 0)
})

// ---- a control socket that cannot be trusted ---------------------------------------------------------------------------

test("a control socket that cannot be trusted is no positive check: no join, chat is not latched off, and the join follows once it can be", async () => {
  let answer = { status: "untrusted" }
  const thread = threadDouble({ bind: () => answer })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 0, "an untrusted socket verifies nothing, so no join")
  const hook = await r.op({ op: "start", wait_ms: 5000 })
  assert.deepEqual(hook.sent, [{ context: null }], "no refusal text: the receiver is not disabled, it is waiting")
  for (let period = 0; period < 4; period += 1) await r.clock.advance(30_000)
  assert.equal(r.worker.bootIds.length, 0)
  assert.ok(thread.calls.filter(call => call === "bind").length >= 5, "it keeps looking every heartbeat period")
  answer = { status: "bound" }
  await r.clock.advance(30_000)
  assert.equal(r.worker.bootIds.length, 1, "the path is fixed: the join follows the next look")
})

test("a bind that finds the socket untrusted after the join does not end chat, and hook delivery is unchanged", async () => {
  let answer = { status: "stale_binding" }
  const thread = threadDouble({ bind: () => answer })
  const r = await rig({ handlers: deliverable(), thread })
  assert.equal(r.worker.bootIds.length, 1, "the join came with a main thread whose provider changed")
  await idleSession(r)
  answer = { status: "untrusted" }
  await r.clock.advance(30_000) // the tick binds again and the socket is refused
  assert.notEqual(r.receiver.state(), "offline", "chat is not latched off")
  const busy = await r.op(turn())
  assert.match(busy.sent[0].context, /"id":/, "busy delivery through the hook is unchanged")
})

// A thread that joined unbound is bound by a later heartbeat, as a rejoin binds again: it is read from then on, and a child
// found by that bind ends chat the way the first join would.
test("a thread that joined unbound is bound by a later heartbeat and read from then on", async () => {
  let answer = { status: "stale_binding" }
  const thread = threadDouble({ bind: () => answer, observation: reading("stopped", { stopped: true }) })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 1, "the thread is a main thread, so it joins")
  await idleSession(r)
  await r.clock.advance(30_000)
  assert.deepEqual(thread.calls.filter(call => call === "observe"), [], "unbound, so never read")
  assert.equal(r.receiver.state(), null)
  answer = { status: "bound" }
  await r.clock.advance(30_000) // the tick binds again and finds the recorded provider, then reads
  assert.equal(thread.calls.filter(call => call === "observe").length, 1)
  assert.equal(r.receiver.state(), "stopped", "the read is kept once the thread is bound")
})

test("a thread that joined unbound and is found to be a child by a later heartbeat ends chat and stops the worker", async () => {
  let answer = { status: "stale_binding" }
  const thread = threadDouble({ bind: () => answer })
  const r = await rig({ thread })
  assert.equal(r.worker.bootIds.length, 1)
  await idleSession(r)
  answer = { status: "child" }
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.state.stops, 1)
})


// A receiver is a long-lived process that keeps a socket, a lock and the worker's binding file in the state directory, so it
// does not start below a directory that others can change: it refuses before it creates, binds or starts anything.
test("a receiver does not start in a state directory below a directory that others can change, and creates nothing there", async () => {
  const root = mkdtempSync(join(tmpdir(), "acr-"))
  try {
    const parent = join(root, "p")
    mkdirSync(parent)
    chmodSync(parent, 0o777)
    const state = join(parent, "s")
    mkdirSync(state, { mode: 0o700 })
    chmodSync(state, 0o700)
    const file = join(root, "chat.json")
    writeFileSync(file, JSON.stringify({ ...baseConfig, chatEnabled: true, directory: state }))
    chmodSync(file, 0o600)
    await assert.rejects(runReceiver(["session-1", "1"], { AGENT_CHAT_CODEX_CONFIG: file }), { code: "CHAT_SOCKET_DIRECTORY" })
    assert.deepEqual(readdirSync(state), [], "no socket, no lock, no worker directory")
  } finally { rmSync(root, { recursive: true, force: true }) }
})


// ---- a queue probe that was not positive belongs to the socket it was taken on ----------------------------------------------

// Another listener takes over `path` without that path ever being bound twice: it listens under a second name and is renamed
// over the first, so the two sockets have different inodes and the first one is still alive. Closing a Node listener unlinks
// the name it was bound under, which by then is the replacement's, so the first listener is closed last.
async function takeOver(path, handler) {
  const spare = `${path}.next`
  const next = await fakeAppServer(spare, handler)
  renameSync(spare, path)
  return next
}

test("a queue probe that was negative on one socket is decided again when the path names another one: the receiver wakes without a restart", async () => {
  const dir = mkdtempSync(join(tmpdir(), "acr-"))
  const path = join(dir, "s.sock")
  const queued = []
  const first = await fakeAppServer(path, controlSocket(true, queued)) // answers the probe `deleted: true`: not the documented answer
  let second
  let r
  let binds = 0
  // The thread reads the receiver's manual clock, so the reservation of a wake is measured on the clock that issued it.
  const real = createThread({ path, threadId: "session-1", now: () => (r ? r.clock.now() : Date.now()) })
  const thread = Object.assign(Object.create(real), { opened: [], bind(options) { binds += 1; return real.bind(options) } })
  try {
    r = await rig({ thread, handlers: deliverable() })
    await eventually(() => r.worker.bootIds.length === 1, "the join, which waits for the bind of the first socket")
    assert.equal(thread.route, false, "the probe on the first socket was negative")
    await idleSession(r)
    await r.clock.advance(70_000) // two heartbeats, and every wake poll between them, on the socket that was probed
    await eventually(() => r.worker.ops("heartbeat").length === 2, "both heartbeats, with the reads they wait for")
    assert.deepEqual(r.worker.ops("claim"), [], "a route that is not positive wakes nothing")
    assert.equal(binds, 1, "the socket is the one that was probed: no heartbeat binds again, so none connects for it")
    second = await takeOver(path, controlSocket(false, queued)) // an app-server that answers the probe as documented
    // The next heartbeat finds another socket at the path and binds again. The real I/O of that bind must run on a clock that
    // stands still, or the read limit of the bind (3 s of this clock) runs out under it: the clock moves a second at a time,
    // and stops after the step in which the heartbeat started the bind.
    for (let step = 0; step < 31 && binds === 1; step += 1) await r.clock.advance(1_000)
    assert.equal(binds, 2, "the heartbeat bound again: the path names another socket than the probe was taken on")
    await eventually(() => thread.route === true, "the replacement to be probed")
    for (let poll = 0; poll < 60 && r.worker.ops("claim").length === 0; poll += 1) {
      await r.clock.advance(2_000) // one wake poll
      for (let waited = 0; r.worker.ops("claim").length === 0 && waited < 100; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
    }
    assert.equal(r.worker.ops("claim").length, 1, "the next wake poll claims: the receiver is wake-capable without a restart")
    await eventually(() => queued.length === 1, "the queued wake")
    assert.match(queued[0].clientUserMessageId, /^agent-chat:attempt-1$/)
    await eventually(() => r.worker.ops("settle").length === 1, "the settle after the wake")
    assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "handed", reason: null })
    assert.equal(first.methods().includes("thread/queue/add"), false, "nothing was ever queued on the socket that failed the probe")
  } finally {
    await first.close()
    await second?.close()
    rmSync(dir, { recursive: true, force: true })
  }
})
