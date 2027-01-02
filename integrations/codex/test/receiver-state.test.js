import test from "node:test"
import assert from "node:assert/strict"
import {
  uid, validRow, settle, hookDouble, rig, turn, IDLE, threadDouble, deliverable, idleSession, reading, lastBeat,
  CLEAR_BEAT,
} from "./receiver-doubles.js"

// ---- state mapping ---------------------------------------------------------------------------------------------

test("an interrupt reports stopped, survives a stop and a tool event, and only a prompt clears it", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
  await r.begin()
  await r.op(turn())
  r.worker.log.length = 0
  await r.op({ op: "interrupt" })
  assert.deepEqual(r.worker.ops("heartbeat")[0].state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  assert.equal(r.receiver.state(), "stopped")
  await r.op({ op: "stop", permission_mode: "default" })
  assert.equal(r.receiver.state(), "stopped", "a later Stop does not clear it")
  const late = await r.op(turn({ event: "tool" }))
  assert.equal(r.receiver.state(), "stopped", "a tool result that outran the interrupt does not clear it")
  assert.deepEqual(late.sent, [{ context: null }])
  assert.deepEqual(r.worker.ops("claim"), [], "nothing is claimed while stopped")
  const prompt = await r.op(turn({ event: "prompt" }))
  assert.equal(r.receiver.state(), "busy")
  assert.match(prompt.sent[0].context, /"id":"m1"/, "delivery resumes with the next turn")
})

test("an interrupt asks the worker for no delivery and answers at once", async () => {
  const r = await rig()
  await r.begin()
  const hook = await r.op({ op: "interrupt" })
  assert.deepEqual(hook.sent, [{ ok: true }])
  assert.deepEqual(r.worker.ops("pending"), [])
})

test("an app-server read that finds the newest turn interrupted reports stopped until the next prompt", async () => {
  const thread = threadDouble({ observation: { reason: "stopped", observed: { status: "idle", stopped: true, plan: null } } })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "stopped")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  await r.op(turn())
  assert.equal(r.receiver.state(), "busy", "a hook event discards the earlier read")
})

test("an interrupted session is not read by the heartbeat until a prompt clears the stop", async () => {
  const thread = threadDouble()
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn())
  await r.op({ op: "interrupt" })
  await r.op({ op: "stop", permission_mode: "default" }) // the Stop that follows an interrupt: not running, still stopped
  await r.clock.advance(30_000)
  assert.deepEqual(thread.calls.filter(call => call === "observe"), [], "stopped, so there is nothing to read")
  assert.equal(r.receiver.state(), "stopped")
})

test("a session with no hook event yet is idle only when the app-server says so", async () => {
  const thread = threadDouble()
  const r = await rig({ thread })
  assert.equal(r.receiver.state(), "unknown")
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), null, "idle, not in Plan Mode, from the read")
  const busy = threadDouble({ observation: { reason: "busy", observed: { status: "busy", stopped: false, plan: null } } })
  const other = await rig({ thread: busy })
  await other.clock.advance(30_000)
  assert.equal(other.receiver.state(), "busy")
})

test("a read that began before a hook event is not kept", async () => {
  let release
  const thread = threadDouble({ observation: () => new Promise(resolve => { release = () => resolve({ reason: null, observed: { status: "idle", stopped: false, plan: false } }) }) })
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn())
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(30_000)
  await r.op(turn({ permission_mode: "plan" }))
  release()
  await settle()
  assert.equal(r.receiver.state(), "plan", "the stale read did not override the newer hint")
})

// A turn that dies (the process is killed, the session is resumed elsewhere) sends no Stop, so the hooks leave the receiver busy
// for good. A session start, whatever its source, resets that as a fresh session would have, and drops the read.
test("a session start after a turn that died resets the running state: the heartbeat reads the thread again", async () => {
  const thread = threadDouble()
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn())
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "busy")
  assert.equal(thread.calls.filter(call => call === "observe").length, 0, "a busy session is not read")
  await r.op({ op: "start", wait_ms: 5000 })
  assert.equal(r.receiver.state(), "unknown")
  await r.clock.advance(30_000)
  assert.equal(thread.calls.filter(call => call === "observe").length, 1, "the heartbeat read the thread")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

// The start resets the state, and the heartbeat says so at once: a session left busy by a turn that died is not shown busy
// until the next period. The announcement is not held back by that report.
test("a session start after a turn that left the session busy sends a heartbeat with the reset state before the next period", async () => {
  const r = await rig()
  await r.begin()
  await r.op(turn())
  assert.equal(r.worker.ops("heartbeat").at(-1).state.native_state, "busy")
  r.worker.log.length = 0
  const hook = await r.op({ op: "start", wait_ms: 5000 })
  await settle()
  assert.deepEqual(r.worker.ops("heartbeat").map(entry => entry.state), [{ native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false }])
  assert.equal(typeof hook.sent[0].context, "string", "the binding was announced")
})

test("a session start's announcement does not wait for its heartbeat", async () => {
  let hold = false
  let answer
  const r = await rig({ handlers: { heartbeat: () => (hold ? new Promise(resolve => { answer = resolve }) : {}) } })
  await r.begin()
  await r.op(turn())
  hold = true
  r.worker.log.length = 0
  const hook = hookDouble()
  const started = r.receiver.handle({ op: "start", wait_ms: 5000 }, hook)
  await settle()
  assert.equal(r.worker.ops("heartbeat").length, 1, "the reset heartbeat is out, and has no answer yet")
  assert.equal(typeof hook.sent[0]?.context, "string", "the binding was announced while the heartbeat was still out")
  answer({})
  await started
})

test("a session start that resumes in Plan Mode keeps the hint until a read or hook says otherwise", async () => {
  const r = await rig({ thread: threadDouble() })
  await r.begin()
  await r.op({ op: "start", wait_ms: 5000, permission_mode: "plan" })
  assert.equal(r.receiver.state(), "plan")
  await r.op({ op: "start", wait_ms: 5000, permission_mode: "default" })
  assert.notEqual(r.receiver.state(), "plan")
})

test("a session start does not clear an interrupt that was latched: the state stays stopped until a prompt", async () => {
  const thread = threadDouble()
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn())
  await r.op({ op: "interrupt" })
  assert.equal(r.receiver.state(), "stopped")
  await r.op({ op: "start", wait_ms: 5000 })
  assert.equal(r.receiver.state(), "stopped")
  await r.clock.advance(30_000)
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  await r.op(turn())
  assert.equal(r.receiver.state(), "busy", "a prompt clears it")
})

test("a session start drops the Plan Mode hint that a dead turn left", async () => {
  const r = await rig()
  await r.begin()
  await r.op(turn({ permission_mode: "plan" }))
  assert.equal(r.receiver.state(), "plan")
  await r.op({ op: "start", wait_ms: 5000 })
  assert.equal(r.receiver.state(), "unknown")
})

// What a read showed is dropped by the start too, not only what the hooks set: until the next read the state is unknown.
for (const [label, observation] of [
  ["Plan Mode", { reason: "plan", observed: { status: "idle", stopped: false, plan: true } }],
  ["an interrupted turn", { reason: "stopped", observed: { status: "idle", stopped: true, plan: null } }],
]) {
  test(`a session start drops the read that showed ${label}`, async () => {
    const thread = threadDouble({ observation })
    const r = await rig({ thread })
    await idleSession(r)
    await r.clock.advance(30_000)
    assert.notEqual(r.receiver.state(), null)
    assert.notEqual(r.receiver.state(), "unknown", "the read set the state")
    await r.op({ op: "start", wait_ms: 5000 })
    assert.equal(r.receiver.state(), "unknown", "the read did not survive the start")
  })
}

test("a read that began before a session start is not kept", async () => {
  let release
  const thread = threadDouble({ observation: () => new Promise(resolve => { release = () => resolve(IDLE) }) })
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn())
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(30_000)
  await r.op({ op: "start", wait_ms: 5000 })
  release()
  await settle()
  assert.equal(r.receiver.state(), "unknown", "the stale read did not set the state the start reset")
})

test("an app-server that cannot be read leaves the hooks' state in place", async () => {
  const thread = threadDouble({ observation: { reason: "offline", observed: { status: "offline", stopped: false, plan: null } } })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), null)
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

test("the hook's plan hint yields to the app-server read, which is the authority", async () => {
  const cases = [
    { mode: "plan", plan: false, expected: { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false } },
    { mode: "default", plan: true, expected: { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false } },
    { mode: "plan", plan: null, expected: { native_state: "unknown", stopped: true, plan_mode: true, wake_ready: false } },
    { mode: "default", plan: null, expected: { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false } },
  ]
  for (const { mode, plan, expected } of cases) {
    const thread = threadDouble({ observation: { reason: plan === null ? "unknown" : plan ? "plan" : null, observed: { status: "idle", stopped: false, plan } } })
    const r = await rig({ thread })
    await r.begin()
    await r.op(turn({ permission_mode: mode }))
    await r.op({ op: "stop", permission_mode: mode })
    r.worker.log.length = 0
    await r.clock.advance(30_000)
    assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, expected, `${mode} ${plan}`)
  }
})

// The read's two answers stand apart: a mode it confirmed decides Plan Mode even when its running state is unknown (the newest
// turn failed, or there is none), and the state stays unknown, not idle.
test("a read that confirmed the mode but not the running state keeps its plan answer, over the hint, and stays unknown", async () => {
  for (const [plan, hint, expected] of [
    [false, "plan", { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false }],
    [true, "default", { native_state: "unknown", stopped: true, plan_mode: true, wake_ready: false }],
  ]) {
    const thread = threadDouble({ observation: { reason: "unknown", observed: { status: "unknown", stopped: false, plan } } })
    const r = await rig({ thread })
    await r.begin()
    await r.op(turn({ permission_mode: hint }))
    await r.op({ op: "stop", permission_mode: hint })
    r.worker.log.length = 0
    await r.clock.advance(30_000)
    assert.equal(r.receiver.state(), plan ? "plan" : "unknown", `plan ${plan}, hint ${hint}`)
    assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, expected, `plan ${plan}, hint ${hint}`)
  }
})

// A read that answered, and said it does not know, is newer than the hooks' idle: the state stays unknown until a hook event.
// The mode falls back to the hint when the read could not tell it; the running state does not.
for (const [label, observation] of [
  ["a status the plugin does not know (systemError)", { reason: "unknown", observed: { status: "unknown", stopped: false, plan: null } }],
  ["no newest turn, in default mode", { reason: "unknown", observed: { status: "unknown", stopped: false, plan: false } }],
  ["no newest turn, in a mode it could not tell", { reason: "unknown", observed: { status: "unknown", stopped: false, plan: null } }],
]) {
  test(`a Stop hook and then a read that finds ${label} reports unknown, not idle`, async () => {
    const thread = threadDouble({ observation })
    const r = await rig({ thread })
    await idleSession(r)
    assert.equal(r.worker.ops("heartbeat").length, 0)
    assert.equal(r.receiver.state(), null, "control: the Stop hook alone says idle")
    await r.clock.advance(30_000)
    assert.equal(r.receiver.state(), "unknown")
    assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  })
}

test("an unknown read with no mode leaves Plan Mode to the hint, and the running state unknown", async () => {
  const thread = threadDouble({ observation: { reason: "unknown", observed: { status: "unknown", stopped: false, plan: null } } })
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn({ permission_mode: "plan" }))
  await r.op({ op: "stop", permission_mode: "plan" })
  r.worker.log.length = 0
  await r.clock.advance(30_000)
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: true, wake_ready: false })
  await r.op({ op: "stop", permission_mode: "default" }) // a hook event drops the read; the next one is read again
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "unknown", "the hint is default now, and the read still does not know the running state")
})

// `stopped` is the running state's, whatever the Plan Mode: a Plan Mode hint does not turn an unknown read into a running one.
test("a Plan Mode hint and then a systemError read report unknown and stopped, in Plan Mode", async () => {
  const thread = threadDouble({ observation: { reason: "unknown", observed: { status: "unknown", stopped: false, plan: null } } })
  const r = await rig({ thread })
  await r.begin()
  await r.op(turn({ permission_mode: "plan" }))
  await r.op({ op: "stop", permission_mode: "plan" })
  await r.clock.advance(30_000)
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: true, wake_ready: false })
  assert.equal(r.receiver.state(), "plan", "delivery is still decided by Plan Mode first")
})

// The heartbeat's flags are facts of their own. Plan Mode does not hide an interruption that a read found: both are reported.
// What a hook consumer may be given does not change: Plan Mode still decides that.
test("a read that shows Plan Mode and an interrupted newest turn reports both, with no Interrupt hook", async () => {
  const thread = threadDouble({ observation: { reason: "stopped", observed: { status: "idle", stopped: true, plan: true } } })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000)
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: true, wake_ready: false })
  assert.equal(r.receiver.state(), "plan", "delivery is decided as before")
})

// A heartbeat read decides the state only until a hook event discards it; it never authorizes a busy delivery. After the hook
// event a `plan` hint refuses the claim with no read, and a `default` hint lets the claim go only after the hook's own fresh
// mode read confirms a mode that is not Plan Mode (this double's read answers default). That read also lifts the earlier
// Plan reading in the heartbeat. The message strings below predate #152 and are kept as they were.
test("after a hook event, a plan hint refuses busy delivery, and a default hint delivers only on the hook's own fresh mode read, which lifts an earlier Plan reading", async () => {
  for (const [read, hint] of [[true, "default"], [false, "plan"]]) {
    const thread = threadDouble({ observation: { reason: read ? "plan" : null, observed: { status: "idle", stopped: false, plan: read } } })
    const r = await rig({ thread, handlers: { pending: () => ({ messages: ["m1"] }) } })
    await r.begin()
    await r.clock.advance(30_000) // the tick reads the thread
    assert.equal(r.receiver.state(), read ? "plan" : null, `the read decides while nothing newer arrived (${hint})`)
    r.worker.log.length = 0
    const hook = await r.op(turn({ permission_mode: hint }))
    assert.equal(r.receiver.state(), hint === "plan" ? "plan" : "busy", `the hint decides once the hook event discarded the read (${hint})`)
    assert.equal(r.worker.ops("heartbeat").at(-1).state.plan_mode, hint === "plan", `heartbeat (${hint})`)
    assert.equal(r.worker.ops("claim").length, hint === "plan" ? 0 : 1, `claims (${hint})`)
    if (hint === "plan") assert.deepEqual(hook.sent, [{ context: null }])
    else assert.match(hook.sent[0].context, /"id":"m1"/)
  }
})

// ---- Plan Mode during a running turn (#152) -----------------------------------------------------------------------
// Every output during a running turn needs a read of the collaboration mode that its own hook took after the event arrived,
// right before the claim (and before a receipts notice: receiver-receipts.test.js). Only a confirmed mode that is not Plan
// Mode lets it out; the hook's `permission_mode` hint can only refuse.

const DELIVERED = /"id":"00000000-0000-4000-8000-000000000001"/

test("the app-server says Plan Mode while the hook says default: no claim, no printed batch, nothing settled", async () => {
  const thread = threadDouble({ mode: { plan: true } })
  const r = await rig({ thread, handlers: deliverable() })
  await r.begin()
  const hook = await r.op(turn())
  assert.deepEqual(r.worker.ops("claim"), [], "nothing is claimed")
  assert.deepEqual(r.worker.ops("settle"), [], "and nothing is settled")
  assert.deepEqual(hook.sent, [{ context: null }], "the hook is answered with nothing")
  assert.equal(thread.modeReads.length, 1, "after the pending answer, one read of the mode")
  assert.deepEqual(r.worker.ops("pending").length, 1)
})

// The mode read gates chat content. A binding announcement carries none, so a hook in Plan Mode with nothing else to
// carry still outputs a binding whose write is not confirmed yet, as session start does.
test("a binding still to be announced goes out alone when the hook's read confirms Plan Mode", async () => {
  const thread = threadDouble({ mode: { plan: true } })
  const r = await rig({ thread, handlers: deliverable() })
  await r.op({ op: "start", wait_ms: 5000 }, hookDouble({ events: r.events, receipt: "failed" }))
  const reads = thread.modeReads.length
  const hook = await r.op(turn())
  assert.equal(thread.modeReads.length, reads + 1, "the hook takes its own read of the mode")
  assert.deepEqual(r.worker.ops("claim"), [], "nothing is claimed")
  assert.deepEqual(r.worker.ops("settle"), [], "and nothing is settled")
  assert.equal(hook.sent.length, 1)
  assert.match(hook.sent[0].context ?? "", /^SessionYard is available/, "the binding goes out")
  assert.equal(hook.sent[0].context.includes(uid(1)), false, "and nothing else")
})

test("a hook's mode read that confirms Plan Mode, while the published state is not Plan Mode, is reported at once", async () => {
  const thread = threadDouble({ mode: { plan: true } })
  const r = await rig({ thread, handlers: deliverable() })
  await r.begin()
  const hook = await r.op(turn())
  assert.deepEqual(hook.sent, [{ context: null }])
  await settle()
  const beats = r.worker.ops("heartbeat").map(entry => entry.state.plan_mode)
  assert.deepEqual(beats, [false, true], "the hook's report says what the hint said, then the read's Plan Mode goes out, with no tick")
})

// A bind can bind the thread while a claim that the hint alone allowed is out: a heartbeat tick binds again, and reads
// nothing while the session is busy. The hint is then stale for a thread whose mode can be read, and no read was taken.
test("a claim that the hint allowed while the thread was unbound hands nothing when a bind has bound the thread since", async () => {
  let bind = { status: "stale_binding" }
  let open
  const thread = threadDouble({ bind: () => bind, mode: { plan: true } })
  const r = await rig({ thread, handlers: deliverable({ claim: fields => new Promise(resolve => { open = () => resolve({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(id => validRow(id)) }) }) }) })
  await r.begin()
  await r.clock.advance(29_000) // the tick at 30 s is close
  const pending = r.op(turn()) // the hint says default, and the thread is unbound: no read
  await settle()
  assert.equal(typeof open, "function", "the claim is out")
  assert.deepEqual(thread.modeReads, [])
  bind = { status: "bound" }
  await r.clock.advance(1_000) // the tick binds the thread, and reads nothing: the session is busy
  assert.equal(thread.calls.filter(call => call === "bind").length, 2)
  open()
  const hook = await pending
  assert.deepEqual(hook.sent, [{ context: null }], "nothing is handed")
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "deferred", reason: "unknown" }])
})

test("a mode read that fails, answers malformed or cannot tell the mode holds the output: the hook is answered, and the worker keeps serving", async () => {
  for (const [label, answer] of [
    ["a read that throws", () => Promise.reject(new Error("APP_SERVER_CLOSED"))],
    ["a read that throws at once", () => { throw new Error("boom") }],
    ["a mode that is not a boolean", () => ({ plan: "plan" })],
    ["no answer object", () => null],
    ["an unknown mode", () => ({ plan: null })],
  ]) {
    let reads = 0
    const thread = threadDouble({ mode: options => (++reads === 1 ? answer(options) : { plan: false }) })
    const r = await rig({ thread, handlers: deliverable() })
    await r.begin()
    const held = await r.op(turn())
    assert.deepEqual(r.worker.ops("claim"), [], `${label}: nothing is claimed`)
    assert.deepEqual(r.worker.ops("settle"), [], `${label}: nothing is settled`)
    assert.deepEqual(held.sent, [{ context: null }], `${label}: the hook is answered`)
    assert.equal(r.receiver.state(), "busy", `${label}: chat stays on`)
    const next = await r.op(turn({ event: "tool" }))
    assert.match(next.sent[0].context, DELIVERED, `${label}: the next hook's read confirms the mode, and it delivers`)
    assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "handed", reason: null }], label)
  }
})

test("a mode read that does not answer in time holds the output: it ends 2.5 s before the hook's deadline, at most 3 s", async () => {
  for (const [patience, bound] of [[6_000, 3_000], [4_000, 1_500]]) {
    let reads = 0
    const thread = threadDouble({ mode: () => (++reads === 1 ? new Promise(() => {}) : { plan: false }) })
    const r = await rig({ thread, handlers: deliverable() })
    await r.begin()
    let answered = false
    const pending = r.op(turn({ patience_ms: patience })).then(hook => { answered = true; return hook })
    await settle()
    assert.deepEqual(thread.modeReads, [{ ms: bound }], `patience ${patience}: the read's time`)
    await r.clock.advance(bound - 1)
    assert.equal(answered, false, `patience ${patience}: still waiting for the read`)
    await r.clock.advance(1)
    const hook = await pending
    assert.deepEqual(hook.sent, [{ context: null }], `patience ${patience}: answered with nothing at the bound`)
    assert.deepEqual(r.worker.ops("claim"), [], `patience ${patience}`)
    const next = await r.op(turn({ event: "tool" }))
    assert.match(next.sent[0].context, DELIVERED, `patience ${patience}: the worker keeps serving`)
  }
})

// The timer that ends a read and the read's answer race: an answer handled before the timer, though the read's time is over,
// is as late as one that comes after it. 3.2 s into a 6 s patience a claim would still have its margin.
test("a mode answer that comes after the read's time, before its timer runs, holds the output and is not recorded", async () => {
  for (const [label, answer] of [["default", { plan: false }], ["Plan Mode", { plan: true }]]) {
    let late = 0
    let reads = 0
    const thread = threadDouble({ mode: () => { if (++reads > 1) return { plan: false }; late = 3_200; return answer } })
    const r = await rig({ thread, handlers: deliverable(), skew: () => late })
    await r.begin()
    const hook = await r.op(turn())
    assert.deepEqual(thread.modeReads, [{ ms: 3_000 }], label)
    assert.deepEqual(r.worker.ops("claim"), [], `${label}: a late answer allows nothing`)
    assert.deepEqual(hook.sent, [{ context: null }], label)
    await r.clock.advance(30_000)
    assert.equal(r.worker.ops("heartbeat").at(-1).state.plan_mode, false, `${label}: and it is not the heartbeat's reading`)
  }
})

test("a later read that confirms another mode, taken after a new hook event, lifts the block, and the delivery goes out", async () => {
  let plan = true
  const thread = threadDouble({ mode: () => ({ plan }) })
  const r = await rig({ thread, handlers: deliverable() })
  await r.begin()
  const first = await r.op(turn())
  assert.deepEqual(r.worker.ops("claim"), [], "Plan Mode: nothing claimed")
  assert.deepEqual(first.sent, [{ context: null }])
  plan = false
  const reads = thread.modeReads.length
  const second = await r.op(turn({ event: "tool" }))
  assert.equal(r.worker.ops("claim").length, 1, "the next hook claims")
  assert.match(second.sent[0].context, DELIVERED)
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "handed", reason: null }])
  assert.equal(thread.modeReads.length - reads, 2, "a read that lifts the Plan reading before the state report, then the claim's own")
})

test("the heartbeat's plan_mode follows the newest read that confirmed the mode: a hint, an unknown mode or a failed read does not lift it", async () => {
  let mode = { plan: true }
  const thread = threadDouble({ mode: () => mode })
  const r = await rig({ thread, handlers: deliverable() })
  await r.begin()
  await r.op(turn()) // its read finds Plan Mode
  await r.clock.advance(30_000) // the tick reports it
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
  for (const [label, answer] of [["an unknown mode", { plan: null }], ["a failed read", null]]) {
    mode = answer
    await r.op(turn({ event: "tool" })) // the hook says default
    await r.clock.advance(30_000)
    assert.equal(r.worker.ops("heartbeat").at(-1).state.plan_mode, true, label)
  }
  assert.deepEqual(r.worker.ops("claim"), [])
  mode = { plan: false }
  const hook = await r.op(turn({ event: "tool" }))
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false }, "a newer read lifts it")
  assert.match(hook.sent[0].context, DELIVERED)
  // A hint that says plan reports Plan Mode again, over a read that a hook event before it took.
  await r.op(turn({ event: "tool", permission_mode: "plan" }))
  assert.equal(r.worker.ops("heartbeat").at(-1).state.plan_mode, true)
})

test("a read taken before the hook event cannot authorize that hook's output: another turn's mode is not this turn's", async () => {
  // A read that finished before the hook: the tick found the idle thread clear, in default mode.
  const thread = threadDouble({ mode: { plan: null } })
  const r = await rig({ thread, handlers: deliverable() })
  await r.begin()
  await r.op({ op: "stop", permission_mode: "default" })
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), null, "the tick's read found the thread idle and not in Plan Mode")
  const hook = await r.op(turn())
  assert.deepEqual(r.worker.ops("claim"), [], "the earlier read authorizes nothing, and the hook's own read could not tell")
  assert.deepEqual(hook.sent, [{ context: null }])

  // A read that started before the hook and lands after it, in default mode.
  let release
  const slow = threadDouble({
    observation: () => new Promise(resolve => { release = () => resolve(IDLE) }),
    mode: () => new Promise(resolve => setImmediate(() => { release?.(); resolve({ plan: null }) })),
  })
  const s = await rig({ thread: slow, handlers: deliverable() })
  await s.begin()
  await s.op({ op: "stop", permission_mode: "default" })
  await s.clock.advance(30_000) // the tick's read starts, and is still out
  const late = await s.op(turn())
  await settle()
  assert.deepEqual(s.worker.ops("claim"), [], "a read in default mode that landed during the hook's own read authorizes nothing")
  assert.deepEqual(late.sent, [{ context: null }])
})

// A regression pin, not a test of the change: it holds before the change and after it.
test("without a control socket nothing is read, and the hook's hint decides, as before", async () => {
  const r = await rig({ handlers: deliverable() })
  await r.begin()
  assert.match((await r.op(turn())).sent[0].context, DELIVERED)
  r.worker.log.length = 0
  assert.deepEqual((await r.op(turn({ permission_mode: "plan" }))).sent, [{ context: null }])
  assert.deepEqual(r.worker.ops("claim"), [])
})

// Before the first user message codex-cli 0.171.0 refuses the resume and the turns list, so the read is unknown: Plan Mode
// is not known, and the thread is not idle. That is no child and no failure: chat stays on, and a later read decides.
test("a read before the first user message is unknown: the heartbeat says so, and chat stays on", async () => {
  let observation = { reason: "unknown", observed: { status: "idle", stopped: false, plan: null } }
  const thread = threadDouble({ observation: () => observation })
  const r = await rig({ thread })
  await r.op({ op: "start", wait_ms: 5000, permission_mode: "default" })
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), "unknown")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  assert.equal(r.worker.state.stops, 0, "the worker is not stopped")
  observation = IDLE
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), null, "the next read decides")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

// ---- a read and a bind that are out when something newer arrives -----------------------------------------------

// A rejoin's bind that leaves the thread unbound (the provider changed) drops the answer held in `observed`: the state and the
// heartbeat follow the hooks at once, with no hook event in between to discard it.
test("a bind that leaves the thread unbound drops the read's answer: state and heartbeat follow the hooks at once, with no hook event", async () => {
  let answer = { status: "bound" }
  let refuse = false
  const thread = threadDouble({ bind: () => answer, observation: reading("stopped", { stopped: true }) })
  const r = await rig({ thread, handlers: { heartbeat: () => (refuse ? { refused: "STALE_INSTANCE" } : {}) } })
  await idleSession(r)
  await r.clock.advance(30_000) // the tick reads: interrupted
  assert.equal(r.receiver.state(), "stopped")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
  answer = { status: "stale_binding" }
  refuse = true
  await r.clock.advance(30_000) // the next tick reads, then finds the lease gone: the worker is retired
  assert.equal(r.worker.state.stops, 1)
  refuse = false
  await r.clock.advance(3750) // the rejoin binds: the provider changed, so the thread joins unbound
  assert.equal(r.worker.bootIds.length, 2)
  assert.equal(r.receiver.state(), null, "the hooks said idle: no hook event came, and the read is gone")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
})

// A read that refuses moves the epoch, so the older read that lands after it does not replace it.
test("an idle read that started before a refusing read and lands after it does not replace it", async () => {
  let release
  let reads = 0
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(IDLE) }) : reading("stopped", { stopped: true })) })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000) // the first read starts and stays out
  await r.clock.advance(30_000) // the second starts and answers: interrupted
  assert.equal(r.receiver.state(), "stopped")
  release() // the first one answers idle, and no hook event has made it stale
  await settle()
  assert.equal(r.receiver.state(), "stopped", "the older read is not the newest word on the thread")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
})

test("a default-mode read that started before a Plan Mode read and lands after it does not replace it", async () => {
  let release
  let reads = 0
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(IDLE) }) : reading("plan", { plan: true })) })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000) // the first read starts and stays out
  await r.clock.advance(30_000) // the second starts and answers: Plan Mode
  assert.equal(r.receiver.state(), "plan")
  release() // the first one answers default mode, and no hook event has made it stale
  await settle()
  assert.equal(r.receiver.state(), "plan", "the older read is not the newest word on the thread")
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
})

// The heartbeat's reading is ordered by when the read started, not by whether it was kept: a read that started later and
// could not tell the mode drops no mode that an earlier one confirmed.
test("a heartbeat read that confirms Plan Mode after a later-started read could not tell the mode is still the heartbeat's reading", async () => {
  let release
  let reads = 0
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(reading("plan", { plan: true })) }) : reading("unknown", { plan: null })) })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000) // the first read starts and stays out
  await r.clock.advance(30_000) // the second starts and answers: the mode is not known
  assert.equal(r.worker.ops("heartbeat").at(-1).state.plan_mode, false)
  release() // the first one answers Plan Mode
  await settle()
  await r.clock.advance(30_000)
  assert.equal(r.worker.ops("heartbeat").at(-1).state.plan_mode, true, "the unknown answer dropped nothing")
})

// A read that was overtaken is dropped and moves nothing, so its refusal cannot make a newer read stale: only a kept refusal
// moves the epoch.
test("a read that a session start overtook and that refuses does not make the newer read stale", async () => {
  const releases = []
  const thread = threadDouble({ observation: () => new Promise(resolve => { releases.push(resolve) }) })
  const r = await rig({ thread })
  await idleSession(r)
  await r.clock.advance(30_000) // the first read is out
  await r.op({ op: "start", wait_ms: 5000 }) // a session start overtakes it
  await r.clock.advance(30_000) // the second read is out, and began after the start
  assert.equal(releases.length, 2)
  releases[0](reading("stopped", { stopped: true })) // the overtaken read refuses: dropped, and it moves nothing
  await settle()
  releases[1](IDLE)
  await settle()
  assert.equal(r.receiver.state(), null, "the newer read is kept")
})

// Reads can overlap: one that is slow is still out when the next tick reads. Only the newest read that started is kept, so the
// older one, landing late with an answer of its own, neither replaces the newer one nor makes it stale.
test("an older read that lands after a newer one started is dropped, and the newer one's Plan Mode or child answer applies", async () => {
  const UNKNOWN = { reason: "unknown", observed: { status: "unknown", stopped: false, plan: null } }
  const CHILD = { reason: "child", observed: { status: "unknown", stopped: false, plan: null } }
  for (const [newer, expected] of [[reading("plan", { plan: true }), "plan"], [CHILD, "offline"]]) {
    const releases = []
    const thread = threadDouble({ observation: () => new Promise(resolve => { releases.push(resolve) }) })
    const r = await rig({ thread })
    await idleSession(r)
    await r.clock.advance(30_000) // the older read is out
    await r.clock.advance(30_000) // the newer read starts
    assert.equal(releases.length, 2)
    releases[0](UNKNOWN) // the older one lands first, after the newer one started
    await settle()
    assert.equal(r.receiver.state(), null, "the older read is dropped: it did not set unknown")
    releases[1](newer)
    await settle()
    assert.equal(r.receiver.state(), expected, `the newer read applies (${expected})`)
    if (expected === "offline") assert.equal(r.worker.state.stops, 1, "the child answer ended chat")
  }
})

// ---- a retired worker's tick commits nothing -----------------------------------------------------------------------

const STOPPED = reading("stopped", { stopped: true })

// The old worker's tick is reading the thread when the worker is retired by the next tick's refused heartbeat (no hook
// event, so the read is still current when it comes back). The replacement's join is held open.
async function retiredTick(first = STOPPED) {
  let release
  let reads = 0
  let refuse = false
  let open
  const second = { promise: new Promise(resolve => { open = resolve }) }
  const thread = threadDouble({ observation: () => (++reads === 1 ? new Promise(resolve => { release = () => resolve(first) }) : IDLE) })
  const r = await rig({ thread, gate: boot => (boot === 2 ? second : undefined), handlers: { heartbeat: () => (refuse ? { refused: "STALE_INSTANCE" } : {}) } })
  await idleSession(r)
  await r.clock.advance(30_000) // the tick starts and waits on its read
  assert.equal(reads, 1)
  refuse = true
  await r.clock.advance(30_000) // the next tick reads, finds the lease gone on its heartbeat: the worker is retired
  assert.equal(r.worker.state.stops, 1)
  refuse = false
  await r.clock.advance(3750) // the rejoin starts, and its join stays open
  assert.equal(r.worker.bootIds.length, 2)
  return { r, release: () => release(), open: () => open(), reads: () => reads }
}

test("a retired tick's read that comes back before the replacement has read anything leaves the state it found", async () => {
  const { r, release, open } = await retiredTick()
  release()
  await settle()
  assert.equal(r.receiver.state(), null, "the old read's stopped is not the replacement's state")
  open()
  await settle()
  assert.deepEqual(lastBeat(r), CLEAR_BEAT, "the replacement's first heartbeat does not carry it")
  await r.clock.advance(30_000)
  assert.equal(r.receiver.state(), null)
  assert.deepEqual(lastBeat(r), CLEAR_BEAT)
})

test("a retired tick's read that shows Plan Mode comes back late and leaves the replacement nothing of it", async () => {
  const { r, release, open } = await retiredTick(reading("plan", { plan: true }))
  release()
  await settle()
  assert.equal(r.receiver.state(), null, "the old read's Plan Mode is not the replacement's")
  open()
  await settle()
  assert.deepEqual(lastBeat(r), CLEAR_BEAT, "the replacement's first heartbeat does not carry it")
})

test("a retired tick's read that comes back after the replacement has read leaves the replacement's reading", async () => {
  const { r, release, open, reads } = await retiredTick()
  open()
  await settle()
  await r.clock.advance(30_000) // the replacement's own tick reads, and finds the thread clear
  assert.equal(reads(), 3)
  assert.equal(r.receiver.state(), null)
  release() // the old read lands last
  await settle()
  assert.equal(r.receiver.state(), null, "it overwrote nothing: no stopped, no refusal, no new generation")
  await r.clock.advance(30_000)
  assert.deepEqual(lastBeat(r), CLEAR_BEAT)
})
