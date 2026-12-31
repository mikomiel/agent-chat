// Issue #371: a session with no native activity for `idleReleaseSeconds` gives its live place back. The check is a step of the
// 30 s heartbeat tick, after its app-server read.
import test from "node:test"
import assert from "node:assert/strict"
import { uid, settle, rig, turn, wakeDouble, deliverable, idleSession, reading } from "./receiver-doubles.js"

const config = { idleReleaseSeconds: 600 }

test("an idle session ends its instance at the limit, and heartbeats, reads and wake polls do not extend the time", async () => {
  const r = await rig({ config, thread: wakeDouble() })
  await idleSession(r)
  await r.clock.advance(570_000)
  assert.ok(r.worker.ops("heartbeat").length > 0 && r.worker.ops("pending").length > 0)
  assert.equal(r.exitCode, undefined)
  await r.clock.advance(30_000)
  assert.deepEqual(r.events.slice(-3), ["release", "stop", "exit:0"])
  assert.equal(r.clock.count(), 0, "no rejoin timer")
  assert.equal(r.worker.bootIds.length, 1)
})

test("a session is released after 12 hours by default, and never with 0", async () => {
  for (const [own, exitCode] of [[{}, 0], [{ idleReleaseSeconds: 0 }, undefined]]) {
    let later = 0
    const r = await rig({ config: own, skew: () => later })
    later = 43_140_000
    await r.clock.advance(30_000)
    assert.equal(r.exitCode, undefined)
    await r.clock.advance(30_000)
    assert.equal(r.exitCode, exitCode)
  }
})

// The turn case is also the failed one: a turn that ends in an error runs no hook, so without a control socket a turn with no hook
// event for the whole time is inactive.
test("a start, a turn, a stop and an interrupt each restart the idle time, and a turn that sends no more events is released", async () => {
  for (const request of [{ op: "start", wait_ms: 0 }, turn({ event: "tool" }), { op: "stop", permission_mode: "default" }, { op: "interrupt" }]) {
    const r = await rig({ config })
    await r.op(turn())
    await r.clock.advance(570_000)
    await r.op(request)
    await r.clock.advance(570_000)
    assert.equal(r.exitCode, undefined, request.op)
    await r.clock.advance(30_000)
    assert.equal(r.exitCode, 0, request.op)
  }
})

test("a wake that was handed over restarts the idle time, because it starts a turn", async () => {
  let queued = []
  const thread = wakeDouble()
  const r = await rig({ config, thread, handlers: deliverable({ pending: () => ({ messages: queued }) }) })
  await idleSession(r)
  await r.clock.advance(570_000)
  queued = [uid(1)]
  await r.clock.advance(10_000)
  assert.equal(thread.adds.length, 1)
  await r.clock.advance(560_000)
  assert.equal(r.exitCode, undefined)
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, 0)
})

test("a thread that the app-server reads as busy is not released, whatever the last hook said", async () => {
  for (const last of [turn(), { op: "stop", permission_mode: "default" }]) {
    let answer = reading("busy", { status: "busy" })
    const r = await rig({ config, thread: wakeDouble({ observation: () => answer }) })
    await r.op(last)
    await r.clock.advance(1_200_000)
    assert.equal(r.exitCode, undefined, last.op)
    answer = reading("unknown", { status: "unknown" }) // the newest turn failed
    await r.clock.advance(30_000)
    assert.equal(r.exitCode, 0, last.op)
  }
})

// The server settles a claim of an ended instance as uncertain and never offers that batch again.
test("an open claim blocks the release until it is settled", async () => {
  for (const held of ["claim", "settle"]) {
    let answer
    const grant = deliverable().claim
    const r = await rig({ config, handlers: deliverable({
      [held]: fields => new Promise(resolve => { answer = () => resolve(held === "claim" ? grant(fields) : {}) }),
    }) })
    await r.begin()
    const delivery = r.op(turn())
    await r.clock.advance(660_000)
    assert.equal(r.exitCode, undefined, held)
    answer()
    await delivery
    await settle()
    assert.equal(r.worker.ops("settle").length, 1, held)
    assert.equal(r.exitCode, undefined, held)
    await r.clock.advance(30_000)
    assert.equal(r.exitCode, 0, held)
  }
})

test("a session whose chat is latched off is not released: a new receiver would forget the latch", async () => {
  const refusal = Object.assign(new Error("UNAUTHENTICATED"), { code: "CHAT_WORKER_FAILED", workerCode: "UNAUTHENTICATED", operation: "join" })
  const r = await rig({ config, joinErrors: [refusal] })
  await r.clock.advance(1_200_000)
  assert.equal(r.exitCode, undefined)
  assert.match((await r.op(turn())).sent[0].message, /^SessionYard stopped/)
})

// The new receiver holds no latch. Without a control socket only a running turn is delivered to; with one, the read shows the
// interrupted newest turn.
test("a session start after the release of an interrupted session delivers nothing before a prompt", async () => {
  const interrupted = reading("stopped", { stopped: true })
  for (const thread of [undefined, wakeDouble({ observation: () => interrupted })]) {
    const released = await rig({ config, thread })
    await released.op(turn())
    await released.op({ op: "interrupt" })
    await released.clock.advance(600_000)
    assert.equal(released.exitCode, 0)
    const next = await rig({ config, thread, handlers: deliverable() })
    await next.op({ op: "start", wait_ms: 5000 })
    await next.clock.advance(120_000)
    assert.equal(next.worker.ops("claim").length, 0)
    await next.op(turn())
    assert.equal(next.worker.ops("claim").length, 1, "a prompt delivers again")
  }
})
