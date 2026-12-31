import nodeTest from "node:test"
import assert from "node:assert/strict"
import { CLIENT_ID_PREFIX, createThread } from "../lib/appserver.js"
import { CHAT_PREFIX, WAKE_PREFIX } from "../lib/channel.js"
import { createReceiver } from "../lib/receiver.js"

// Issue #164: another producer queues submissions and starts turns on the same thread. The producers are independent: they
// share no protocol and have no priority. These tests run the real receiver over the real thread (lib/appserver.js) on one
// manual clock. Two things are replaced: the connection, by a small model of one Codex thread that a foreign producer also
// writes to, and the product's worker, by a double that keeps the ledger's rule. The wire itself is test/appserver.test.js.
const THREAD = "session-1"
const ROOM = "33333333-3333-4333-8333-333333333333"
const HANDED = { outcome: "handed", reason: null }
const DEFERRED = { outcome: "deferred", reason: "busy" }
const UNCERTAIN = { outcome: "uncertain", reason: "transport_ambiguous" }
const WAKE_POLL_MS = 2_000
const WAKE_RETRY_MS = 10_000
// A delivery that never settles fails its test instead of holding the run.
const test = (name, fn) => nodeTest(name, { timeout: 10_000 }, fn)
const uid = number => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`
const settle = async () => {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await new Promise(resolve => setImmediate(resolve))
}

// A manual scheduler: nothing runs until the test advances the clock.
function scheduler() {
  let clock = 1_000_000
  let next = 1
  const timers = new Map()
  const add = (fn, ms, repeat) => { const id = next++; timers.set(id, { fn, at: clock + ms, ms, repeat }); return id }
  return {
    now: () => clock,
    setTimeoutImpl: (fn, ms) => add(fn, ms, false),
    clearTimeoutImpl: id => { timers.delete(id) },
    setIntervalImpl: (fn, ms) => add(fn, ms, true),
    clearIntervalImpl: id => { timers.delete(id) },
    async advance(ms) {
      const end = clock + ms
      for (;;) {
        const due = [...timers.entries()].filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0]
        if (!due) break
        const [id, timer] = due
        clock = timer.at
        if (timer.repeat) timer.at += timer.ms
        else timers.delete(id)
        timer.fn()
        await settle()
      }
      clock = end
      await settle()
    },
  }
}

// The ledger's rule (agent_chat/deliveries.py): a batch is offered again only after `failed` or `deferred`, until three of its
// attempts count (a `busy`, `plan`, `stopped` or `muted` deferral does not), never after `handed` or `uncertain`, and never
// while an attempt is open. `violations` lists every request that breaks it. The backoff between attempts is not modelled.
// `on` runs when an operation is asked, before its answer.
function ledger(ids, on = () => {}) {
  const done = new Set()
  const violations = []
  const claims = []
  const settled = []
  let batch = null // { ids, counted, open }: the newest batch while it can still be offered or settled
  let attempts = 0
  const offer = () => {
    if (batch) return batch.open || batch.counted >= 3 ? [] : batch.ids
    return ids.filter(id => !done.has(id))
  }
  return {
    violations, claims, settled,
    answer(op, fields) {
      on(op, fields)
      if (op === "pending") return { messages: offer() }
      if (op === "claim") {
        const offered = offer()
        claims.push(fields.messages)
        if (!fields.messages.length || !fields.messages.every(id => offered.includes(id))) {
          violations.push({ op, messages: fields.messages })
          return { refused: "DELIVERY_CLOSED" }
        }
        attempts += 1
        batch = { ids: fields.messages, counted: batch ? batch.counted : 0, open: `attempt-${attempts}` }
        return {
          dispatch: true, attempt_id: batch.open, reservation_ms: 30_000,
          messages: fields.messages.map(id => ({
            id, kind: "question", room_id: ROOM, history_after: "1234", body: `body of ${id}`,
            sender_session_id: uid(900), created_at: "2026-01-01T00:00:00+00:00",
          })),
        }
      }
      if (op === "settle") {
        settled.push(fields.result)
        if (!batch || batch.open !== fields.attempt) violations.push({ op, attempt: fields.attempt })
        else if (["failed", "deferred"].includes(fields.result.outcome)) {
          batch.open = null
          if (!["busy", "plan", "stopped", "muted"].includes(fields.result.reason)) batch.counted += 1
        }
        else { for (const id of batch.ids) done.add(id); batch = null }
        return {}
      }
      return op === "status" ? { muted: false } : {}
    },
  }
}

// One Codex thread, as two producers see it. An add on an idle thread starts the turn at the head of the queue, an add on a
// busy one stays queued and drains after the turn, a delete removes only what is still queued, and the items are listed
// newest first, `limit` of them from the cursor. `after(method, fn)` runs `fn` once, right after the next answer to that method.
function nativeThread() {
  const turns = [{ id: "turn-0", status: "completed" }]
  const queue = []
  const items = []
  const added = []
  const methods = []
  const pages = [] // what each item listing asked for, and the cursor it was given
  const once = new Map()
  let running = null
  let sequence = 0
  const push = (clientId, text) => items.push({ turnId: running.id, item: { type: "userMessage", id: `item-${items.length}`, clientId, content: [{ type: "text", text }] } })
  const begin = (clientId, text) => {
    running = { id: `turn-${turns.length}`, status: "inProgress" }
    turns.push(running)
    push(clientId, text)
  }
  const drain = () => {
    if (running || !queue.length) return
    const head = queue.shift()
    begin(head.clientUserMessageId, head.input[0].text)
  }
  const record = () => ({
    id: THREAD, parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai",
    status: { type: running ? "active" : "idle" },
  })
  const submit = params => {
    const submission = { id: `queued-${++sequence}`, ...params }
    queue.push(submission)
    return submission
  }
  const answers = {
    "thread/loaded/list": () => ({ data: [THREAD], nextCursor: null }),
    "thread/read": () => ({ thread: record() }),
    "thread/resume": () => ({ thread: record(), collaborationMode: { mode: "default", settings: {} } }),
    "thread/turns/list": () => ({ data: [turns.at(-1)], nextCursor: null }),
    "thread/queue/add": params => {
      added.push(params)
      const queuedSubmission = submit({ clientUserMessageId: params.clientUserMessageId, input: params.input })
      drain()
      return { queuedSubmission }
    },
    "thread/queue/delete": params => {
      const at = queue.findIndex(entry => entry.id === params.queuedSubmissionId)
      if (at >= 0) queue.splice(at, 1)
      return { deleted: at >= 0 }
    },
    "thread/items/list": params => {
      const from = params.cursor === undefined ? 0 : Number(params.cursor)
      const to = from + params.limit
      const nextCursor = to < items.length ? String(to) : null
      pages.push({ cursor: params.cursor, nextCursor })
      return { data: items.slice().reverse().slice(from, to), nextCursor }
    },
  }
  return {
    added, methods, pages,
    // The foreign producer. `queued` leaves the submission at the head of an idle thread's queue, not drained yet.
    foreign: {
      queued: text => submit({ clientUserMessageId: "foreign:1", input: [{ type: "text", text }] }),
      queue: text => { submit({ clientUserMessageId: "foreign:1", input: [{ type: "text", text }] }); drain() },
      turn: (text, clientId = null) => (running ? push(clientId, text) : begin(clientId, text)), // turn/start: start or steer
      item: (item = {}) => items.push({ turnId: running.id, item: { type: "userMessage", id: `item-${items.length}`, clientId: null, content: [], ...item } }),
    },
    end: () => { running.status = "completed"; running = null; drain() },
    // The wakes of this package that became user turns: the texts of the items, in order.
    ran: () => items.map(entry => entry.item.content[0]?.text ?? "").filter(text => text.startsWith(WAKE_PREFIX)),
    texts: () => items.map(entry => entry.item.content[0]?.text),
    queued: () => queue.map(entry => entry.clientUserMessageId),
    count: method => methods.filter(name => name === method).length,
    after: (method, fn) => once.set(method, fn),
    open: async () => ({
      identity: { path: "/synthetic/app-server.sock", dev: 1, ino: 1 },
      same: () => true,
      close() {},
      async request(method, params) {
        methods.push(method)
        const answer = structuredClone(answers[method](params))
        const fn = once.get(method)
        if (fn && fn() !== false) once.delete(method) // `false` keeps the callback for the next answer
        return answer
      },
    }),
  }
}

function hookDouble() {
  const sent = []
  const queue = []
  const listeners = []
  let closed = false
  return {
    sent,
    get closed() { return closed },
    onClose: fn => listeners.push(fn),
    close() { if (!closed) { closed = true; for (const fn of listeners) fn() } },
    async send(value) {
      if (closed) return false
      sent.push(value)
      if (value.ack === true) queue.push({ op: "done", outcome: "written" })
      return true
    },
    async next() { return queue.shift() ?? null },
  }
}

// A joined session on a bound thread, past its first turn and idle, with `ids` waiting. `on` is called for every request of
// the worker once the session is idle.
async function idleSession(ids, on = () => {}) {
  const clock = scheduler()
  const native = nativeThread()
  let armed = false
  const books = ledger(ids, (op, fields) => { if (armed) on(op, fields, native) })
  const log = []
  let finish
  const closed = new Promise(resolve => { finish = resolve })
  const startProcess = (_config, identity) => ({
    ready: Promise.resolve({
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: ROOM, host: "synthetic-host", harness: "codex", instance_file: `/tmp/agent-chat-state/${identity.bootId}.json`,
    }),
    async request(op, fields = {}) {
      log.push({ op, ...fields })
      return armed || op === "heartbeat" ? books.answer(op, fields) : op === "pending" ? { messages: [] } : {}
    },
    stop() { finish({ code: 0, signal: null }); return closed },
    closed,
  })
  const receiver = createReceiver({
    python: "/usr/bin/python3", directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token", appServer: "unix:///tmp/sessionyard-app-server.sock",
  }, { sessionId: THREAD, ownerPid: 4242 }, {
    startProcess,
    openThread: opts => createThread({ ...opts, open: native.open, sleep: ms => new Promise(resolve => clock.setTimeoutImpl(resolve, ms)) }),
    now: clock.now, wall: clock.now, random: () => 0.5,
    setTimeoutImpl: clock.setTimeoutImpl, clearTimeoutImpl: clock.clearTimeoutImpl,
    setIntervalImpl: clock.setIntervalImpl, clearIntervalImpl: clock.clearIntervalImpl,
    alive: () => true, startTime: () => null,
  })
  void receiver.start()
  await settle()
  const s = {
    clock, native, books, receiver, log,
    shown: [], // the hook outputs that carried a delivery
    async hook(request) {
      const link = hookDouble()
      await receiver.handle(request, link)
      for (const frame of link.sent) if (typeof frame.context === "string" && frame.context.includes(CHAT_PREFIX)) s.shown.push(frame.context)
      return link.sent
    },
    prompt: () => s.hook({ op: "turn", event: "prompt", permission_mode: "default", patience_ms: 6000 }),
    stop: () => s.hook({ op: "stop", permission_mode: "default" }),
    // Nothing of this package is delivered after this point, however the session goes on: idle polls, a turn and its Stop.
    async quiet() {
      const before = [books.claims.length, books.settled.length, native.added.length, s.shown.length]
      await clock.advance(2 * WAKE_RETRY_MS)
      await s.prompt()
      await s.stop()
      await clock.advance(2 * WAKE_RETRY_MS)
      assert.deepEqual([books.claims.length, books.settled.length, native.added.length, s.shown.length], before, "nothing is claimed, settled, queued or shown again")
      assert.deepEqual(books.violations, [])
    },
  }
  await s.hook({ op: "start", wait_ms: 5000 })
  await s.prompt()
  await s.stop()
  armed = true
  s.shown.length = 0
  native.methods.length = 0
  return s
}

test("control: with no other producer the idle wake queues one turn and settles handed once", async () => {
  const s = await idleSession([uid(1)])
  await s.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.native.ran().length, 1)
  s.native.end()
  await s.stop()
  await s.quiet()
})

// ---- a foreign submission or turn that this package's add lands behind ---------------------------------------------------

// Each case puts the foreign work at another point of the wake. The reading never sees it and its prompt hook has not arrived
// yet, so the add goes out, stays queued behind it, and the fence withdraws it.
const BEHIND = [
  ["a submission queued before the read and not drained yet", s => s.native.foreign.queued("foreign")],
  ["a submission queued after the wake's clearing read, not drained yet", s => s.native.after("thread/turns/list", () => { s.native.foreign.queued("foreign") })],
  ["a submission queued after the wake's own last read, not drained yet", s => {
    let reads = 0
    s.native.after("thread/turns/list", () => { reads += 1; if (reads < 2) return false; s.native.foreign.queued("foreign"); return true })
  }],
  ["a submission queued and dispatched after the wake's own last read", s => {
    let reads = 0
    s.native.after("thread/turns/list", () => { reads += 1; if (reads < 2) return false; s.native.foreign.queue("foreign"); return true })
  }],
  ["a turn started while the wake's last mute check is out, after the thread was read, with its prompt hook delayed", (s, at) => { at.status = 2 }],
]
for (const [label, arrange] of BEHIND) {
  for (const route of ["the foreign turn's own prompt hook", "the next wake"]) {
    test(`${label}: the fence withdraws this package's turn, it settles deferred busy, and ${route} delivers the rows once`, async () => {
      const at = { status: 0 }
      let statuses = 0
      const s = await idleSession([uid(1), uid(2)], (op, _fields, native) => {
        if (op === "status" && ++statuses === at.status) native.foreign.turn("foreign")
      })
      arrange(s, at)
      await s.clock.advance(WAKE_POLL_MS)
      assert.deepEqual(s.books.claims, [[uid(1), uid(2)]])
      assert.deepEqual(s.books.settled, [DEFERRED])
      assert.deepEqual(s.native.added.map(entry => entry.clientUserMessageId), [`${CLIENT_ID_PREFIX}attempt-1`])
      assert.equal(s.native.count("thread/items/list"), 0, "a withdrawn turn is not confirmed")
      assert.deepEqual(s.native.queued(), [], "the withdrawn turn is out of the queue, and the foreign one has dispatched")
      assert.deepEqual(s.native.texts(), ["foreign"], "only the foreign turn ran")

      if (route === "the next wake") {
        s.native.end()
        await s.clock.advance(WAKE_RETRY_MS - WAKE_POLL_MS)
        assert.equal(s.books.claims.length, 1, "no other wake inside the back-off")
        await s.clock.advance(WAKE_POLL_MS)
        assert.equal(s.native.ran().length, 1)
        for (const id of [uid(1), uid(2)]) assert.ok(s.native.ran()[0].includes(`"id":"${id}"`))
        assert.deepEqual(s.shown, [])
        s.native.end()
      } else {
        await s.prompt()
        assert.equal(s.shown.length, 1)
        for (const id of [uid(1), uid(2)]) assert.ok(s.shown[0].includes(`"id":"${id}"`))
        assert.deepEqual(s.native.ran(), [])
        s.native.end()
      }
      await s.stop()
      assert.deepEqual(s.books.settled, [DEFERRED, HANDED])
      assert.deepEqual(s.books.claims, [[uid(1), uid(2)], [uid(1), uid(2)]])
      await s.quiet()
    })
  }
}

test("a foreign turn's prompt hook arrives while the wake's last mute check is out: nothing is queued, the wake settles deferred busy, and a later hook delivers the rows once", async () => {
  let statuses = 0
  let early
  const s = await idleSession([uid(1), uid(2)], (op, _fields, native) => {
    if (op !== "status" || ++statuses !== 2) return
    native.foreign.turn("foreign")
    early = s.prompt()
  })
  await s.clock.advance(WAKE_POLL_MS)
  await early
  assert.deepEqual(s.native.added, [], "the hook came before the add")
  assert.deepEqual(s.books.claims, [[uid(1), uid(2)]])
  assert.deepEqual(s.books.settled, [DEFERRED])
  assert.deepEqual(s.shown, [], "the early hook finds the wake's claim out")
  await s.prompt()
  assert.equal(s.shown.length, 1)
  for (const id of [uid(1), uid(2)]) assert.ok(s.shown[0].includes(`"id":"${id}"`))
  assert.deepEqual(s.books.settled, [DEFERRED, HANDED])
  s.native.end()
  await s.stop()
  assert.deepEqual(s.native.ran(), [])
  await s.quiet()
})

// ---- a foreign turn during the confirmation ------------------------------------------------------------------------------

// Foreign items of a similar shape: no client id, a foreign one, another attempt's, one that only starts like this attempt's,
// this attempt's id on an item that is not a user message.
const SIMILAR = [
  {}, { clientId: "foreign:1" }, { clientId: `${CLIENT_ID_PREFIX}attempt-11` }, { clientId: `${CLIENT_ID_PREFIX}attempt-` },
  { type: "agentMessage", clientId: `${CLIENT_ID_PREFIX}attempt-1` },
]
const similar = (native, count) => { for (let index = 0; index < count; index += 1) native.foreign.item(SIMILAR[index % SIMILAR.length]) }

test("a foreign turn steers into the confirmation, and its items share the page with this package's: handed once, and only for the exact client id", async () => {
  const s = await idleSession([uid(1)])
  s.native.after("thread/queue/delete", () => { similar(s.native, SIMILAR.length); s.native.foreign.turn("foreign steer", "foreign:2") })
  await s.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.native.ran().length, 1)
  assert.equal(s.native.count("thread/items/list"), 1)
  s.native.end()
  await s.stop()
  await s.quiet()
})

test("a foreign turn starts before the add and ends before the fence: this package's turn has dispatched by then, and settles handed once", async () => {
  let statuses = 0
  const s = await idleSession([uid(1)], (op, _fields, native) => { if (op === "status" && ++statuses === 2) native.foreign.turn("foreign") })
  s.native.after("thread/queue/add", () => { s.native.end() })
  await s.clock.advance(WAKE_POLL_MS)
  assert.deepEqual(s.books.settled, [HANDED])
  assert.equal(s.native.texts()[0], "foreign")
  assert.equal(s.native.ran().length, 1)
  s.native.end()
  await s.stop()
  await s.quiet()
})

// The page is 20 items, newest first. Up to 19 newer foreign items leave this package's item on it; the twentieth pushes it off.
// The turn has run by then, so it must never be reported as not delivered: that would make the ledger offer it again.
for (const [newer, result] of [[19, HANDED], [20, UNCERTAIN], [60, UNCERTAIN]]) {
  test(`${newer} foreign items newer than this package's item before the first confirmation: ${result.outcome}, and the turn is not queued again`, async () => {
    const s = await idleSession([uid(1)])
    s.native.after("thread/queue/delete", () => { similar(s.native, newer) })
    await s.clock.advance(WAKE_POLL_MS)
    // The dispatched turn's own prompt hook arrives while the wake still confirms: it is shown nothing and claims nothing.
    await s.prompt()
    assert.equal(s.books.claims.length, 1)
    await s.clock.advance(30_000) // past the reservation: the confirmation has ended
    assert.deepEqual(s.books.settled, [result])
    assert.equal(s.native.ran().length, 1)
    assert.deepEqual(s.shown, [])
    assert.equal(s.native.pages[0].nextCursor, newer < 20 ? null : "20", "past one page the answer names a second one")
    assert.deepEqual(s.native.pages.filter(page => page.cursor !== undefined), [], "and the confirmation does not follow it")
    s.native.end()
    await s.stop()
    await s.quiet()
    assert.equal(s.native.ran().length, 1, "the rows went to the model once")
  })
}
