import test from "node:test"
import assert from "node:assert/strict"
import { EventEmitter } from "node:events"
import { PassThrough } from "node:stream"
import { existsSync } from "node:fs"
import { processStartTime } from "../lib/receiver.js"
import { setupHash } from "../lib/ipc.js"
import { INSTANCE_LIMIT_NOTICE } from "../lib/notice.js"
import { startWorker } from "../lib/worker.js"
import { MAX_BINDING_BYTES, MAX_OUTPUT_BYTES } from "../lib/channel.js"
import {
  ROOM, APP_SERVER, baseConfig, uid, validRow, bytes, settle, workerDouble, hookDouble, rig, turn, deliverable, wakeDouble,
} from "./receiver-doubles.js"

test("a session start joins, reports unknown and stopped, and announces the binding", async () => {
  const r = await rig()
  assert.equal(r.worker.bootIds.length, 1)
  assert.deepEqual(r.worker.ops("heartbeat")[0].state, { native_state: "unknown", stopped: true, plan_mode: false })
  const hook = await r.op({ op: "start", wait_ms: 5000 })
  const reply = hook.sent[0]
  assert.equal(reply.ack, true)
  assert.match(reply.message, /^Agent Chat: joined as 11111111-1111-4111-8111-111111111111 in room 33333333-/)
  assert.match(reply.context, /Agent Chat is available to this session/)
  assert.match(reply.context, /supersedes every earlier Agent Chat binding/)
  const binding = JSON.parse(reply.context.split("\n").at(-1))
  assert.equal(binding.harness, "codex")
  assert.equal(binding.native_session_id, "session-1")
  assert.equal(binding.python, baseConfig.python)
  assert.equal(binding.instance_file, `/tmp/agent-chat-state/${r.worker.bootIds[0]}.json`)
  assert.ok(bytes(reply.context) <= MAX_BINDING_BYTES)
  assert.doesNotMatch(JSON.stringify(reply), /synthetic-host-token/)
  assert.deepEqual(Object.keys(r.worker.log.find(entry => entry.op === "heartbeat").state).sort(), ["native_state", "plan_mode", "stopped"])
})

// A binding that could not be shown must not be joined for. The receiver renders the longest binding any join could give this
// config (UUIDs, `<boot id>.json` in the state directory, a 63-character host) and refuses before the join when it does not
// fit: chat stays off, with the code, and no worker starts. The bound is the worst case, so a path that fits with the host
// this join would give, but not with the longest one, is refused too.
test("an interpreter path that makes the longest binding too long starts no worker and says so; one byte shorter joins", async () => {
  const sized = await rig()
  const shown = bytes((await sized.begin()).sent[0].context)
  const host = "synthetic-host"
  const fits = baseConfig.python.length + (MAX_BINDING_BYTES - shown) - (63 - host.length) // the longest binding is exactly the limit
  const python = length => `/usr/bin/${"p".repeat(length - "/usr/bin/".length)}`
  const joins = await rig({ config: { python: python(fits) } })
  assert.equal(joins.worker.bootIds.length, 1, "the longest binding is exactly the limit: it joins")
  assert.ok(bytes((await joins.begin()).sent[0].context) <= MAX_BINDING_BYTES)
  for (const length of [fits + 1, 4000]) {
    const r = await rig({ config: { python: python(length) } })
    assert.equal(r.worker.bootIds.length, 0, `no worker for a ${length}-byte interpreter path`)
    assert.equal(r.receiver.state(), "offline")
    const start = await r.op({ op: "start", wait_ms: 5000 })
    assert.deepEqual(start.sent, [{ disabled: true, message: "Agent Chat stopped (CHAT_BINDING_TOO_LONG); the Codex session is unchanged." }])
  }
})

// The worst case rests on the core's grammar. A join whose own binding does not fit after all (a host outside that grammar),
// or lacks a field, is not kept: the worker is stopped at once and chat stays off with the code, not joined and silent.
test("a join whose own binding does not fit, or lacks a field, is ended at once and says so", async () => {
  for (const [change, code] of [
    [joined => ({ ...joined, host: "h".repeat(MAX_BINDING_BYTES) }), "CHAT_BINDING_TOO_LONG"],
    [joined => ({ ...joined, instance_file: "" }), "CHAT_PROTOCOL_INVALID"],
    ...["instance_file", "room_id", "session_id", "instance_id", "host", "harness"].flatMap(field => [undefined, 7].map(value =>
      [joined => ({ ...joined, [field]: value }), "CHAT_PROTOCOL_INVALID"])),
  ]) {
    const double = workerDouble()
    const r = await rig({ start: (config, identity) => {
      const worker = double.startProcess(config, identity)
      return { ...worker, ready: worker.ready.then(change) }
    } })
    assert.equal(double.bootIds.length, 1, code)
    assert.equal(double.state.stops, 1, `the joined worker is stopped (${code})`)
    assert.deepEqual(double.ops("heartbeat"), [], code)
    assert.equal(r.receiver.state(), "offline", code)
    const start = await r.op({ op: "start", wait_ms: 5000 })
    assert.deepEqual(start.sent, [{ disabled: true, message: `Agent Chat stopped (${code}); the Codex session is unchanged.` }])
  }
})

// Metadata mode has no retry marker, so it claims the candidates whole. When their widest rendering does not fit beside a
// binding still to be announced, nothing is claimed: the binding goes alone, and the next hook, with the room the binding
// left, is offered the same batch whole. No attempt is spent on a notice that could not be shown.
test("metadata rows that do not fit beside a long unannounced binding are not claimed; the binding goes alone, and the next hook delivers them", async () => {
  const sized = await rig()
  const shown = bytes((await sized.begin()).sent[0].context)
  const fits = baseConfig.python.length + (MAX_BINDING_BYTES - shown) - (63 - "synthetic-host".length)
  const ids = Array.from({ length: 16 }, (_, index) => uid(index + 1))
  const r = await rig({
    config: { python: `/usr/bin/${"p".repeat(fits - "/usr/bin/".length)}` },
    handlers: deliverable({ pending: () => ({ messages: ids }) }),
  })
  r.worker.log.length = 0
  const first = await r.op(turn())
  assert.ok(bytes(first.sent[0].context) > MAX_BINDING_BYTES - 100, "the binding is near the cap")
  assert.equal(r.worker.ops("pending").length, 1)
  assert.deepEqual(r.worker.ops("claim"), [], "nothing is claimed")
  assert.deepEqual(r.worker.ops("settle"), [], "no attempt is spent")
  assert.deepEqual(first.sent.map(frame => frame.context), [first.sent[0].context])
  assert.match(first.sent[0].context, /^Agent Chat is available/)
  assert.equal(first.sent[0].context.includes(uid(1)), false, "the binding goes alone")
  const next = await r.op(turn())
  assert.deepEqual(r.worker.ops("claim").map(entry => entry.messages), [ids], "the batch is claimed whole")
  for (const id of ids) assert.ok(next.sent[0].context.includes(id), id)
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "handed", reason: null }])
})

// The estimate holds every metadata row at its widest. The longest interpreter path whose hook, beside an unannounced
// binding, still claims is found by bisection: there the claimed rows at their widest are handed, and one byte longer the
// binding goes alone with nothing claimed. A claim is never spent on rows at their widest that cannot be shown.
test("beside an unannounced binding, widest metadata rows are claimed exactly when their notice fits", async () => {
  const ids = Array.from({ length: 16 }, (_, index) => uid(index + 1))
  const widestRow = id => validRow(id, { kind: "consultation", history_after: "9223372036854775807" })
  const hook = async length => {
    const r = await rig({
      config: { python: `/usr/bin/${"p".repeat(length - "/usr/bin/".length)}` },
      handlers: deliverable({
        pending: () => ({ messages: ids }),
        claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(widestRow) }),
      }),
    })
    const sent = await r.op(turn())
    return { claimed: r.worker.ops("claim").length > 0, settled: r.worker.ops("settle").map(entry => entry.result), sent: sent.sent }
  }
  let lo = baseConfig.python.length
  let hi = 1500
  assert.equal((await hook(lo)).claimed, true)
  assert.equal((await hook(hi)).claimed, false)
  while (hi - lo > 1) {
    const mid = Math.floor((lo + hi) / 2)
    if ((await hook(mid)).claimed) lo = mid
    else hi = mid
  }
  const last = await hook(lo)
  assert.deepEqual(last.settled, [{ outcome: "handed", reason: null }], `the longest path that claims (${lo} bytes) hands its notice`)
  assert.ok(bytes(last.sent[0].context) <= MAX_OUTPUT_BYTES)
  const over = await hook(hi)
  assert.deepEqual(over.settled, [], "one byte longer spends no attempt")
  assert.match(over.sent[0].context, /^Agent Chat is available/)
})

// A start drops the earlier receipt before it announces: a compaction may have removed the text, so a start whose write is
// not confirmed leaves the binding unannounced, and the next tool hook carries it.
test("a start whose announcement is not confirmed leaves the binding to the next tool hook", async () => {
  for (const hook of [{ receipt: "failed" }, { answer: false }]) {
    const r = await rig()
    await r.begin() // the first start is confirmed
    await r.op({ op: "start", wait_ms: 0 }, hookDouble({ events: r.events, ...hook })) // a compaction: no confirmed write
    const tool = await r.op(turn({ event: "tool" }))
    assert.match(tool.sent[0].context ?? "", /Agent Chat is available/, JSON.stringify(hook))
  }
})

test("the binding is announced once, then re-announced by every later start event", async () => {
  const r = await rig()
  await r.begin()
  const quiet = await r.op(turn())
  assert.deepEqual(quiet.sent, [{ context: null }], "a turn after the announcement adds nothing")
  const compact = await r.op({ op: "start", wait_ms: 0 })
  assert.match(compact.sent[0].context, /Agent Chat is available/, "a compaction may have dropped the earlier text")
})

test("a binding whose write was not confirmed is announced again", async () => {
  const r = await rig()
  await r.op({ op: "start", wait_ms: 5000 }, hookDouble({ events: r.events, receipt: "failed" }))
  const next = await r.op(turn())
  assert.match(next.sent[0].context, /Agent Chat is available/)
})

test("a start event does not wait past its budget for a join that is still pending", async () => {
  let open
  const gate = { promise: new Promise(resolve => { open = resolve }) }
  const r = await rig({ gate })
  const hook = hookDouble()
  const answered = r.receiver.handle({ op: "start", wait_ms: 5000 }, hook)
  await settle()
  assert.deepEqual(hook.sent, [], "still waiting")
  await r.clock.advance(5000)
  await answered
  assert.deepEqual(hook.sent, [{ context: null }])
  open()
  await settle()
  const later = await r.op(turn())
  assert.match(later.sent[0].context, /Agent Chat is available/, "the next event announces what the start could not")
})

// Issue #193: the prompt whose hook started the receiver carries `wait_ms`, and its own reply announces the new binding.
test("a prompt that started the receiver waits for the join, then announces the new binding without a delivery request", async () => {
  let open
  // A pending request that never answers must not hold the binding.
  const calls = deliverable()
  let pending = () => new Promise(() => {})
  const r = await rig({ gate: { promise: new Promise(resolve => { open = resolve }) }, handlers: { ...calls, pending: fields => pending(fields) } })
  const hook = hookDouble()
  const answered = r.receiver.handle(turn({ wait_ms: 6000 }), hook)
  await r.clock.advance(3000)
  assert.deepEqual(hook.sent, [], "still waiting for the join")
  open()
  await answered
  assert.equal(hook.sent.length, 1)
  assert.match(hook.sent[0].context, /Agent Chat is available/)
  assert.equal(r.worker.ops("pending").length, 0)
  pending = calls.pending
  const next = await r.op(turn())
  assert.ok(next.sent[0].context.includes(uid(1)), "the next hook delivers")
  assert.doesNotMatch(next.sent[0].context, /Agent Chat is available/, "and does not repeat the binding")
})

test("a prompt that started the receiver still reports busy when the first heartbeat left before it arrived", async () => {
  const r = await rig()
  await settle()
  const states = () => r.worker.ops("heartbeat").map(entry => entry.state.native_state)
  assert.ok(states().length > 0 && !states().includes("busy"), "the join reported the state before the prompt")
  const hook = await r.op(turn({ wait_ms: 6000 }))
  assert.match(hook.sent[0].context, /Agent Chat is available/)
  await settle()
  assert.equal(states().at(-1), "busy")
})

test("a prompt's wait for the join ends with its patience, and a prompt that found a running receiver does not wait", { timeout: 10_000 }, async () => {
  let open
  const r = await rig({ gate: { promise: new Promise(resolve => { open = resolve }) } })
  assert.deepEqual((await r.op(turn())).sent, [{ context: null }], "no wait_ms: answered with no time passed")
  const hook = hookDouble()
  const answered = r.receiver.handle(turn({ patience_ms: 4500, wait_ms: 60_000 }), hook)
  await r.clock.advance(4499)
  assert.deepEqual(hook.sent, [])
  await r.clock.advance(1)
  await answered
  assert.deepEqual(hook.sent, [{ context: null }], "the turn goes on without a binding")
  open()
  await settle()
  assert.match((await r.op(turn())).sent[0].context, /Agent Chat is available/, "the next hook announces it")
})

async function idle(r) {
  await r.begin()
  await r.op(turn())
  await r.op({ op: "stop", permission_mode: "default" })
  r.worker.log.length = 0
  r.events.length = 0
}

test("a worker refusal that proves the lease gone starts the bounded rejoin and re-announces the binding", async () => {
  let refuse = true
  const r = await rig({ handlers: { pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) } })
  await r.begin()
  const first = await r.op(turn())
  assert.deepEqual(first.sent, [{ context: null }])
  assert.equal(r.worker.state.stops, 1, "the old worker is stopped")
  assert.equal(r.worker.bootIds.length, 1)
  refuse = false
  await r.clock.advance(3749)
  assert.equal(r.worker.bootIds.length, 1, "5 s base, jitter 0.5 to 1.0: this run waits 3.75 s")
  await r.clock.advance(1)
  assert.equal(r.worker.bootIds.length, 2)
  assert.notEqual(r.worker.bootIds[0], r.worker.bootIds[1])
  const after = await r.op(turn())
  assert.match(after.sent[0].context, new RegExp(r.worker.bootIds[1]))
  assert.match(after.sent[0].context, /previous instance_file is no longer valid/)
  assert.doesNotMatch(after.sent[0].context, new RegExp(r.worker.bootIds[0]))
})

test("a binding retired while the first turn runs is never announced, and the rejoin announces the new one", async () => {
  let refuse = true
  const r = await rig({ handlers: { pending: () => (refuse ? { refused: "STALE_INSTANCE" } : { messages: [] }) } })
  // No start event ran, so the first binding is still unannounced when the turn begins.
  const failed = await r.op(turn())
  assert.deepEqual(failed.sent, [{ context: null }], "the lease the turn found gone is not announced")
  assert.equal(r.worker.state.stops, 1)
  refuse = false
  await r.clock.advance(3750)
  assert.equal(r.worker.bootIds.length, 2)
  const next = await r.op(turn())
  assert.match(next.sent[0].context, new RegExp(r.worker.bootIds[1]), "the new binding is announced")
  assert.doesNotMatch(next.sent[0].context, new RegExp(r.worker.bootIds[0]))
})

// The two awaits in a turn, the state report and the delivery, can each end the
// binding the turn started with; neither may leave its announcement behind.
const fatal = Object.assign(new Error("x"), { code: "CHAT_PROTOCOL_INVALID", operation: "pending" })
for (const [label, answers] of [
  ["its state report finds the lease gone", () => { let beats = 0; return { heartbeat: () => (++beats > 1 ? { refused: "STALE_INSTANCE" } : {}) } }],
  ["its delivery fails chat closed", () => ({ pending: () => { throw fatal } })],
]) {
  test(`a turn announces nothing when ${label}`, async () => {
    const r = await rig({ handlers: answers() })
    const hook = await r.op(turn())
    assert.deepEqual(hook.sent, [{ context: null }])
    assert.equal(r.worker.state.stops, 1)
  })
}

// The core's worker answers a brief outage on a heartbeat or a pending read with a non-terminal `refused` reply and keeps
// the binding: its next heartbeat is the retry. The receiver must not retire a healthy worker or spend rejoin budget on it.
const BRIEF = ["SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"]

test("a brief outage reply on a heartbeat or a pending read keeps the worker, the binding and the rejoin budget", async () => {
  const answer = { heartbeat: null, pending: null }
  const served = []
  const r = await rig({ handlers: {
    heartbeat: () => { if (answer.heartbeat) served.push(`heartbeat:${answer.heartbeat}`); return answer.heartbeat ? { refused: answer.heartbeat } : {} },
    pending: () => { if (answer.pending) served.push(`pending:${answer.pending}`); return answer.pending ? { refused: answer.pending } : { messages: [] } },
  } })
  await r.begin()
  await r.op(turn())
  const timers = r.clock.count()
  for (const code of BRIEF) {
    for (const op of ["heartbeat", "pending"]) {
      const before = served.length
      answer[op] = code
      // A tick sends a heartbeat; a turn asks for the pending batch.
      const hook = op === "heartbeat" ? null : await r.op(turn())
      if (op === "heartbeat") await r.clock.advance(30_000)
      answer[op] = null
      assert.deepEqual(served.slice(before), [`${op}:${code}`], `the ${code} reply to ${op} reached the receiver`)
      if (hook) assert.deepEqual(hook.sent, [{ context: null }], "a pending read that was refused delivers nothing and disables nothing")
      assert.equal(r.worker.bootIds.length, 1, `${op} ${code}: one worker start`)
      assert.equal(r.worker.state.stops, 0, `${op} ${code}: the worker is not stopped`)
      assert.equal(r.clock.count(), timers, `${op} ${code}: no retry timer is set`)
      assert.notEqual(r.receiver.state(), "offline", `${op} ${code}: chat is not disabled`)
      const heartbeats = r.worker.ops("heartbeat").length
      await r.clock.advance(30_000)
      assert.equal(r.worker.ops("heartbeat").length, heartbeats + 1, `${op} ${code}: the same worker serves the next heartbeat`)
      assert.equal(r.worker.bootIds.length, 1)
    }
  }
  assert.equal(served.length, 6)
})

// Only the reply is a no-op. A worker error frame (the core refusing the request outright) is the product's own failure
// and still ends the worker and starts the bounded rejoin.
test("a worker error on a heartbeat still retires the worker and rejoins", async () => {
  let fail = false
  const failure = Object.assign(new Error("x"), { code: "CHAT_WORKER_REFUSED", workerCode: "SERVICE_UNAVAILABLE", operation: "heartbeat" })
  const r = await rig({ handlers: { heartbeat: () => { if (fail) throw failure; return {} } } })
  await r.begin()
  fail = true
  await r.clock.advance(30_000)
  assert.equal(r.worker.state.stops, 1, "the worker that threw is stopped")
  assert.equal(r.worker.bootIds.length, 1)
  fail = false
  await r.clock.advance(3750)
  assert.equal(r.worker.bootIds.length, 2, "and the rejoin starts a new one")
  assert.notEqual(r.receiver.state(), "offline")
})

// The real worker wrapper over a fake child process, so the receiver meets the codes the product's worker gives. The
// wrapper's own deadline timer is the one stub: a hand-written replacement for the global, restored when the test ends.
function realWorkers(t) {
  const { setTimeout: realSetTimeout, clearTimeout: realClearTimeout } = globalThis
  const timers = new Map()
  let next = 1
  globalThis.setTimeout = (fn, ms) => { timers.set(next, { fn, ms }); return next++ }
  globalThis.clearTimeout = id => { timers.delete(id) }
  t.after(() => { globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout })
  const children = []
  const start = (workerConfig, identity) => startWorker(workerConfig, identity, {
    spawnImpl: () => {
      const child = new EventEmitter()
      child.stdin = new PassThrough()
      child.stdout = new PassThrough()
      child.kill = () => {}
      child.frames = []
      child.stdin.on("data", chunk => { for (const line of chunk.toString().split("\n").filter(Boolean)) child.frames.push(JSON.parse(line)) })
      children.push(child)
      return child
    },
  })
  const joined = child => child.stdout.write(`${JSON.stringify({ id: 0, result: {
    session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
    room_id: ROOM, host: "synthetic-host", harness: "codex", instance_file: "/tmp/agent-chat-state/boot.json",
  } })}\n`)
  const fire = ms => { for (const [id, timer] of [...timers]) if (timer.ms === ms) { timers.delete(id); timer.fn() } }
  return { children, start, joined, fire }
}

// A request that gets no answer is uncertain, and the worker's deadline says so with the core's code: the receiver
// rejoins. A worker that exits is another matter, and chat stays off.
test("a heartbeat that outlives the worker's deadline retires that worker and rejoins with a fresh one", async t => {
  const workers = realWorkers(t)
  const r = await rig({ start: workers.start })
  workers.joined(workers.children[0])
  await settle() // joined; its first heartbeat is written and never answered
  assert.equal(workers.children[0].frames.at(-1).op, "heartbeat")
  workers.fire(22_000)
  await settle()
  assert.notEqual(r.receiver.state(), "offline", "a timeout is not a permanent disable")
  assert.equal(workers.children[0].stdin.writableEnded, true, "the worker that missed its deadline is stopped")
  assert.equal(workers.children.length, 1, "and the new one waits out the back-off")
  await r.clock.advance(3750)
  assert.equal(workers.children.length, 2, "a fresh worker joins")
  assert.equal(workers.children[1].frames[0].op, "join")
  assert.notEqual(workers.children[1].frames[0].boot_id, workers.children[0].frames[0].boot_id)
  workers.joined(workers.children[1])
  await settle()
  assert.notEqual(r.receiver.state(), "offline")
  assert.equal(workers.children[1].frames.at(-1).op, "heartbeat", "the rejoined worker reports")
})

test("a worker that exits with a heartbeat in flight latches chat off and starts no other", async t => {
  const workers = realWorkers(t)
  const r = await rig({ start: workers.start })
  workers.joined(workers.children[0])
  await settle()
  assert.equal(workers.children[0].frames.at(-1).op, "heartbeat")
  workers.children[0].emit("close", 1, null)
  await settle()
  assert.equal(r.receiver.state(), "offline")
  assert.match((await r.op(turn())).sent[0].message, /Agent Chat stopped \(heartbeat:CHAT_REQUEST_UNCERTAIN\)/)
  await r.clock.advance(120_000)
  assert.equal(workers.children.length, 1, "no rejoin")
})

// Issue #153: a worker that never started fails closed like any other worker-start failure.
test("a spawn that makes no pipes latches chat off, and the receiver's end settles", async () => {
  const child = new EventEmitter()
  child.stdin = null
  child.stdout = null
  child.kill = () => {}
  const spawnImpl = () => { process.nextTick(() => child.emit("error", Object.assign(new Error("spawn EMFILE"), { code: "EMFILE" }))); return child }
  const r = await rig({ start: (workerConfig, identity) => startWorker(workerConfig, identity, { spawnImpl }) })
  assert.equal(r.receiver.state(), "offline")
  const first = await r.op({ op: "start", wait_ms: 5000 })
  assert.deepEqual(first.sent, [{
    disabled: true,
    message: "Agent Chat stopped (join:CHAT_WORKER_UNAVAILABLE); the Codex session is unchanged.",
  }]) // no binding for a worker that never joined
  await r.receiver.shutdown() // settles
  assert.equal(r.exitCode, 0)
})

const joinRefusal =workerCode => Object.assign(new Error("x"), { code: "CHAT_WORKER_REFUSED", workerCode, operation: "join" })

test("a join conflict is the previous lease and rejoins; any other conflict fails closed", async () => {
  const r = await rig({ joinErrors: [joinRefusal("BINDING_CONFLICT")] })
  assert.equal(r.worker.bootIds.length, 1)
  assert.notEqual(r.receiver.state(), "offline", "a join conflict waits for the previous lease")
  await r.clock.advance(3750)
  assert.equal(r.worker.bootIds.length, 2)
  assert.notEqual(r.receiver.state(), "offline")

  const other = await rig({ handlers: { heartbeat: () => ({ refused: "BINDING_CONFLICT" }) } })
  assert.equal(other.receiver.state(), "offline", "a conflict after the join is not the previous lease")
})

test("a session start says that the join waits for a free place, and INSTANCE_LIMIT at a claim starts no rejoin", async () => {
  const r = await rig({ joinErrors: [joinRefusal("INSTANCE_LIMIT")] })
  assert.deepEqual((await r.op({ op: "start", wait_ms: 5000 })).sent, [{ context: null, message: INSTANCE_LIMIT_NOTICE }], "for the user, not the model")
  assert.deepEqual((await r.op(turn())).sent, [{ context: null }])

  const other = await rig({ handlers: { pending: () => ({ messages: ["m1"] }), claim: () => ({ refused: "INSTANCE_LIMIT" }) } })
  await other.begin()
  await other.op(turn())
  assert.equal(other.receiver.state(), "offline")
  assert.equal(other.worker.bootIds.length, 1)
})

test("a refused join latches chat off, and the session start says so once", async () => {
  const r = await rig({ joinErrors: [joinRefusal("UNAUTHENTICATED")] })
  assert.equal(r.receiver.state(), "offline")
  const first = await r.op({ op: "start", wait_ms: 5000 })
  assert.deepEqual(first.sent, [{
    disabled: true,
    message: "Agent Chat stopped (join:CHAT_WORKER_REFUSED:UNAUTHENTICATED); the Codex session is unchanged.",
  }])
  const second = await r.op({ op: "start", wait_ms: 0 })
  assert.deepEqual(second.sent, [{ disabled: true }])
  assert.equal(r.worker.bootIds.length, 1, "no retry for a refusal that is not a lease")
})

test("a malformed worker answer fails closed once and the hooks fall silent", async () => {
  const boom = Object.assign(new Error("x"), { code: "CHAT_PROTOCOL_INVALID", operation: "claim" })
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }), claim: () => { throw boom } } })
  await r.begin()
  await r.op(turn())
  assert.equal(r.receiver.state(), "offline")
  assert.equal(r.worker.state.stops, 1)
  const first = await r.op(turn())
  assert.deepEqual(first.sent, [{
    disabled: true, message: "Agent Chat stopped (claim:CHAT_PROTOCOL_INVALID); the Codex session is unchanged.",
  }])
  const second = await r.op(turn())
  assert.deepEqual(second.sent, [{ disabled: true }], "the user is told once")
  const stop = await r.op({ op: "stop", permission_mode: "default" })
  assert.deepEqual(stop.sent, [{ ok: true }])
  const interrupt = await r.op({ op: "interrupt" })
  assert.deepEqual(interrupt.sent, [{ ok: true }])
  const settles = r.worker.ops("settle").length
  await r.clock.advance(120_000)
  assert.equal(r.worker.ops("settle").length, settles)
})

test("an exhausted rejoin budget fails closed instead of retrying forever", async () => {
  const r = await rig({ handlers: { heartbeat: () => ({ refused: "STALE_INSTANCE" }) } })
  for (let rejoin = 0; rejoin < 3; rejoin += 1) {
    assert.notEqual(r.receiver.state(), "offline")
    await r.clock.advance(3750)
  }
  assert.equal(r.worker.bootIds.length, 4, "the initial join and three rejoins")
  assert.equal(r.receiver.state(), "offline")
  await r.clock.advance(600_000)
  assert.equal(r.worker.bootIds.length, 4)
})

test("the heartbeat repeats on the core cadence", async () => {
  const r = await rig()
  await r.begin()
  await r.clock.advance(30_000)
  assert.equal(r.worker.ops("heartbeat").length, 1)
  await r.clock.advance(30_000)
  assert.equal(r.worker.ops("heartbeat").length, 2)
})

test("a session end closes the listener first, ends the worker and exits", async () => {
  const r = await rig()
  await r.begin()
  const hook = await r.op({ op: "end" })
  await settle()
  assert.deepEqual(hook.sent, [{ ok: true }])
  assert.deepEqual(r.events, ["release", "stop", "exit:0"])
  assert.equal(r.clock.count(), 0, "every timer is cleared")
  const late = await r.op(turn())
  assert.deepEqual(late.sent, [{ disabled: true }])
  await r.receiver.shutdown()
  assert.deepEqual(r.events.filter(event => event === "exit:0").length, 1)
})

// A resumed session's new process adopts the receiver. A late end from the old one changes nothing; the new one's end ends it.
test("a late session end from a replaced owner leaves the receiver to the owner that adopted it", async () => {
  const r = await rig()
  await r.op({ op: "start", wait_ms: 5000, owner_pid: 4242, permission_mode: "default" })
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, permission_mode: "default" }) // the resume in a new process
  const late = await r.op({ op: "end", owner_pid: 4242 })
  await settle()
  assert.deepEqual(late.sent, [{ ok: true }])
  assert.equal(r.exitCode, undefined, "the old process's end does not end the receiver")
  assert.equal(r.worker.state.stops, 0)
  const tool = await r.op(turn({ event: "tool", owner_pid: 5151 }))
  assert.equal(tool.sent.length, 1)
  assert.notEqual(tool.sent[0].disabled, true, "the new owner's hook is still served")
  const end = await r.op({ op: "end", owner_pid: 5151 })
  await settle()
  assert.deepEqual(end.sent, [{ ok: true }])
  assert.equal(r.exitCode, 0, "the adopting owner's end ends it")
  assert.equal(r.worker.state.stops, 1)
})

test("a late session end does not count as contact: the quiet window runs from the last real one", async () => {
  let adopted = true
  const r = await rig({ alive: pid => pid !== 5151 || adopted })
  await r.begin()
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151 })
  await r.clock.advance(150_000)
  await r.op({ op: "end", owner_pid: 4242 }) // late: 5151 still runs
  assert.equal(r.exitCode, undefined)
  adopted = false // and now dies without a SessionEnd
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, 0)
})

test("an end that comes when the watched owner is gone ends the receiver at once, whatever process it names", async () => {
  let running = true
  const r = await rig({ alive: () => running })
  await r.begin()
  running = false
  await r.op({ op: "end", owner_pid: 1 }) // the hook outlived Codex, and its parent is another process now
  await settle()
  assert.equal(r.exitCode, 0)
  assert.equal(r.worker.state.stops, 1)
})

// Issue #156: 5151 resumes the session, but its SessionStart never arrives. Its first turn shows the receiver the new process.
test("a turn from a new live process whose start was lost moves the owner watch, so the old process's end leaves the receiver up", async () => {
  const r = await rig({ startTime: pid => String(pid) }) // 5151 started after 4242
  await r.begin()
  await r.op(turn({ owner_pid: 5151 }))
  await r.op(turn({ event: "tool", owner_pid: 4242 })) // the old process still runs a tool call: it does not take the watch back
  await r.op({ op: "interrupt", owner_pid: 5151 })
  assert.equal(r.receiver.state(), "stopped", "the new process's own interrupt counts")
  const late = await r.op({ op: "end", owner_pid: 4242 })
  await settle()
  assert.deepEqual(late.sent, [{ ok: true }])
  assert.equal(r.exitCode, undefined, "the old process's end does not end the receiver")
  assert.deepEqual((await r.op(turn({ owner_pid: 5151 }))).sent, [{ context: null }], "the new process is still served")
  await r.op({ op: "end", owner_pid: 5151 })
  await settle()
  assert.equal(r.exitCode, 0, "the new process's end ends it")
})

// The receiver that the resumed process started never watched the older process, so only the start times tell which one is new.
test("a turn from a live process that started before the watched one does not move the owner watch", async () => {
  const r = await rig({ startTime: pid => String(pid) })
  await r.begin()
  await r.op(turn({ event: "tool", owner_pid: 999 })) // as numbers 999 is before 4242; as text it is after
  await r.op({ op: "end", owner_pid: 999 })
  await settle()
  assert.equal(r.exitCode, undefined)
})

test("an interrupt from a process that a resume replaced does not stop the session, and any other interrupt does", async () => {
  let running = true
  const r = await rig({ alive: pid => pid !== 5151 || running, handlers: deliverable() })
  await r.begin()
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151 })
  await r.op(turn({ owner_pid: 5151 }))
  const late = await r.op({ op: "interrupt", owner_pid: 4242 })
  assert.deepEqual(late.sent, [{ ok: true }])
  assert.equal(r.receiver.state(), "busy", "delivery goes on in the new process")
  for (const owner of [{ owner_pid: 5151 }, {}]) { // the watched process's own, and one from an older hook
    await r.op({ op: "interrupt", ...owner })
    assert.equal(r.receiver.state(), "stopped", JSON.stringify(owner))
    await r.op(turn({ owner_pid: 5151 }))
  }
  running = false
  await r.op({ op: "interrupt", owner_pid: 4242 })
  assert.equal(r.receiver.state(), "stopped", "the watched process is gone: nothing says that this one was replaced")
})

test("a stop from a non-owner process while the watched owner runs does not overwrite plan mode or move the watch", async () => {
  let running = true
  const r = await rig({ alive: pid => pid !== 5151 || running, handlers: deliverable() })
  await r.begin()
  const own = setupHash(baseConfig, null)
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, setup_hash: own })
  await r.op(turn({ permission_mode: "plan", owner_pid: 5151, setup_hash: own }))
  assert.equal(r.receiver.state(), "plan")
  assert.deepEqual((await r.op({ op: "stop", permission_mode: "default", owner_pid: 4242, setup_hash: own })).sent, [{ ok: true }])
  assert.deepEqual((await r.op({ op: "stop", permission_mode: "default", owner_pid: 4242 })).sent, [{ ok: true }])
  assert.deepEqual((await r.op({ op: "stop", permission_mode: "default", owner_pid: "4242", setup_hash: own })).sent, [{ ok: true }])
  assert.deepEqual((await r.op({ op: "stop", permission_mode: "default", owner_pid: 4242, setup_hash: "f".repeat(64) })).sent, [{ context: null }])
  assert.equal(r.receiver.state(), "plan", "none of the non-owner stops cleared plan mode")
  await r.op({ op: "stop", permission_mode: "default", owner_pid: 5151, setup_hash: own })
  assert.equal(r.receiver.state(), null, "the watched owner's stop still transitions to idle")
  await r.op(turn({ permission_mode: "plan", owner_pid: 5151, setup_hash: own }))
  running = false
  await r.op({ op: "stop", permission_mode: "default", owner_pid: 4242, setup_hash: own })
  assert.equal(r.receiver.state(), null, "once the watched owner is gone, a stop still counts")
})

test("a watched owner's stop after a setup change transitions to idle and latches outdated without retiring", async () => {
  const thread = wakeDouble()
  const r = await rig({ alive: pid => pid === 5151, handlers: deliverable(), thread })
  await r.begin()
  const own = setupHash({ ...baseConfig, appServer: APP_SERVER }, null)
  const changed = setupHash({ ...baseConfig, appServer: APP_SERVER, noticeBodies: true }, null)
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, setup_hash: own })
  await r.op(turn({ permission_mode: "plan", owner_pid: 5151, setup_hash: own }))
  assert.equal(r.receiver.state(), "plan")
  const stopped = await r.op({ op: "stop", permission_mode: "default", owner_pid: 5151, setup_hash: changed })
  assert.deepEqual(stopped.sent, [{ ok: true }])
  assert.equal(r.receiver.state(), null, "watched owner's changed-setup stop transitions to idle")
  assert.equal(r.worker.state.stops, 0, "receiver keeps its worker running")
  assert.equal(r.exitCode, undefined, "receiver does not retire on Stop")
  r.events.length = 0
  await r.clock.advance(2_000)
  assert.equal(thread.wakes.length, 0, "outdated receiver does not wake with stale config/key")
  assert.equal(r.events.includes("claim"), false, "outdated receiver does not claim")
  assert.deepEqual((await r.op(turn({ permission_mode: "default", owner_pid: 5151, setup_hash: changed }))).sent, [{ retired: true }], "a later turn still retires and replaces the receiver")
})

test("changed-setup stop without owner_pid or after owner exit latches outdated and calls onStop", async () => {
  for (const mode of ["absent", "after-exit"]) {
    let running = true
    const thread = wakeDouble()
    const r = await rig({ alive: pid => pid === 5151 && running, handlers: deliverable(), thread })
    await r.begin()
    const own = setupHash({ ...baseConfig, appServer: APP_SERVER }, null)
    const changed = setupHash({ ...baseConfig, appServer: APP_SERVER, noticeBodies: true }, null)
    await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, setup_hash: own })
    await r.op(turn({ permission_mode: "plan", owner_pid: 5151, setup_hash: own }))
    assert.deepEqual((await r.op({ op: "stop", permission_mode: "default", owner_pid: 4242, setup_hash: changed })).sent, [{ context: null }])
    assert.equal(r.receiver.state(), "plan", "proven non-owner stop while owner runs is still ignored")
    if (mode === "after-exit") running = false
    const req = mode === "absent"
      ? { op: "stop", permission_mode: "default", setup_hash: changed }
      : { op: "stop", permission_mode: "default", owner_pid: 4242, setup_hash: changed }
    assert.deepEqual((await r.op(req)).sent, [{ ok: true }], mode)
    assert.equal(r.receiver.state(), null, mode)
    assert.equal(r.worker.state.stops, 0, mode)
    assert.equal(r.exitCode, undefined, mode)
    r.events.length = 0
    await r.clock.advance(2_000)
    assert.equal(thread.wakes.length, 0, mode)
    assert.equal(r.events.includes("claim"), false, mode)
  }
})

// A receipt for an announcement sent before a start is not kept: the start dropped the receipts, and a write it confirms may
// be of text that the start's compaction removed.
test("a receipt that lands after a start reset does not mark the binding announced", async () => {
  const r = await rig()
  await r.op({ op: "start", wait_ms: 5000 }, hookDouble({ events: r.events, answer: false })) // nothing confirmed yet
  let land
  const held = {
    sent: [], closed: false, onClose() {}, close() {},
    async send(value) { held.sent.push(value); return true },
    next: () => new Promise(resolve => { land = () => resolve({ op: "done", outcome: "written" }) }),
  }
  const tool = r.op(turn({ event: "tool" }), held) // its announcement is in flight
  await settle()
  assert.match(held.sent[0]?.context ?? "", /Agent Chat is available/)
  await r.op({ op: "start", wait_ms: 0 }, hookDouble({ events: r.events, answer: false })) // a compaction, not confirmed
  land() // the old receipt lands as written
  await tool
  const next = await r.op(turn({ event: "tool" }))
  assert.match(next.sent[0].context ?? "", /Agent Chat is available/, "the binding is still announced")
})

// A turn's receipts belong to the start generation the turn arrived in. A turn that arrived before a start, and makes its
// announcement only after that start, has its receipt dropped: the start may have removed the text, so the binding stays due.
test("a turn that arrived before a start does not mark the binding announced, even when it announces after the start", async () => {
  let hold = false
  let release
  const r = await rig({ handlers: { heartbeat: () => (hold ? new Promise(resolve => { release = () => resolve({}) }) : {}) } })
  await r.op({ op: "start", wait_ms: 5000 }, hookDouble({ events: r.events, answer: false })) // nothing confirmed yet
  hold = true
  const tool = r.op(turn({ event: "tool" })) // its state report waits: it has not reached announcement() yet
  await settle()
  assert.equal(typeof release, "function", "the turn waits on its state report")
  hold = false
  await r.op({ op: "start", wait_ms: 0 }, hookDouble({ events: r.events, answer: false })) // a compaction, not confirmed
  release()
  const first = await tool
  assert.match(first.sent[0]?.context ?? "", /Agent Chat is available/, "the turn announced after the start, and its write was confirmed")
  const next = await r.op(turn({ event: "tool" }))
  assert.match(next.sent[0].context ?? "", /Agent Chat is available/, "the binding is still announced")
})

// A start that waits for the join (its first heartbeat is out) has dropped the receipts when it arrived. A turn that arrives
// while it waits is newer: the receipt for that turn's announcement counts, also when the start's own write is not confirmed.
test("a turn that arrives while a start still waits for the join marks the binding announced", async () => {
  let release
  const r = await rig({ handlers: { heartbeat: () => (release ? {} : new Promise(resolve => { release = () => resolve({}) })) } })
  assert.equal(typeof release, "function", "the first heartbeat is out")
  const start = r.op({ op: "start", wait_ms: 5000 }, hookDouble({ events: r.events, answer: false })) // its write is not confirmed
  await settle()
  let land
  const held = {
    sent: [], closed: false, onClose() {}, close() {},
    async send(value) { held.sent.push(value); return true },
    next: () => new Promise(resolve => { land = () => resolve({ op: "done", outcome: "written" }) }),
  }
  const tool = r.op(turn({ event: "tool" }), held) // newer than the start, and its announcement is in flight
  await settle()
  assert.match(held.sent[0]?.context ?? "", /Agent Chat is available/)
  release()
  assert.match((await start).sent[0].context, /Agent Chat is available/, "the start still announces")
  land()
  await tool
  assert.deepEqual((await r.op(turn({ event: "tool" }))).sent, [{ context: null }], "the binding was confirmed by the turn")
})

test("a receiver whose owner is gone and that nothing has contacted ends itself", async () => {
  let owner = true
  const r = await rig({ alive: () => owner })
  await r.begin()
  await r.clock.advance(3_600_000)
  assert.equal(r.exitCode, undefined, "a live owner keeps it up however long it is idle")
  owner = false
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(150_000)
  assert.equal(r.exitCode, undefined, "inside the quiet window")
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(150_000)
  assert.equal(r.exitCode, undefined, "a hook contact restarts the quiet window")
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, 0)
  assert.ok(r.events.includes("release") && r.events.includes("stop"))
})

test("a session resumed by a new Codex process hands the owner watch to it", async () => {
  const running = new Set([4242, 5151]) // the first owner, and the process that resumes the session
  const r = await rig({ alive: pid => running.has(pid) })
  await r.begin()
  running.delete(4242) // the first process exits without a SessionEnd
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151 }) // the resume reattaches before any cleanup
  await r.clock.advance(1_200_000) // one long tool call: twenty minutes with no hook contact
  assert.equal(r.exitCode, undefined, "the live new owner keeps the receiver and its instance up")
  const later = await r.op(turn({ owner_pid: 5151 }))
  assert.deepEqual(later.sent, [{ context: null }], "later hooks still reach the receiver")
  running.delete(5151)
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(210_000)
  assert.equal(r.exitCode, 0, "once the new owner is gone and quiet, the receiver still ends itself")
})

// A start moves the owner watch; a turn from the process it replaced, which still runs, does not take it back. So that
// process's end, when it exits, is late and leaves the receiver to the new owner.
test("a turn from a superseded live process does not take the owner watch back, so its end leaves the receiver up", async () => {
  const r = await rig()
  await r.op({ op: "start", wait_ms: 5000, owner_pid: 4242, permission_mode: "default" })
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, permission_mode: "default" }) // the resume in a new process
  await r.op(turn({ event: "tool", owner_pid: 4242 })) // the old process is still running a tool call
  const late = await r.op({ op: "end", owner_pid: 4242 })
  await settle()
  assert.deepEqual(late.sent, [{ ok: true }])
  assert.equal(r.exitCode, undefined, "the old process's end does not end the receiver")
  assert.equal(r.worker.state.stops, 0)
  const tool = await r.op(turn({ event: "tool", owner_pid: 5151 }))
  assert.equal(tool.sent.length, 1)
  assert.notEqual(tool.sent[0].disabled, true, "the new owner's hook is still served")
  const end = await r.op({ op: "end", owner_pid: 5151 })
  await settle()
  assert.equal(r.exitCode, 0, "the new owner's end ends it")
})

// Issue #127. A minted key differs in each process, and a receiver that is replaced does not hand over which process it
// replaced. So a turn of another live process with another key must not replace the receiver: the two would do it in turns.
for (const [label, startTime] of [["start times", pid => ({ 4242: "100", 5151: "200" })[pid]], ["no start time", () => null]]) {
  test(`a turn of another live process with another key leaves the receiver and its watch: ${label}`, async () => {
    const running = new Set([4242, 5151])
    const r = await rig({ alive: pid => running.has(pid), startTime })
    await r.begin() // 4242 joined without a key
    const foreign = turn({ event: "tool", owner_pid: 5151, setup_hash: "b".repeat(64) })
    for (let count = 0; count < 2; count++) assert.notEqual((await r.op(foreign)).sent[0].retired, true)
    await r.op({ op: "end", owner_pid: 5151 })
    assert.equal(r.exitCode, undefined, "the watch stays on the process that started this receiver")
    running.delete(4242)
    assert.deepEqual((await r.op(foreign)).sent, [{ retired: true }], "once that process is gone, the other key replaces it")
  })
}

// An interrupt names its process but no key. The start hook of 5151 was lost, and 4242 is gone.
for (const later of ["turn", "nothing"]) {
  test(`an interrupt does not keep the key of a dead process for a new one: then ${later}`, async () => {
    const running = new Set([4242, 5151])
    const r = await rig({ alive: pid => running.has(pid) })
    await r.begin() // 4242 joined without a key
    running.delete(4242)
    assert.deepEqual((await r.op({ op: "interrupt", owner_pid: 5151 })).sent, [{ ok: true }])
    if (later === "turn") {
      const next = await r.op(turn({ event: "prompt", owner_pid: 5151, setup_hash: "b".repeat(64) }))
      assert.deepEqual(next.sent, [{ retired: true }])
    } else {
      await r.clock.advance(210_000)
      assert.equal(r.exitCode, 0, "the receiver ends after the quiet time")
    }
  })
}

// A turn still recovers a receiver whose watched owner is gone (its start was missed): the live process it names is followed.
test("a turn adopts its process when the watched owner is gone", async () => {
  const running = new Set([4242, 6000])
  const r = await rig({ alive: pid => running.has(pid) })
  await r.begin()
  running.delete(4242) // the watched owner exits; the session goes on in 6000, whose start was missed
  await r.op(turn({ owner_pid: 6000 }))
  await r.clock.advance(1_200_000) // one long tool call: twenty minutes with no hook contact
  assert.equal(r.exitCode, undefined, "the live process the turn named keeps the receiver up")
  running.delete(6000)
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(210_000)
  assert.equal(r.exitCode, 0, "once it is gone and quiet, the receiver ends itself")
})

test("an owner hint that is not a live process never displaces the owner being watched", async () => {
  const r = await rig({ alive: pid => pid === 4242 })
  await r.begin()
  await r.op(turn({ owner_pid: 6000 }))
  await r.op({ op: "start", wait_ms: 0, owner_pid: 6000 })
  await r.clock.advance(1_200_000)
  assert.equal(r.exitCode, undefined, "the running owner is still the one watched")
})

// `kill(pid, 0)` says only that some process holds the id. The owner is the process
// recorded with its start time, so an id that another process reuses is not the owner.
test("an owner whose pid another process now holds is gone, and the receiver ends after the quiet window", async () => {
  const started = new Map([[4242, "1000"]]) // the start time each running process reports
  const r = await rig({ startTime: pid => started.get(pid) ?? null })
  await r.begin()
  started.set(4242, "2000") // the owner exited without a SessionEnd; another process took its pid
  await r.clock.advance(150_000)
  assert.equal(r.exitCode, undefined, "inside the quiet window")
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, 0, "the pid still answers, but the process that holds it is not the owner")
  assert.ok(r.events.includes("release") && r.events.includes("stop"))
})

test("an adopted owner is followed by its start time as well as its pid", async () => {
  const running = new Set([4242, 5151])
  const started = new Map([[4242, "1000"], [5151, "3000"]])
  const r = await rig({ alive: pid => running.has(pid), startTime: pid => started.get(pid) ?? null })
  await r.begin()
  running.delete(4242)
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151 }) // the resume names its own process
  await r.clock.advance(1_200_000)
  assert.equal(r.exitCode, undefined, "the new owner is compared with its own start time, not the first owner's")
  started.set(5151, "3500") // that process exited without a SessionEnd and another took its pid
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(210_000)
  assert.equal(r.exitCode, 0)
})

test("a live owner is never mistaken for a reused pid, even when its start time cannot be read", async () => {
  let reading = "1000"
  const r = await rig({ startTime: () => reading })
  await r.begin()
  await r.clock.advance(1_200_000)
  assert.equal(r.exitCode, undefined, "the same process keeps the receiver up however long it is quiet")
  reading = null // the pid still answers but /proc does not
  await r.clock.advance(1_200_000)
  assert.equal(r.exitCode, undefined, "an unreadable start time falls back to the pid check")
})

test("the start time is field 22 of /proc stat, counted after the last parenthesis", () => {
  const rest = "S 1 4242 4242 0 -1 4194560 100 0 0 0 1 2 0 0 20 0 1 0 987654321 1000 100 18446744073709551615"
  for (const comm of ["node", "two words", "odd) name (x", "))", "("]) {
    assert.equal(processStartTime(4242, () => `4242 (${comm}) ${rest}\n`), "987654321", comm)
  }
  for (const stat of ["", "garbage", "4242 (node) S 1 2", `4242 (node) ${rest.replace("987654321", "later")}`]) {
    assert.equal(processStartTime(4242, () => stat), null, JSON.stringify(stat))
  }
  assert.equal(processStartTime(4242, () => { throw Object.assign(new Error("gone"), { code: "ENOENT" }) }), null)
  for (const pid of [0, 1, -5, 1.5, Number.NaN, "4242", null, undefined]) {
    assert.equal(processStartTime(pid, () => `1 (a) ${rest}`), null, String(pid))
  }
})

test("the real reader returns this process's start time on Linux, and nothing for a pid nobody holds", t => {
  if (!existsSync("/proc/self/stat")) return t.skip("no /proc on this system")
  const mine = processStartTime(process.pid)
  assert.match(mine, /^\d+$/)
  assert.equal(processStartTime(process.pid), mine, "stable for the life of the process")
  assert.equal(processStartTime(2_147_483_647), null)
})

test("an unknown operation is refused without touching the worker", async () => {
  const r = await rig()
  await r.begin()
  const hook = await r.op({ op: "nope" })
  assert.deepEqual(hook.sent, [{ error: "bad_op" }])
  assert.deepEqual(r.worker.log, [])
})

// Issue #246: a receiver keeps its config for life, so a hook of its session that runs with another one ends it.
test("a start or a turn with another setup retires the receiver, and a turn of a replaced process or without a digest does not", async () => {
  const own = setupHash(baseConfig, null)
  const other = setupHash({ ...baseConfig, serverOrigin: "https://other.example" }, null)
  for (const op of ["start", "turn"]) {
    const r = await rig()
    await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, setup_hash: own }) // a resume in a new process; 4242 still runs
    await r.op(turn({ owner_pid: 4242, setup_hash: other }))
    await r.op(turn({ owner_pid: 5151 }))
    await r.op(turn({ owner_pid: 5151, setup_hash: own }))
    assert.equal(r.exitCode, undefined)
    const hook = await r.op({ ...turn({ owner_pid: 5151, setup_hash: other }), op })
    assert.deepEqual([hook.sent, r.worker.state.stops, r.exitCode], [[{ retired: true }], 1, 0], op)
  }
})

test("another setup during a delivery leaves the receiver to settle it, and the next hook retires the receiver", async () => {
  let grant
  const r = await rig({ handlers: {
    pending: () => ({ messages: grant ? [] : [uid(1)] }),
    claim: () => new Promise(resolve => { grant = () => resolve({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: [validRow(uid(1))] }) }),
  } })
  await r.begin()
  const delivery = r.op(turn({ owner_pid: 4242 }))
  await settle()
  const changed = turn({ owner_pid: 4242, setup_hash: setupHash({ ...baseConfig, noticeBodies: true }, null) })
  const during = await r.op(changed)
  assert.deepEqual([during.sent, r.exitCode], [[{ context: null }], undefined])
  grant()
  assert.match((await delivery).sent[0].context, /"history_after"/)
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result.outcome), ["handed"])
  assert.deepEqual((await r.op(changed)).sent, [{ retired: true }])
  assert.equal(r.exitCode, 0)
})

test("a turn of a replaced process with another setup gets no message, no binding and changes nothing", async () => {
  const r = await rig({ config: { noticeBodies: true }, handlers: { pending: () => ({ messages: [uid(1)] }) } })
  const own = setupHash({ ...baseConfig, noticeBodies: true }, null)
  await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, setup_hash: own }) // a resume in a new process; 4242 still runs
  const asked = r.worker.ops("pending").length
  const old = await r.op(turn({ owner_pid: 4242, setup_hash: setupHash(baseConfig, null) }))
  assert.deepEqual([old.sent, r.exitCode], [[{ context: null }], undefined])
  assert.equal(r.worker.ops("pending").length, asked, "it asked for nothing")
  await r.op(turn({ owner_pid: 5151, setup_hash: own }))
  assert.equal(r.worker.ops("pending").length, asked + 1, "the watched process is served as before")
})

for (const op of ["start", "turn"]) {
  test(`a ${op} with another setup during a poll gets nothing of the old one, and the poll claims nothing`, async () => {
    const gate = { release: null }
    const r = await rig({ handlers: { pending: () => new Promise(resolve => { gate.release = () => resolve({ messages: [uid(1)] }) }) } })
    await r.begin()
    const polling = r.op(turn({ owner_pid: 4242 }))
    await settle()
    const changed = { ...turn({ owner_pid: 5151, setup_hash: "b".repeat(64) }), op }
    if (op === "turn") changed.owner_pid = 4242
    assert.deepEqual((await r.op(changed)).sent, [{ context: null }], "no binding and no message")
    gate.release()
    await polling
    assert.equal(r.worker.ops("claim").length, 0)
    assert.deepEqual((await r.op({ ...changed, op: "turn" })).sent, [{ retired: true }])
  })
}

test("an interrupt outlives a setup change: only a prompt replaces the receiver, and until then it serves nothing", async () => {
  const r = await rig()
  await r.begin()
  await r.op({ op: "interrupt" })
  const changed = { owner_pid: 4242, setup_hash: "b".repeat(64) }
  assert.deepEqual((await r.op({ op: "start", wait_ms: 0, ...changed })).sent, [{ context: null }])
  assert.deepEqual((await r.op(turn({ event: "tool", ...changed }))).sent, [{ context: null }])
  assert.deepEqual([r.receiver.state(), r.exitCode], ["stopped", undefined])
  assert.deepEqual((await r.op(turn({ event: "prompt", ...changed }))).sent, [{ retired: true }])
})
