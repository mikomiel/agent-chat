import test from "node:test"
import assert from "node:assert/strict"
import { rig, turn, uid, hookDouble, deferred, deliverable, idleSession, settle, wakeDouble, WAKE_POLL_MS } from "./receiver-doubles.js"

// ---- the queue wake: `codex queue`, for a session without a control socket ----------------------------------------------

const PROGRAM = "/usr/local/bin/codex"
const config = { codexProgram: PROGRAM }
const pending = (ids = () => [uid(1)], extra = {}) => deliverable({ pending: () => ({ messages: ids() }), ...extra })
const stop = { op: "stop", permission_mode: "default" }

// The command and its mark, as a double of lib/queue-wake.js.
function queueDouble({ stored = false, seen = [] } = {}) {
  const queue = {
    opened: [], sends: 0, rans: 0, marked: stored,
    stored: () => queue.marked,
    seen: () => seen,
    send(transcript, ids) { Object.assign(queue, { transcript, ids, marked: true }); queue.sends += 1; return Promise.resolve() },
    ran() { queue.rans += 1; queue.marked = false },
  }
  return queue
}

test("an idle session is woken by one command: pending and status, no claim and no settle", async () => {
  const queue = queueDouble()
  const r = await rig({ config, queue, handlers: pending() })
  await idleSession(r)
  await r.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(r.events, ["pending", "status"])
  assert.equal(queue.sends, 1)
  const [{ program, sessionId, mark, cwd }] = queue.opened
  assert.deepEqual({ program, sessionId, cwd }, { program: PROGRAM, sessionId: "session-1", cwd: "/tmp/agent-chat-state" })
  assert.match(mark, /^\/tmp\/agent-chat-state\/codex-[0-9a-f]{16}\.wake$/)
  await r.clock.advance(60_000)
  assert.equal(queue.sends, 1, "no second command while the first turn has not shown that it ran")
  assert.equal(r.worker.ops("claim").length, 0)
})

test("queue wake reports wake_ready true while idle or busy and false in Plan Mode", async () => {
  const queue = queueDouble()
  const r = await rig({ config, queue })
  await r.begin()
  await r.op(turn())
  assert.equal(r.worker.ops("heartbeat").at(-1).state.wake_ready, true)
  await r.op(stop)
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, {
    native_state: "idle", stopped: false, plan_mode: false, wake_ready: true,
  })
  await r.op(turn({ permission_mode: "plan" }))
  assert.deepEqual(r.worker.ops("heartbeat").at(-1).state, {
    native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false,
  })
})

test("a mark that another receiver left holds the wake back", async () => {
  const queue = queueDouble({ stored: true })
  const r = await rig({ config, queue, handlers: pending() })
  await idleSession(r)
  await r.clock.advance(20_000)
  assert.equal(queue.sends, 0)
  assert.equal(r.worker.ops("pending").length, 0)
})

test("only the prompt of the queued turn says that it ran", async () => {
  const queue = queueDouble({ stored: true })
  const r = await rig({ config, queue })
  await r.begin()
  await r.op(turn())
  await r.op(stop)
  await r.op(turn({ event: "tool" }))
  assert.equal(queue.rans, 0)
  await r.op(turn({ queued_wake: true }))
  assert.equal(queue.rans, 1)
})

test("the queued turn delivers what is pending through its own prompt hook", async () => {
  const queue = queueDouble()
  const r = await rig({ config, queue, handlers: pending() })
  await idleSession(r)
  await r.clock.advance(WAKE_POLL_MS)
  const hook = await r.op(turn({ queued_wake: true }))
  assert.match(hook.sent[0].context, /SessionYard message\(s\) delivered by the native adapter/)
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "handed", reason: null })
})

test("a message that a woken turn did not take starts no second turn; a new one does", async () => {
  const queue = queueDouble()
  let ids = [uid(1)]
  const r = await rig({ config, queue, handlers: pending(() => ids) })
  await idleSession(r)
  await r.clock.advance(WAKE_POLL_MS)
  queue.ran()
  await r.clock.advance(30_000)
  assert.equal(queue.sends, 1)
  ids = [uid(1), uid(2)]
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(queue.sends, 2)
})

test("a receiver that starts later does not wake again for the messages of the last wake", async () => {
  const queue = queueDouble({ stored: true, seen: [uid(1)] })
  let ids = [uid(1)]
  const r = await rig({ config, queue, handlers: pending(() => ids) })
  await r.begin()
  await r.op(turn({ queued_wake: true }))
  await r.op(stop)
  await r.clock.advance(20_000)
  assert.equal(queue.sends, 0, "the queued turn ran and took nothing, for example while the session was muted")
  ids = [uid(1), uid(2)]
  await r.clock.advance(20_000)
  assert.equal(queue.sends, 1)
  assert.deepEqual(queue.ids, ids)
})

test("no command without a message, while muted, or when the server does not deliver", async () => {
  for (const [name, handlers] of Object.entries({
    "nothing pending": pending(() => []),
    muted: pending(undefined, { status: () => ({ muted: true }) }),
    "mute unknown": pending(undefined, { status: () => ({}) }),
    "status refused": pending(undefined, { status: () => ({ refused: "SERVICE_UNAVAILABLE" }) }),
    "delivery off": pending(undefined, { pending: () => ({ refused: "DELIVERY_DISABLED" }) }),
  })) {
    const queue = queueDouble()
    const r = await rig({ config, queue, handlers })
    await idleSession(r)
    await r.clock.advance(20_000)
    assert.equal(queue.sends, 0, name)
  }
})

test("no command before a Stop, while a turn runs, after an interrupt or in Plan Mode", async () => {
  for (const [name, ops] of Object.entries({
    "a fresh start": [],
    "a running turn": [turn()],
    interrupted: [turn(), { op: "interrupt" }],
    "interrupted, then stopped": [turn(), { op: "interrupt" }, stop],
    "a Stop in Plan Mode": [turn(), { op: "stop", permission_mode: "plan" }],
    "a Stop with no permission mode": [turn(), { op: "stop" }],
    "a restart after a Stop": [turn(), stop, { op: "start", wait_ms: 0, permission_mode: "default" }],
  })) {
    const queue = queueDouble()
    const r = await rig({ config, queue, handlers: pending() })
    await r.begin()
    for (const request of ops) await r.op(request)
    await r.clock.advance(20_000)
    assert.equal(queue.sends, 0, name)
  }
})

test("a hook that arrives while the poll asks stops the command", async () => {
  for (const op of ["pending", "status"]) {
    const gate = deferred()
    let armed = false
    let held = false
    const answer = () => (op === "pending" ? { messages: [uid(1)] } : { muted: false })
    const queue = queueDouble()
    const r = await rig({ config, queue, handlers: pending(undefined, {
      [op]: () => {
        if (!armed || held) return answer()
        held = true
        return gate.promise
      },
    }) })
    await idleSession(r)
    armed = true
    await r.clock.advance(WAKE_POLL_MS)
    assert.equal(held, true)
    const prompt = r.receiver.handle(turn({ patience_ms: 6000 }), hookDouble())
    gate.resolve(answer())
    await settle()
    await prompt
    assert.equal(queue.sends, 0, op)
    assert.equal(r.worker.ops("claim").length, 1, `${op}: the hook waited for the poll and delivered`)
  }
})

test("an answer from before a whole turn stores no wake", async () => {
  const gate = deferred()
  let armed = false
  const queue = queueDouble()
  const r = await rig({ config, queue, handlers: pending(undefined, {
    status: () => {
      if (!armed) return { muted: false }
      armed = false
      return gate.promise
    },
  }) })
  await idleSession(r)
  armed = true
  await r.clock.advance(WAKE_POLL_MS)
  const prompt = r.receiver.handle(turn({ patience_ms: 0 }), hookDouble())
  const stopped = r.receiver.handle(stop, hookDouble())
  gate.resolve({ muted: false })
  await settle()
  await Promise.all([prompt, stopped])
  assert.equal(queue.sends, 0)
})

test("a session end that arrives while the poll asks stops the command, also before its reply is written", async () => {
  for (const op of ["pending", "status"]) {
    const gate = deferred()
    const replied = deferred()
    let armed = false
    const answer = () => (op === "pending" ? { messages: [uid(1)] } : { muted: false })
    const queue = queueDouble()
    const r = await rig({ config, queue, handlers: pending(undefined, { [op]: () => (armed ? gate.promise : answer()) }) })
    await idleSession(r)
    armed = true
    await r.clock.advance(WAKE_POLL_MS)
    const end = r.receiver.handle({ op: "end" }, { ...hookDouble(), send: () => replied.promise })
    gate.resolve(answer())
    await settle()
    assert.equal(queue.sends, 0, op)
    replied.resolve(true)
    await end
  }
})

test("no command once the Codex process is gone", async () => {
  let alive = true
  const queue = queueDouble()
  const r = await rig({ config, queue, handlers: pending(), alive: () => alive })
  await idleSession(r)
  alive = false
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(queue.sends, 0)
})

test("the app-server route wins: with appServer configured no command is opened", async () => {
  const queue = queueDouble()
  const thread = wakeDouble({ route: false })
  const r = await rig({ config, queue, thread, handlers: pending() })
  await idleSession(r)
  await r.clock.advance(20_000)
  assert.deepEqual(queue.opened, [])
  assert.equal(queue.sends, 0)
})

test("without codexProgram an idle session is left alone", async () => {
  const queue = queueDouble()
  const r = await rig({ queue, handlers: pending() })
  await idleSession(r)
  await r.clock.advance(20_000)
  assert.deepEqual(queue.opened, [])
  assert.equal(r.worker.ops("pending").length, 0)
})

test("a session end waits for the command that runs", async () => {
  const command = deferred()
  const queue = queueDouble()
  queue.send = () => { queue.sends += 1; return command.promise }
  const r = await rig({ config, queue, handlers: pending() })
  await idleSession(r)
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(queue.sends, 1)
  await r.op({ op: "end" })
  await settle()
  assert.equal(r.exitCode, undefined)
  command.resolve()
  await settle()
  assert.equal(r.exitCode, 0)
})

test("the command is asked with the session file that the newest Stop named", async () => {
  const queue = queueDouble()
  const r = await rig({ config, queue, handlers: pending() })
  await r.begin()
  await r.op(turn())
  await r.op({ ...stop, transcript_path: "/tmp/rollout.jsonl" })
  await r.clock.advance(WAKE_POLL_MS)
  assert.equal(queue.transcript, "/tmp/rollout.jsonl")
})
