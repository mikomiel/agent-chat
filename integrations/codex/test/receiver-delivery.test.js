import test from "node:test"
import assert from "node:assert/strict"
import { CHAT_PREFIX, MAX_BINDING_BYTES, MAX_OUTPUT_BYTES } from "../lib/channel.js"
import { DELIVERY_OFF_NOTICE } from "../lib/notice.js"
import { row, uid, validRow, ADMITTED, bytes, settle, hookDouble, rig, turn, deliverable, idleSession, wakeDouble } from "./receiver-doubles.js"

test("a prompt event reports busy and delivers a claimed batch before it settles handed", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
  await r.begin()
  const hook = await r.op(turn(), hookDouble({ events: r.events }))
  assert.deepEqual(r.events, ["heartbeat:busy", "pending", "claim", "status", "write", "receipt", "settle:handed"])
  assert.deepEqual(r.worker.ops("heartbeat")[0].state, { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false })
  const [frame] = hook.sent
  assert.equal(frame.ack, true)
  assert.ok(frame.context.startsWith(CHAT_PREFIX))
  assert.match(frame.context, /"id":"m1"/)
  assert.doesNotMatch(frame.context, /body of m1/, "metadata only by default")
  assert.equal(hook.sent.length, 1)
  assert.deepEqual(r.worker.ops("settle")[0], { op: "settle", attempt: "attempt-1", result: { outcome: "handed", reason: null } })
})

test("a tool event delivers the same way, with bodies when the config asks for them", async () => {
  const id = uid(1)
  const r = await rig({
    handlers: {
      pending: () => ({ messages: [id], sizes: { [id]: 12 } }),
      claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, admitted_at: ADMITTED, messages: fields.messages.map(value => validRow(value)) }),
    },
    config: { noticeBodies: true },
  })
  await r.begin()
  const hook = await r.op(turn({ event: "tool" }))
  assert.match(hook.sent[0].context, new RegExp(`body of ${id}`))
  assert.equal(r.worker.ops("pending")[0].bodies, true)
  assert.equal(r.worker.ops("claim")[0].bodies, true)
})

test("an unannounced binding and a notice share one output under the 6,000-byte cap", async () => {
  const ids = Array.from({ length: 16 }, (_, index) => uid(index + 1))
  const sizes = Object.fromEntries(ids.map(id => [id, 15_000]))
  const r = await rig({
    handlers: {
      pending: () => ({ messages: ids, sizes }),
      claim: fields => ({
        dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, admitted_at: ADMITTED,
        messages: fields.messages.map(id => validRow(id, { body: "€".repeat(5000) })),
      }),
    },
    config: { noticeBodies: true },
  })
  const hook = await r.op(turn())
  const [frame] = hook.sent
  assert.ok(frame.context.startsWith("SessionYard is available to this session."), "the binding leads")
  assert.ok(frame.context.includes(CHAT_PREFIX))
  assert.ok(bytes(frame.context) <= MAX_OUTPUT_BYTES, `${bytes(frame.context)} bytes`)
  assert.ok(r.worker.ops("claim")[0].messages.length < ids.length, "the claim is the prefix one notice can carry")
  assert.equal(r.worker.ops("settle")[0].result.outcome, "handed")
})

test("the worst announcement and the worst prefix still leave a notice its room", async () => {
  // The longest binding the receiver will announce, a delivery line and the widest metadata row.
  const limit = MAX_OUTPUT_BYTES - MAX_BINDING_BYTES - bytes("\n\n") - bytes(CHAT_PREFIX)
  assert.ok(limit >= 3_800, `${limit} bytes are left for the notice`)
})

test("a batch that cannot fit even as metadata is deferred and never handed", async () => {
  const rows = Array.from({ length: 16 }, (_, index) => `m${index}-${"c".repeat(600)}`)
  const r = await rig({ handlers: { pending: () => ({ messages: rows }) } })
  await r.begin()
  const hook = await r.op(turn())
  assert.deepEqual(hook.sent, [{ context: null }], "nothing is written to the model")
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "offline" })
})

// Issue #156: a hook of the old process waits on one request while a new process resumes the session and prompts. The state is
// busy again, so only the start generation says that the text would reach the context that is ending.
test("a batch is not written to a hook that arrived before a resume, and the new process is offered it", async () => {
  const requests = ["pending", "claim", "status"]
  for (const held of requests) {
    let release
    const calls = { ...deliverable(), status: () => ({ muted: false }) }
    const first = calls[held]
    const r = await rig({ handlers: { ...calls, [held]: fields => (release ? first(fields) : new Promise(resolve => { release = () => resolve(first(fields)) })) } })
    await r.begin()
    const old = r.op(turn({ event: "tool", owner_pid: 4242 }))
    await settle()
    assert.equal(typeof release, "function", held)
    await r.op({ op: "start", wait_ms: 0, owner_pid: 5151, permission_mode: "default" })
    await r.op(turn({ owner_pid: 5151 })) // finds the worker busy with the old hook's request
    release()
    assert.deepEqual((await old).sent, [{ context: null }], `${held}: nothing reaches the old process`)
    const settled = held === "pending" ? [] : [{ outcome: "failed", reason: "native_unavailable" }] // before the claim no attempt is spent
    assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), settled, held)
    const next = await r.op(turn({ event: "tool", owner_pid: 5151 }))
    assert.ok(next.sent[0].context.includes(uid(1)), `${held}: the new process receives it`)
  }
})

test("a write the hook refused settles failed, never handed", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
  await r.begin()
  await r.op(turn(), hookDouble({ events: r.events, receipt: "refused" }))
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "failed", reason: "native_unavailable" })
})

test("a write that failed or went unconfirmed settles uncertain, never handed", async () => {
  for (const hook of [
    hookDouble({ receipt: "failed" }),
    hookDouble({ answer: false }),
    hookDouble({ sendOk: false }),
  ]) {
    const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
    await r.begin()
    await r.op(turn(), hook)
    assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "uncertain", reason: "transport_ambiguous" })
  }
})

// The hook waits for one reply, and the state report that comes first spends the same time: the deadline is taken when the
// request arrives, so a heartbeat that used up the hook's patience leaves no claim behind it.
test("a slow heartbeat leaves no time for the hook, so no claim starts, and one that leaves time does not stop it", async () => {
  for (const [took, claims] of [[5000, 0], [1000, 1]]) {
    let skewMs = 0
    const r = await rig({ skew: () => skewMs, handlers: { pending: () => ({ messages: ["m1"] }), heartbeat: () => { skewMs += took; return {} } } })
    await r.begin()
    const hook = await r.op(turn())
    assert.equal(r.worker.ops("heartbeat").length, 1, `the turn reported its state first (${took} ms)`)
    assert.equal(r.worker.ops("claim").length, claims, `claims after a ${took} ms heartbeat`)
    if (!claims) {
      assert.deepEqual(r.worker.ops("pending"), [], "not even the pending read")
      assert.deepEqual(r.worker.ops("settle"), [], "nothing to settle")
      assert.deepEqual(hook.sent, [{ context: null }])
    }
  }
})

// The budget is the time in which the hook can still use a grant (integrations/README.md, "Claim budget"). A wake has no hook:
// its bound is the worker's own request deadline.
test("a claim carries the time that is left for its grant, and only to a worker that names claim-budget", async () => {
  for (const [capabilities, forHook, forWake] of [[["claim-budget"], 5000, 20_000], [["receipts-cancel"], undefined, undefined]]) {
    let skewMs = 0
    const r = await rig({ capabilities, skew: () => skewMs, handlers: { pending: () => { skewMs += 1000; return { messages: ["m1"] } } } })
    await r.begin()
    await r.op(turn())
    assert.equal(r.worker.ops("claim")[0].budget_ms, forHook, "6 s of patience, less the second the pending read took")
    const woken = await rig({ capabilities, handlers: deliverable(), thread: wakeDouble() })
    await idleSession(woken)
    await woken.clock.advance(2000)
    assert.equal(woken.worker.ops("claim")[0].budget_ms, forWake)
  }
})

// The margin holds right before the claim, not only when the candidates arrive: time that the mode read and the packing take
// counts too. The double takes its time when the packing reads the sizes.
test("a hook whose time runs out while it packs its candidates starts no claim", async () => {
  for (const [took, claims] of [[4000, 0], [3000, 1]]) {
    let skewMs = 0
    const r = await rig({ skew: () => skewMs, config: { noticeBodies: true }, handlers: {
      pending: () => ({ messages: [uid(1)], retry: false, get sizes() { skewMs = took; return { [uid(1)]: 10 } } }),
      claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, admitted_at: ADMITTED, messages: fields.messages.map(id => validRow(id)) }),
    } })
    await r.begin()
    const hook = await r.op(turn())
    assert.equal(skewMs, took, "the packing took the time")
    assert.equal(r.worker.ops("claim").length, claims, `claims after ${took} ms of packing, with 6 s of patience and a 2.5 s margin`)
    if (!claims) {
      assert.deepEqual(r.worker.ops("settle"), [], "nothing to settle")
      assert.deepEqual(hook.sent, [{ context: null }])
    }
  }
})

// What happens to a batch that was claimed and then never sent: the hook was gone, or its time was up, before the write.
// Nothing reached its output, so the batch is not handed and the ledger can offer it again (failed), never uncertain.
test("a hook that is gone, or out of time, before the write settles failed and retryable, not uncertain", async () => {
  const gone = hookDouble()
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }), status: () => { gone.close(); return { muted: false } } } })
  await r.begin()
  await r.op(turn(), gone)
  assert.deepEqual(gone.sent, [], "nothing was sent to the hook")
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "failed", reason: "native_unavailable" })
  let skewMs = 0
  const late = await rig({ skew: () => skewMs, handlers: { pending: () => ({ messages: ["m1"] }), status: () => { skewMs += 6500; return { muted: false } } } })
  await late.begin()
  const hook = await late.op(turn())
  assert.equal(hook.sent.some(frame => typeof frame.context === "string" && frame.context.includes("m1")), false, "the notice was not sent past the hook's time")
  assert.deepEqual(late.worker.ops("settle")[0].result, { outcome: "failed", reason: "native_unavailable" })
})

// The claim can take long, and the hook can go or run out of time meanwhile. That is asked as soon as the grant is in: a hook
// that cannot be written to makes no status request, and the batch settles failed (offered again), never uncertain, even
// when the reservation has also run short by then.
test("a claim that comes back after the hook went, or after its time, asks for no status and settles failed, not uncertain", async () => {
  for (const [label, took, close] of [["gone", 0, true], ["out of time", 6500, false], ["gone with the reservation used up", 29_800, true]]) {
    let skewMs = 0
    const hook = hookDouble()
    const r = await rig({ skew: () => skewMs, handlers: {
      pending: () => ({ messages: ["m1"] }),
      claim: fields => { skewMs += took; if (close) hook.close(); return { dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(row) } },
    } })
    await r.begin()
    await r.op(turn(), hook)
    assert.deepEqual(r.worker.ops("status"), [], `no status request (${label})`)
    assert.equal(hook.sent.some(frame => typeof frame.context === "string" && frame.context.includes("m1")), false, `nothing written (${label})`)
    assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "failed", reason: "native_unavailable" }], label)
  }
})

test("a hook that goes while the status request uses up the reservation settles failed, not uncertain", async () => {
  let skewMs = 0
  const hook = hookDouble()
  const r = await rig({ skew: () => skewMs, handlers: { pending: () => ({ messages: ["m1"] }), status: () => { skewMs += 29_800; hook.close(); return { muted: false } } } })
  await r.begin()
  await r.op(turn({ patience_ms: 30_000 }), hook)
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "failed", reason: "native_unavailable" }])
})

// The hook is asked once more right before the write: the status request can come back just in time and the notice be
// rendered after the hook's time ran out. Nothing is sent then, and the batch is offered again.
test("a notice that is ready only after the hook's time ran out is not sent, and settles failed", async () => {
  let skewMs = 0
  let afterStatus = 0
  const r = await rig({ skew: () => (afterStatus > 0 && ++afterStatus > 3 ? skewMs + 2000 : skewMs), handlers: {
    pending: () => ({ messages: ["m1"] }),
    status: () => { skewMs += 5900; afterStatus = 1; return { muted: false } }, // 100 ms before the 6-second deadline
  } })
  await r.begin()
  const hook = await r.op(turn())
  assert.equal(r.worker.ops("status").length, 1)
  assert.equal(hook.sent.some(frame => typeof frame.context === "string" && frame.context.includes("m1")), false, "nothing was sent")
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "failed", reason: "native_unavailable" }])
})

// Right before the write, a hook that is gone or out of time comes first: nothing can be written to it, so the batch is
// not handed and is offered again, even when the reservation ran out too.
test("right before the write, a hook out of time settles failed even when the reservation ran out too", async () => {
  let skewMs = 0
  let afterStatus = 0
  const r = await rig({ skew: () => (afterStatus > 0 && ++afterStatus > 3 ? skewMs + 30_000 : skewMs), handlers: {
    pending: () => ({ messages: ["m1"] }),
    status: () => { skewMs += 5900; afterStatus = 1; return { muted: false } },
  } })
  await r.begin()
  const hook = await r.op(turn())
  assert.equal(hook.sent.some(frame => typeof frame.context === "string" && frame.context.includes("m1")), false, "nothing was sent")
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "failed", reason: "native_unavailable" }])
})

test("a hook that goes after the status check and before the write gets nothing, and the batch settles failed", async () => {
  let afterStatus = 0
  let hook
  const r = await rig({ skew: () => { if (afterStatus > 0 && ++afterStatus === 3) hook.close(); return 0 }, handlers: {
    pending: () => ({ messages: ["m1"] }),
    status: () => { afterStatus = 1; return { muted: false } },
  } })
  await r.begin()
  hook = hookDouble({ events: r.events })
  await r.op(turn(), hook)
  assert.equal(hook.sent.some(frame => typeof frame.context === "string" && frame.context.includes("m1")), false, "nothing was sent")
  assert.deepEqual(r.worker.ops("settle").map(entry => entry.result), [{ outcome: "failed", reason: "native_unavailable" }])
})

test("Plan Mode is reported and nothing is claimed", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
  await r.begin()
  const hook = await r.op(turn({ permission_mode: "plan" }))
  assert.deepEqual(r.worker.ops("heartbeat")[0].state, { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
  assert.deepEqual(r.worker.ops("pending"), [])
  assert.deepEqual(r.worker.ops("claim"), [])
  assert.deepEqual(hook.sent, [{ context: null }])
  const after = await r.op(turn())
  assert.equal(r.worker.ops("claim").length, 1, "leaving Plan Mode restores delivery at the next event")
  assert.match(after.sent[0].context, /"id":"m1"/)
})

test("a missing or unusable permission mode is unknown and claims nothing", async () => {
  for (const mode of [undefined, "", 7, null]) {
    const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
    await r.begin()
    const hook = await r.op(turn({ permission_mode: mode }))
    assert.equal(r.receiver.state(), "unknown", String(mode))
    assert.deepEqual(r.worker.ops("claim"), [], String(mode))
    assert.deepEqual(hook.sent, [{ context: null }], String(mode))
  }
})

test("a muted session settles deferred and writes nothing", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }), status: () => ({ muted: true }) } })
  await r.begin()
  const hook = await r.op(turn())
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "deferred", reason: "muted" })
  assert.deepEqual(hook.sent, [{ context: null }])
})

test("a reservation too short to write inside is uncertain and asks for no status", async () => {
  const r = await rig({
    handlers: {
      pending: () => ({ messages: ["m1"] }),
      claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 400, messages: fields.messages.map(row) }),
    },
  })
  await r.begin()
  const hook = await r.op(turn())
  assert.deepEqual(r.worker.ops("status"), [])
  assert.deepEqual(r.worker.ops("settle")[0].result, { outcome: "uncertain", reason: "transport_ambiguous" })
  assert.deepEqual(hook.sent, [{ context: null }])
})

test("a refused claim writes nothing and settles nothing", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }), claim: () => ({ refused: "DELIVERY_BLOCKED" }) } })
  await r.begin()
  const hook = await r.op(turn())
  assert.deepEqual(r.worker.ops("settle"), [])
  assert.deepEqual(hook.sent, [{ context: null }])
  assert.equal(r.receiver.state(), "busy", "an ordinary refusal does not end chat")
})

test("a hook that is gone before the claim, or has too little time left, claims nothing", async () => {
  const leaving = hookDouble()
  const gone = await rig({ handlers: { pending: () => { leaving.close(); return { messages: ["m1"] } } } })
  await gone.begin()
  await gone.op(turn(), leaving)
  assert.deepEqual(gone.worker.ops("claim"), [])

  const hurried = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
  await hurried.begin()
  await hurried.op(turn({ patience_ms: 1000 }))
  assert.deepEqual(hurried.worker.ops("claim"), [])
})

test("parallel tool events never stack a second claim behind a slow request", async () => {
  let release
  const r = await rig({ handlers: { pending: () => new Promise(resolve => { release = () => resolve({ messages: [] }) }) } })
  await r.begin()
  const first = hookDouble()
  const firstDone = r.receiver.handle(turn(), first)
  await settle()
  const second = hookDouble()
  await r.receiver.handle(turn(), second)
  assert.deepEqual(second.sent, [{ context: null }], "the second event answers at once")
  assert.equal(r.worker.ops("pending").length, 1)
  release()
  await firstDone
  assert.deepEqual(first.sent, [{ context: null }])
})

test("a stop event reports idle and starts no delivery", async () => {
  const r = await rig({ handlers: { pending: () => ({ messages: ["m1"] }) } })
  await r.begin()
  await r.op(turn())
  r.worker.log.length = 0
  const hook = await r.op({ op: "stop", permission_mode: "default" })
  assert.deepEqual(r.worker.ops("heartbeat")[0].state, { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
  assert.deepEqual(r.worker.ops("pending"), [])
  assert.deepEqual(hook.sent, [{ ok: true }])
})

// Issue #291: the server answers every pending request DELIVERY_DISABLED until its operator turns delivery on.
test("a server with delivery switched off is named to the user once, and a message is delivered after it is turned on", async () => {
  let answer = { refused: "DELIVERY_DISABLED" }
  const r = await rig({ handlers: { pending: () => answer } })
  await r.begin()
  const first = await r.op(turn())
  assert.deepEqual(first.sent, [{ context: null, message: DELIVERY_OFF_NOTICE }], "for the user, not the model")
  assert.deepEqual((await r.op(turn())).sent, [{ context: null }])
  answer = { refused: "STALE_INSTANCE" }
  await r.op(turn())
  await r.clock.advance(10_000)
  assert.equal(r.worker.bootIds.length, 2, "rejoined")
  answer = { refused: "DELIVERY_DISABLED" }
  const rejoined = await r.op(turn())
  assert.match(rejoined.sent[0].context, /SessionYard is available to this session/)
  assert.equal(rejoined.sent[0].message, undefined, "a rejoin does not repeat it")
  answer = { messages: ["m1"] }
  assert.match((await r.op(turn())).sent[0].context, /"id":"m1"/)
  assert.equal(r.worker.ops("settle")[0].result.outcome, "handed")
})
