import test from "node:test"
import assert from "node:assert/strict"
import { createReceiver } from "../lib/receiver.js"
import { setupHash } from "../lib/ipc.js"
import { CHAT_PREFIX, MAX_OUTPUT_BYTES } from "../lib/channel.js"

const ROOM = "33333333-3333-4333-8333-333333333333"
const baseConfig = { python: "/usr/bin/python3", directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example", hostToken: "synthetic-host-token" }
const row = id => ({
  id, kind: "question", room_id: ROOM, history_after: `cursor-${id}`, body: `body of ${id}`,
  sender_session_id: "peer-1", created_at: "2026-01-01T00:00:00Z",
})
const BINDING = /SessionYard is available to this session/
const settle = async () => { for (let turn = 0; turn < 5; turn += 1) await new Promise(resolve => setImmediate(resolve)) }
const joinRefusal = workerCode => Object.assign(new Error("x"), { code: "CHAT_WORKER_REFUSED", workerCode, operation: "join" })

// A manual scheduler: nothing runs until the test advances the clock.
function scheduler() {
  let clock = 1_000_005
  let next = 1
  const timers = new Map()
  const add = (fn, ms, repeat) => { timers.set(next, { fn, at: clock + ms, ms, repeat }); return next++ }
  const clear = id => { timers.delete(id) }
  return {
    now: () => clock,
    count: () => timers.size,
    impls: {
      setTimeoutImpl: (fn, ms) => add(fn, ms, false), clearTimeoutImpl: clear,
      setIntervalImpl: (fn, ms) => add(fn, ms, true), clearIntervalImpl: clear,
    },
    async advance(ms) {
      const end = clock + ms
      for (;;) {
        const [id, timer] = [...timers].filter(([, entry]) => entry.at <= end).sort((a, b) => a[1].at - b[1].at)[0] ?? []
        if (!timer) break
        clock = timer.at
        if (timer.repeat) timer.at += timer.ms
        else timers.delete(id)
        timer.fn()
        await settle()
      }
      clock = end
    },
  }
}

// The hook end of one connection. A context frame is answered with `receipt`, or not at all when that is null.
function hookDouble(receipt = "written") {
  const sent = []
  return {
    sent, closed: false,
    async send(value) { sent.push(value); return true },
    async next() { return receipt === null ? null : { op: "done", outcome: receipt } },
  }
}

// `handlers` override one worker operation each, and `joins[n]` is what join n does instead of the ordinary answer.
async function rig({ handlers = {}, joins = [], config = {}, alive = () => true, startTime = () => null, wakeText = () => null, wakeExpired = () => false, latch } = {}) {
  const clock = scheduler()
  const r = { clock, log: [], bootIds: [], stops: 0, events: [], exitCode: undefined }
  const answers = {
    heartbeat: () => ({}), pending: () => ({ messages: [] }), status: () => ({ muted: false }), settle: () => ({}),
    claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(row) }),
    ...handlers,
  }
  const startProcess = (_config, { bootId }) => {
    let finish
    const closed = new Promise(resolve => { finish = resolve })
    const joined = {
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: ROOM, host: "synthetic-host", harness: "antigravity", instance_file: `/tmp/agent-chat-state/${bootId}.json`,
    }
    const join = typeof joins === "function" ? joins : (joins[r.bootIds.length] ?? (async () => joined))
    r.bootIds.push(bootId)
    return {
      ready: join(joined), closed,
      async request(op, fields = {}) { r.log.push({ op, ...fields }); return answers[op](fields) },
      stop() { r.stops += 1; r.events.push("stop"); finish({ code: 0, signal: null }); return closed },
    }
  }
  r.receiver = createReceiver({ ...baseConfig, ...config }, { sessionId: "conversation-1", ownerPid: 4242 }, {
    startProcess, now: clock.now, mono: clock.now, since: clock.now, random: () => 0.5, ...clock.impls,
    alive: pid => alive(pid), startTime: pid => startTime(pid), wakeText, wakeExpired, ...(latch ? { latch: (...args) => { r.events.push("latch"); return latch(...args) } } : {}),
    release: () => r.events.push("release"), exit: code => { r.exitCode = code; r.events.push(`exit:${code}`) },
  })
  void r.receiver.start()
  await settle()
  r.op = async (request, hook = hookDouble()) => { await r.receiver.handle(request, hook); return hook.sent }
  r.ops = name => r.log.filter(entry => entry.op === name)
  r.outcomes = () => r.ops("settle").map(entry => entry.result)
  r.state = () => r.ops("heartbeat").at(-1).state
  return r
}

const turn = (extra = {}) => ({ op: "turn", plan: false, patience_ms: 6_000, owner_pid: 4242, ...extra })
const stop = (extra = {}) => ({ op: "stop", stopped: false, owner_pid: 4242, ...extra })
const offered = (extra = {}) => ({ pending: () => ({ messages: ["m1"] }), ...extra })

test("a turn reports busy, its end idle, and a cancelled turn stopped until the next turn", async () => {
  const r = await rig()
  assert.deepEqual(r.state(), { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false }, "before the first hook")
  await r.op(turn())
  assert.deepEqual(r.state(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false })
  assert.deepEqual(await r.op(stop()), [{ ok: true }])
  assert.deepEqual(r.state(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
  await r.op(turn())
  await r.op(stop({ stopped: true }))
  assert.deepEqual(r.state(), { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  await r.op(turn())
  assert.deepEqual(r.state(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false })
})

test("Plan Mode shows a due binding, claims nothing and lasts through the end of its turn", async () => {
  const r = await rig({ handlers: offered() })
  assert.match((await r.op(turn({ plan: true })))[0].context, BINDING)
  assert.deepEqual(await r.op(turn({ plan: true })), [{ context: null }])
  await r.op(stop())
  assert.deepEqual(r.state(), { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
  assert.equal(r.ops("pending").length, 0)
  assert.match((await r.op(turn()))[0].context, /"id":"m1"/, "the next turn without it gets the message")
})

test("wake_ready flips immediately when a waiter connects and disconnects", async () => {
  const r = await asking()
  await r.op(turn())
  await r.op(stop())
  assert.deepEqual(r.state(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
  const first = waiterDouble()
  void r.receiver.onWaiter(first)
  await settle()
  assert.deepEqual(r.state(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: true })
  const second = waiterDouble()
  void r.receiver.onWaiter(second)
  first.leave()
  await settle()
  assert.equal(r.state().wake_ready, true)
  second.leave()
  await settle()
  assert.deepEqual(r.state(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

test("the turn that started the receiver waits for the join and gets the binding alone; the next one gets the message", async () => {
  let open
  const r = await rig({ handlers: offered(), joins: [joined => new Promise(resolve => { open = () => resolve(joined) })] })
  const hook = hookDouble()
  const answered = r.op(turn({ wait_ms: 6_000 }), hook)
  await r.clock.advance(3_000)
  assert.deepEqual(hook.sent, [], "still waiting")
  open()
  const [first] = await answered
  assert.equal(first.ack, true)
  const binding = JSON.parse(first.context.split("\n").at(-1))
  assert.deepEqual([binding.harness, binding.native_session_id, binding.instance_file],
    ["antigravity", "conversation-1", `/tmp/agent-chat-state/${r.bootIds[0]}.json`])
  assert.doesNotMatch(first.context, /synthetic-host-token/)
  assert.equal(r.ops("pending").length, 0)
  const [next] = await r.op(turn())
  assert.ok(next.context.startsWith(CHAT_PREFIX), "without the binding")
  assert.match(next.context, /"id":"m1"/)
})

test("a wait for the join ends with the hook's patience", async () => {
  const r = await rig({ joins: [() => new Promise(() => {})] })
  const hook = hookDouble()
  const answered = r.op(turn({ patience_ms: 4_500, wait_ms: 60_000 }), hook)
  await r.clock.advance(4_499)
  assert.deepEqual(hook.sent, [])
  await r.clock.advance(1)
  assert.deepEqual(await answered, [{ context: null }])
})

for (const [receipt, result] of [
  ["written", { outcome: "handed", reason: null }],
  ["refused", { outcome: "failed", reason: "native_unavailable" }],
  ["failed", { outcome: "uncertain", reason: "transport_ambiguous" }],
  [null, { outcome: "uncertain", reason: "transport_ambiguous" }],
]) {
  test(`a delivery whose receipt is ${receipt} settles ${result.outcome}, and only a written one counts as the shown binding`, async () => {
    const r = await rig({ handlers: offered() })
    const [reply] = await r.op(turn(), hookDouble(receipt))
    assert.match(reply.context, BINDING)
    assert.match(reply.context, /"id":"m1"/)
    assert.equal(reply.write_by, r.clock.now() + 5_000)
    assert.deepEqual(r.outcomes(), [result])
    assert.equal(BINDING.test((await r.op(turn()))[0].context), receipt !== "written")
  })
}

test("a muted session, a spent reservation and a hook that left get nothing written", async () => {
  const hook = hookDouble()
  const grant = reservation_ms => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms, messages: [row("m1")] })
  for (const [handlers, link, outcome] of [
    [{ status: () => ({ muted: true }) }, hookDouble(), { outcome: "deferred", reason: "muted" }],
    [{ claim: () => grant(400) }, hookDouble(), { outcome: "uncertain", reason: "transport_ambiguous" }],
    [{ claim: () => { hook.closed = true; return grant(30_000) } }, hook, { outcome: "deferred", reason: "offline" }],
  ]) {
    const r = await rig({ handlers: offered(handlers) })
    const sent = await r.op(turn(), link)
    assert.ok(sent.every(reply => !/"id":"m1"/.test(reply.context ?? "")))
    assert.deepEqual(r.outcomes(), [outcome])
  }
})

for (const slow of ["claim", "status"]) {
  test(`a ${slow} that uses up the hook's time leaves the batch offerable, and one that uses a part shortens the write`, async () => {
    for (const [ms, outcome] of [[5_500, { outcome: "deferred", reason: "offline" }], [3_000, { outcome: "handed", reason: null }]]) {
      let r
      const answers = {
        claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(row) }),
        status: () => ({ muted: false }),
      }
      const delayed = async fields => { await r.clock.advance(ms); return answers[slow](fields) }
      r = await rig({ handlers: offered({ [slow]: delayed }) })
      const began = r.clock.now()
      const sent = await r.op(turn())
      assert.deepEqual(r.outcomes(), [outcome])
      assert.equal(sent.length, 1)
      assert.equal(/"id":"m1"/.test(sent[0].context), outcome.outcome === "handed")
      if (outcome.outcome === "handed") assert.equal(sent[0].write_by, began + 6_000)
    }
  })
}

for (const code of ["STALE_INSTANCE", "REQUEST_UNCERTAIN"]) {
  test(`a settlement that fails with ${code} after the receipt sends the hook no second reply`, async () => {
    const failed = () => Promise.reject(Object.assign(new Error(code), { code: "CHAT_WORKER_REFUSED", workerCode: code, operation: "settle" }))
    const r = await rig({ handlers: offered({ settle: failed }) })
    const sent = await r.op(turn())
    assert.equal(sent.length, 1)
    assert.match(sent[0].context, /"id":"m1"/)
    assert.equal(r.stops, 1, "the failure still ends the worker")
  })
}

test("a batch that is not certain to fit beside a due binding is claimed by the next turn, whole and within the limit", async () => {
  const ids = Array.from({ length: 16 }, (_, index) => `00000000-0000-4000-8000-0000000000${10 + index}`)
  const full = id => ({
    ...row(id), history_after: "100", body: "b".repeat(4_000), body_truncated: false, created_at: "2026-01-01T00:00:00+00:00",
    sender_session_id: "66666666-6666-4666-8666-666666666666", sender_principal_id: "77777777-7777-4777-8777-777777777777",
    thread_id: "88888888-8888-4888-8888-888888888888",
  })
  const handlers = {
    pending: () => ({ messages: ids, retry: true }),
    claim: fields => ({
      dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, admitted_at: "2026-01-01T00:01:00+00:00", messages: fields.messages.map(full),
    }),
  }
  const r = await rig({ config: { python: `/opt/${"p".repeat(1_500)}`, noticeBodies: true }, handlers })
  const [first] = await r.op(turn())
  assert.match(first.context, BINDING)
  assert.equal(r.ops("claim").length, 0)
  const [second] = await r.op(turn())
  assert.deepEqual(r.ops("claim").map(entry => entry.messages), [ids])
  assert.ok(Buffer.byteLength(second.context) <= MAX_OUTPUT_BYTES)
  assert.deepEqual(r.outcomes(), [{ outcome: "handed", reason: null }])
})

test("a slow request holds no hook: a turn that comes meanwhile claims nothing", async () => {
  let release
  const r = await rig({ handlers: offered({ pending: () => new Promise(resolve => { release = () => resolve({ messages: ["m1"] }) }) }) })
  const slow = r.op(turn())
  await settle()
  await r.op(turn())
  assert.equal(r.ops("pending").length, 1)
  release()
  await slow
  assert.deepEqual(r.outcomes(), [{ outcome: "handed", reason: null }])
})

test("a lost lease joins again after the back-off, and the new binding is shown once", async () => {
  let lost = false
  const r = await rig({ handlers: { heartbeat: () => (lost ? { refused: "STALE_INSTANCE" } : {}) } })
  await r.op(turn())
  lost = true
  await r.clock.advance(30_000)
  lost = false
  assert.deepEqual(await r.op(turn()), [{ context: null }], "no binding while it waits")
  await r.clock.advance(3_750)
  assert.equal(r.bootIds.length, 2)
  assert.match((await r.op(turn()))[0].context, new RegExp(r.bootIds[1]))
  assert.deepEqual(await r.op(turn()), [{ context: null }])
})

test("a brief outage keeps the worker and the binding", async () => {
  const outage = () => ({ refused: "SERVICE_UNAVAILABLE" })
  const r = await rig({ handlers: { heartbeat: outage, pending: outage } })
  await r.op(turn())
  await r.clock.advance(60_000)
  assert.deepEqual([r.bootIds.length, r.stops], [1, 0])
})

test("a brief outage of the status request after a grant settles deferred once, with no rejoin", async () => {
  let asked = 0
  const r = await rig({ handlers: offered({ status: () => (++asked === 1 ? { refused: "SERVICE_UNAVAILABLE" } : { muted: false }) }) })
  assert.ok((await r.op(turn())).every(reply => !/"id":"m1"/.test(reply.context ?? "")), "nothing of the message is written")
  assert.deepEqual(r.outcomes(), [{ outcome: "deferred", reason: "unknown" }])
  assert.deepEqual([r.bootIds.length, r.stops], [1, 0], "no rejoin")
  assert.match((await r.op(turn()))[0].context, /"id":"m1"/, "the batch is offered again")
  assert.equal(r.ops("claim").length, 2)

  // A settlement that fails too ends the worker, as before.
  const settle = () => { throw Object.assign(new Error("CHAT_WORKER_REFUSED"), { code: "CHAT_WORKER_REFUSED", workerCode: "SERVICE_UNAVAILABLE", operation: "settle" }) }
  const failing = await rig({ handlers: offered({ status: () => ({ refused: "SERVICE_UNAVAILABLE" }), settle }) })
  await failing.op(turn())
  assert.deepEqual([failing.ops("settle").length, failing.stops], [1, 1])
})

test("a join that waits for a free place tells the model nothing, and joins when there is one", async () => {
  const full = async () => { throw joinRefusal("INSTANCE_LIMIT") }
  const r = await rig({ joins: [full, full] })
  assert.deepEqual(await r.op(turn({ wait_ms: 6_000 })), [{ context: null }])
  await r.clock.advance(3_750)
  assert.deepEqual(await r.op(turn()), [{ context: null }])
  await r.clock.advance(7_500)
  assert.equal(r.bootIds.length, 3)
  assert.match((await r.op(turn()))[0].context, BINDING)
})

test("a refusal, a binding that is too long and one that lacks a field latch chat off, with no text for the model", async () => {
  for (const [label, options, workers] of [
    ["refused join", { joins: [async () => { throw joinRefusal("UNAUTHENTICATED") }] }, 1],
    ["config too long", { config: { python: `/opt/${"p".repeat(4_096)}` } }, 0],
    ["join too long", { joins: [async joined => ({ ...joined, host: "h".repeat(4_096) })] }, 1],
    ["field missing", { joins: [async joined => ({ ...joined, room_id: undefined })] }, 1],
  ]) {
    const r = await rig(options)
    assert.equal(r.receiver.state(), "offline", label)
    assert.deepEqual(await r.op(turn()), [{ disabled: true }], label)
    assert.equal(r.bootIds.length, workers, label)
  }
})

test("a server with delivery switched off adds nothing to a turn, and a message arrives after it is turned on", async () => {
  let off = true
  const r = await rig({ handlers: { pending: () => (off ? { refused: "DELIVERY_DISABLED" } : { messages: ["m1"] }) } })
  await r.op(turn())
  assert.deepEqual(await r.op(turn()), [{ context: null }])
  off = false
  assert.match((await r.op(turn()))[0].context, /"id":"m1"/)
})

const own = setupHash(baseConfig, null)
const other = setupHash({ ...baseConfig, noticeBodies: true }, null)

test("a turn with another setup retires the receiver after its worker has ended, and a stop does not", async () => {
  const r = await rig()
  await r.op(turn({ setup_hash: own }))
  await r.op(stop({ setup_hash: other }))
  assert.equal(r.exitCode, undefined)
  assert.deepEqual(await r.op(turn({ setup_hash: other })), [{ retired: true }])
  assert.deepEqual(r.events, ["release", "stop", "exit:0"])
  assert.equal(r.clock.count(), 0, "every timer is cleared")
})

test("a latch ends with its Antigravity process: the first turn of a new one retires the receiver", async () => {
  let running = 4242
  const r = await rig({ alive: pid => pid === running, joins: [async () => { throw joinRefusal("UNAUTHENTICATED") }] })
  assert.deepEqual(await r.op(turn()), [{ disabled: true }])
  running = 5000
  assert.deepEqual(await r.op(turn({ owner_pid: 5000 })), [{ retired: true }])
  assert.equal(r.exitCode, 0)
})

test("another setup during a delivery gets nothing, and only the next turn retires the receiver", async () => {
  let grant
  const r = await rig({ handlers: offered({
    claim: () => new Promise(resolve => { grant = () => resolve({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: [row("m1")] }) }),
  }) })
  const delivery = r.op(turn())
  await settle()
  assert.deepEqual(await r.op(turn({ setup_hash: other })), [{ context: null }])
  assert.equal(r.exitCode, undefined)
  grant()
  assert.match((await delivery)[0].context, /"id":"m1"/)
  assert.deepEqual(r.outcomes(), [{ outcome: "handed", reason: null }])
  assert.deepEqual(await r.op(turn({ setup_hash: other })), [{ retired: true }])
})

test("a receiver ends at the first check after its owner is gone, also when another process holds the pid", async () => {
  for (const gone of ["dead", "reused"]) {
    let state = "running"
    const r = await rig({ alive: () => state !== "dead", startTime: () => (state === "reused" ? "2000" : "1000") })
    await r.op(turn())
    await r.clock.advance(600_000)
    assert.equal(r.exitCode, undefined)
    state = gone
    await r.op(stop())
    await r.clock.advance(30_000)
    assert.equal(r.exitCode, 0, gone)
  }
})

test("a dead owner does not end the receiver while a claim is open", async () => {
  let grant
  let running = true
  const r = await rig({ handlers: offered({ claim: () => new Promise(resolve => { grant = resolve }) }), alive: () => running })
  const answered = r.op(turn())
  await settle()
  running = false
  await r.clock.advance(30_000)
  assert.deepEqual([r.exitCode, r.ops("claim").length], [undefined, 1])
  grant({ dispatch: false })
  await answered
  await r.clock.advance(30_000)
  assert.equal(r.exitCode, 0)
})

test("with two live owners a turn does not move the watch, and with the watched one gone it does", async () => {
  const running = new Set([4242, 5151])
  const r = await rig({ handlers: offered(), alive: pid => running.has(pid) })
  await r.op(turn({ setup_hash: own }))
  const asked = r.ops("pending").length
  assert.deepEqual(await r.op(turn({ owner_pid: 5151, setup_hash: other })), [{ context: null }], "another setup changes nothing")
  assert.deepEqual([r.ops("pending").length, r.exitCode], [asked, undefined])
  await r.op(turn({ owner_pid: 5151, setup_hash: own }))
  running.delete(5151)
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, undefined, "the first process is still the watched one")
  running.add(5151)
  running.delete(4242)
  await r.op(turn({ owner_pid: 5151, setup_hash: own }))
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, undefined, "the live process has taken the watch")
  running.delete(5151)
  await r.clock.advance(30_000)
  assert.equal(r.exitCode, 0)
})

test("a stop from a non-owner process while the watched owner runs changes nothing, even with a matching setup", async () => {
  const running = new Set([4242, 5151])
  const r = await rig({ handlers: offered(), alive: pid => running.has(pid) })
  await r.op(turn({ plan: true, setup_hash: own }))
  const states = () => r.ops("heartbeat").length
  const reported = states()
  assert.deepEqual(await r.op(stop({ owner_pid: 5151, setup_hash: other })), [{ context: null }])
  assert.deepEqual(await r.op(stop({ owner_pid: 5151, setup_hash: own, stopped: true })), [{ ok: true }])
  assert.equal(r.ops("heartbeat").length, reported, "no heartbeat was sent for the non-owner stop")
  assert.equal(r.receiver.state(), "plan")
  await r.op(stop({ owner_pid: 4242, setup_hash: own, stopped: true }))
  assert.equal(r.ops("heartbeat").at(-1).state.stopped, true, "the watched owner's stop still applies")
})

test("a session with no hook for the idle time ends through the clean stop, an abandoned turn too", async () => {
  for (const last of [turn(), stop()]) {
    const r = await rig({ config: { idleReleaseSeconds: 600 } })
    await r.op(turn())
    await r.clock.advance(570_000)
    await r.op(last)
    await r.clock.advance(570_000)
    assert.equal(r.exitCode, undefined, "heartbeats do not count, hooks do")
    await r.clock.advance(30_000)
    assert.deepEqual(r.events, ["release", "stop", "exit:0"])
    assert.equal(r.bootIds.length, 1)
  }
})

test("the idle time is 12 hours by default, and 0 means never", async () => {
  for (const [config, exitCode] of [[{}, 0], [{ idleReleaseSeconds: 0 }, undefined]]) {
    const r = await rig({ config })
    await r.clock.advance(43_170_000)
    assert.equal(r.exitCode, undefined)
    await r.clock.advance(60_000)
    assert.equal(r.exitCode, exitCode)
  }
})

test("an open claim and a latched chat block the idle release", async () => {
  let grant
  const r = await rig({ config: { idleReleaseSeconds: 600 }, handlers: offered({ claim: () => new Promise(resolve => { grant = resolve }) }) })
  const delivery = r.op(turn())
  await settle()
  await r.clock.advance(660_000)
  assert.deepEqual([r.exitCode, r.ops("claim").length], [undefined, 1])
  grant({ dispatch: false })
  await delivery
  await settle() // the heartbeats that waited behind the claim
  await r.clock.advance(30_000)
  assert.equal(r.exitCode, 0)
  const latched = await rig({ config: { idleReleaseSeconds: 600 }, joins: [async () => { throw joinRefusal("UNAUTHENTICATED") }] })
  await latched.clock.advance(1_200_000)
  assert.equal(latched.exitCode, undefined)
})

const refusedJoin = [async () => { throw joinRefusal("UNAUTHENTICATED") }]

test("a latched receiver records the latch and then ends at its next check, also without an idle release", async () => {
  for (const idleReleaseSeconds of [600, 0]) {
    const seen = []
    const r = await rig({ config: { idleReleaseSeconds }, joins: refusedJoin, startTime: () => "1000", latch: (...args) => { seen.push(args); return true } })
    assert.deepEqual(await r.op(turn()), [{ disabled: true }])
    await r.clock.advance(29_000)
    assert.equal(r.exitCode, undefined)
    await r.clock.advance(1_000)
    assert.deepEqual(seen, [[4242, "1000"]])
    assert.deepEqual(r.events, ["stop", "latch", "release", "exit:0"], "the record is there before the socket goes")
    assert.equal(r.clock.count(), 0, "every timer is cleared")
  }
})

test("a latched receiver that cannot record the latch stays, and ends when a later check can", async () => {
  let writable = false
  const r = await rig({ config: { idleReleaseSeconds: 600 }, joins: refusedJoin, latch: () => writable })
  await r.clock.advance(1_200_000)
  assert.equal(r.exitCode, undefined)
  assert.deepEqual(await r.op(turn()), [{ disabled: true }])
  writable = true
  await r.clock.advance(30_000)
  assert.equal(r.exitCode, 0)
})

test("every fail-closed end of chat is a latch: a long binding, a lost worker and a spent rejoin policy too", async () => {
  for (const [label, options, act] of [
    ["binding too long", { config: { python: `/opt/${"p".repeat(4_096)}` } }],
    ["lost worker", { handlers: { heartbeat: () => ({}), pending: () => { throw Object.assign(new Error("x"), { code: "CHAT_WORKER_CLOSED" }) } } }, r => r.op(turn())],
    ["spent policy", { joins: async () => { throw joinRefusal("INSTANCE_LIMIT") } }, r => r.clock.advance(3 * 3_600_000)],
  ]) {
    const r = await rig({ latch: () => true, ...options })
    await act?.(r)
    await r.clock.advance(30_000)
    assert.ok(r.events.includes("latch"), label)
    assert.equal(r.exitCode, 0, label)
  }
})

test("a mute, a cancelled turn, a plan turn, a wait for a place and an idle release record no latch", async () => {
  for (const [label, options, act] of [
    ["muted", { handlers: offered({ status: () => ({ muted: true }) }) }, r => r.op(turn())],
    ["cancelled", {}, async r => { await r.op(turn()); await r.op(stop({ stopped: true })) }],
    ["plan", {}, async r => { await r.op(turn({ plan: true })); await r.op(stop()) }],
    ["no free place", { joins: async () => { throw joinRefusal("INSTANCE_LIMIT") } }, r => r.op(turn())],
  ]) {
    const r = await rig({ config: { idleReleaseSeconds: 600 }, latch: () => true, ...options })
    await act(r)
    await r.clock.advance(570_000)
    assert.equal(r.exitCode, undefined, label)
    await r.clock.advance(60_000)
    assert.equal(r.exitCode, 0, `${label}: the idle release`)
    assert.equal(r.events.includes("latch"), false, label)
  }
})

test("a latched receiver whose owner is gone ends without a record", async () => {
  let running = true
  const r = await rig({ joins: refusedJoin, alive: () => running, latch: () => true })
  running = false
  await r.clock.advance(30_000)
  assert.deepEqual(r.events, ["stop", "release", "exit:0"])
})

const ARM = "start the waiter"
// A receiver that is older than the time in which the waiter of an earlier one connects.
async function asking(options = {}) {
  const r = await rig({ wakeText: () => ARM, ...options })
  await r.clock.advance(2_000)
  return r
}

// The waiter end of one connection, as the wake socket gives it to the receiver.
function waiterDouble(ok = true) {
  const listeners = []
  const waiter = {
    sent: [], closed: false,
    async send(value) { waiter.sent.push(value); return ok },
    onClose(listener) { listeners.push(listener) },
    leave() { waiter.closed = true; for (const listener of listeners) listener() },
  }
  return waiter
}

test("the end of a turn asks for a waiter once, and again only after a wake or an ask that the hook did not write", async () => {
  let ids = []
  const r = await asking({ handlers: { pending: () => ({ messages: ids }) } })
  await r.op(turn())
  assert.deepEqual(await r.op(stop(), hookDouble("refused")), [{ ok: true, arm: ARM }])
  assert.deepEqual(await r.op(stop(), hookDouble(null)), [{ ok: true, arm: ARM }], "the refused one does not count")
  await r.op(turn())
  assert.deepEqual(await r.op(stop()), [{ ok: true }])
  const waiter = waiterDouble()
  void r.receiver.onWaiter(waiter)
  ids = ["m1"]
  await r.clock.advance(2_000)
  assert.deepEqual(waiter.sent, ["wake"])
  waiter.leave()
  await r.op(turn())
  assert.deepEqual(await r.op(stop()), [{ ok: true, arm: ARM }])
})

test("a retired waiter marker suppresses one Stop and a later turn arms again", async () => {
  let expired = true
  const r = await rig({ wakeText: () => ARM, wakeExpired: () => { const found = expired; expired = false; return found } })
  await r.clock.advance(2_000)
  await r.op(turn())
  assert.equal(r.receiver.checkWakeExpired(), true)
  assert.deepEqual(await r.op(stop()), [{ ok: true }], "the TTL wakeup turn does not re-arm")
  await r.op(turn())
  assert.deepEqual(await r.op(stop()), [{ ok: true, arm: ARM }], "a later turn asks again")
})

test("nothing asks for a waiter in Plan Mode, after a cancel, in a newer turn, before a join, with delivery off, with a waiter or without a place", async () => {
  const quiet = async (label, options, act) => {
    const r = await asking(options)
    await r.op(turn())
    assert.deepEqual(await act(r), [{ ok: true }], label)
  }
  await quiet("plan", {}, async r => { await r.op(turn({ plan: true })); return r.op(stop()) })
  await quiet("cancelled", {}, r => r.op(stop({ stopped: true })))
  await quiet("not joined", { joins: [() => new Promise(() => {})] }, r => r.op(stop()))
  await quiet("delivery off", { handlers: { pending: () => ({ refused: "DELIVERY_DISABLED" }) } }, r => r.op(stop()))
  await quiet("connected", {}, r => { void r.receiver.onWaiter(waiterDouble()); return r.op(stop()) })
  await quiet("no place", { wakeText: () => null }, r => r.op(stop()))
  let beat
  let hold = false
  const heartbeat = () => (hold ? new Promise(resolve => { beat = () => resolve({}) }) : {})
  await quiet("busy again", { handlers: { heartbeat } }, async r => {
    hold = true
    const stopping = r.op(stop())
    await settle()
    hold = false
    const next = r.op(turn())
    beat()
    await next
    return stopping
  })
})

test("a waiter is woken once for each message, and the wake claims, settles and tells nothing", async () => {
  let ids = []
  const r = await asking({ handlers: { pending: () => ({ messages: ids }) } })
  await r.op(turn())
  await r.op(stop())
  ids = ["m1"]
  const waiter = waiterDouble()
  void r.receiver.onWaiter(waiter)
  await r.clock.advance(20_000)
  assert.deepEqual(waiter.sent, ["wake"], "one word: no body, sender or path")
  ids = ["m1", "m2"]
  await r.clock.advance(20_000)
  assert.deepEqual(waiter.sent, ["wake", "wake"])
  assert.deepEqual(["claim", "settle", "status"].flatMap(r.ops), [])
  assert.match((await r.op(turn()))[0].context, /"id":"m1"/, "the turn claims")
})

test("no wake in a turn or in Plan Mode, and a wake that was not sent goes to the next waiter", async () => {
  const r = await asking({ handlers: { ...offered(), claim: () => ({ dispatch: false }) } })
  const lost = waiterDouble(false)
  void r.receiver.onWaiter(lost)
  for (const plan of [false, true]) {
    await r.op(turn({ plan }))
    await r.clock.advance(10_000)
  }
  assert.deepEqual(lost.sent, [])
  await r.op(turn())
  await r.op(stop())
  await r.clock.advance(2_000)
  assert.deepEqual(lost.sent, ["wake"])
  lost.leave()
  const next = waiterDouble()
  void r.receiver.onWaiter(next)
  await r.clock.advance(2_000)
  assert.deepEqual(next.sent, ["wake"])
})

test("only the newest waiter is woken, and the older one stays for the next message", async () => {
  let ids = []
  const r = await asking({ handlers: { pending: () => ({ messages: ids }) } })
  await r.op(turn())
  await r.op(stop())
  ids = ["m1"]
  const [older, newer] = [waiterDouble(), waiterDouble()]
  void r.receiver.onWaiter(older)
  void r.receiver.onWaiter(newer)
  await r.clock.advance(2_000)
  assert.deepEqual([older.sent, newer.sent], [[], ["wake"]])
  newer.leave()
  ids = ["m2"]
  await r.clock.advance(2_000)
  assert.deepEqual(older.sent, ["wake"])
})

test("a new receiver asks for no waiter before the one of an earlier receiver had time to connect", async () => {
  for (const connects of [true, false]) {
    const r = await rig({ wakeText: () => ARM })
    await r.op(turn())
    const hook = hookDouble()
    const stopping = r.op(stop(), hook)
    await r.clock.advance(1_500)
    await settle()
    assert.deepEqual(hook.sent, [], "the end of a short first turn waits")
    if (connects) void r.receiver.onWaiter(waiterDouble())
    await r.clock.advance(500)
    assert.deepEqual(await stopping, [connects ? { ok: true } : { ok: true, arm: ARM }])
  }
})

test("a wake counts as activity: the release does not come between it and its turn", async () => {
  let ids = []
  const r = await asking({ config: { idleReleaseSeconds: 600 }, handlers: { pending: () => ({ messages: ids }) } })
  await r.op(turn())
  await r.op(stop())
  void r.receiver.onWaiter(waiterDouble())
  await r.clock.advance(590_000)
  ids = ["m1"]
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, undefined)
  await r.clock.advance(600_000)
  assert.equal(r.exitCode, 0, "the polls after the wake do not count")
})

test("a woken message is remembered for as long as the server can offer it, and not longer", async () => {
  const r = await asking({ config: { idleReleaseSeconds: 0 }, handlers: offered() })
  await r.op(turn())
  await r.op(stop())
  const waiter = waiterDouble()
  void r.receiver.onWaiter(waiter)
  await r.clock.advance(86_000_000)
  assert.deepEqual(waiter.sent, ["wake"])
  await r.clock.advance(500_000)
  assert.deepEqual(waiter.sent, ["wake", "wake"])
})

test("the idle release applies with a waiter connected", async () => {
  const r = await asking({ config: { idleReleaseSeconds: 600 } })
  await r.op(turn())
  await r.op(stop())
  void r.receiver.onWaiter(waiterDouble())
  await r.clock.advance(630_000)
  assert.equal(r.exitCode, 0)
  assert.equal(r.clock.count(), 0, "every timer is cleared")
})

test("idleWake false disables waiter requests without delaying stop or blocking turn delivery", async () => {
  const r = await rig({ config: { idleWake: false }, wakeText: () => ARM, handlers: offered() })
  assert.match((await r.op(turn()))[0].context, /"instance_id"/)
  const stopping = r.op(stop())
  assert.deepEqual(await stopping, [{ ok: true }], "stop returns without waiting for RECONNECT_MS")
  const delivered = await r.op(turn())
  assert.match(delivered[0].context, /"id":"m1"/)
})

test("an unjoined non-latched receiver waiting on INSTANCE_LIMIT releases after idleReleaseSeconds", async () => {
  const r = await rig({
    config: { idleReleaseSeconds: 600 },
    joins: async () => { throw joinRefusal("INSTANCE_LIMIT") },
  })
  await r.clock.advance(570_000)
  assert.equal(r.exitCode, undefined)
  assert.equal(r.ops("heartbeat").length, 0, "receiver remains unjoined")
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, 0)
  assert.equal(r.ops("heartbeat").length, 0, "never joined before idle release")
})

test("idle release waits while a join is in flight", async () => {
  let resolveJoin
  const r = await rig({
    config: { idleReleaseSeconds: 1 },
    joins: [joined => new Promise(resolve => { resolveJoin = () => resolve(joined) })],
  })
  await r.clock.advance(60_000)
  assert.equal(r.exitCode, undefined, "watch does not shut down mid-join")
  resolveJoin()
  await settle()
  assert.equal(r.ops("heartbeat").length, 1, "join completed cleanly before release")
  await r.clock.advance(30_000)
  assert.equal(r.exitCode, 0)
})

test("idle release waits across REQUEST_UNCERTAIN rejoin back-off until join settles", async () => {
  const r = await rig({
    config: { idleReleaseSeconds: 1 },
    joins: [
      async () => { throw joinRefusal("REQUEST_UNCERTAIN") },
      async () => { throw joinRefusal("REQUEST_UNCERTAIN") },
      async () => { throw joinRefusal("REQUEST_UNCERTAIN") },
      async () => { throw joinRefusal("REQUEST_UNCERTAIN") },
    ],
  })
  // Back-off with random=0.5: retries at 3.75s, 11.25s, 26.25s, 56.25s.
  // The 30s watch tick lands mid-back-off (connecting=false) past idleReleaseSeconds=1.
  await r.clock.advance(35_000)
  assert.equal(r.exitCode, undefined, "watch does not drop kept boot id during uncertain back-off")
  assert.equal(r.ops("heartbeat").length, 0, "still waiting in back-off before join succeeds")
  await r.clock.advance(22_000)
  assert.equal(r.exitCode, undefined, "still alive immediately after join succeeds at 56.25s")
  assert.equal(r.ops("heartbeat").length, 1, "rejoin completed cleanly")
  await r.clock.advance(30_000)
  assert.equal(r.exitCode, 0)
})
