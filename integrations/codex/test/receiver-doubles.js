// The doubles and helpers that the receiver test files share: a manual scheduler, the product's worker, the hook end of a
// connection, the app-server end of a thread, and the rig that builds a receiver over them. This file holds no test.
// receiver-receipts.test.js and coexistence.test.js define their own doubles.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createReceiver } from "../lib/receiver.js"

export const ROOM = "33333333-3333-4333-8333-333333333333"
export const baseConfig = { python: "/usr/bin/python3", directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example", hostToken: "synthetic-host-token" }
export const row = id => ({
  id, kind: "question", room_id: ROOM, history_after: `cursor-${id}`, body: `body of ${id}`,
  sender_session_id: "peer-1", created_at: "2026-01-01T00:00:00Z",
})
export const uid = number => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`
export const validRow = (id, extra = {}) => ({
  id, kind: "question", room_id: ROOM, history_after: "1234", body: `body of ${id}`,
  sender_session_id: uid(900), created_at: "2026-01-01T00:00:00+00:00", ...extra,
})
export const APP_SERVER = "unix:///tmp/sessionyard-app-server.sock"
export const ADMITTED = "2026-01-01T00:00:05+00:00"
export const bytes = text => Buffer.byteLength(text, "utf8")
export const deferred = () => {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}
export const settle = async () => {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await new Promise(resolve => setImmediate(resolve))
}

// A manual scheduler: nothing runs until the test advances the clock.
export function scheduler() {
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
    count: () => timers.size,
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

// The product's worker, as a double. `handlers` override one operation each. `gate` holds a join open: one gate for
// every worker, or a function of the worker's number (1 is the first) that returns the gate of that worker, if any.
// Like the product's worker, a worker whose join is still open refuses every other request as busy.
export function workerDouble({ events, handlers = {}, gate, joinErrors = [], capabilities } = {}) {
  const log = []
  const bootIds = []
  const state = { stops: 0, busy: 0 }
  const answers = {
    heartbeat: () => ({}),
    pending: () => ({ messages: [] }),
    claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(row) }),
    status: () => ({ muted: false }),
    settle: () => ({}),
    ...handlers,
  }
  const startProcess = (_config, identity) => {
    bootIds.push(identity.bootId)
    let finish
    const closed = new Promise(resolve => { finish = resolve })
    const joined = {
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: ROOM, host: "synthetic-host", harness: "codex", instance_file: `/tmp/agent-chat-state/${identity.bootId}.json`,
      ...(capabilities ? { capabilities } : {}),
    }
    const refusal = joinErrors[bootIds.length - 1]
    const hold = typeof gate === "function" ? gate(bootIds.length) : gate
    let joining = Boolean(hold)
    return {
      ready: refusal ? Promise.reject(refusal) : hold ? hold.promise.then(() => { joining = false; return joined }) : Promise.resolve(joined),
      async request(op, fields = {}) {
        if (joining) {
          state.busy += 1
          throw Object.assign(new Error("CHAT_WORKER_BUSY"), { code: "CHAT_WORKER_BUSY", operation: op })
        }
        log.push({ op, ...fields })
        events?.push(op === "heartbeat" ? `heartbeat:${fields.state.native_state}` : op === "settle" ? `settle:${fields.result.outcome}` : op)
        return answers[op](fields)
      },
      stop() { state.stops += 1; events?.push("stop"); finish({ code: 0, signal: null }); return closed },
      closed,
    }
  }
  return { startProcess, log, bootIds, state, ops: name => log.filter(entry => entry.op === name) }
}

// The hook end of one connection, as a double. A context frame with `ack` is
// answered with the configured write receipt, like a hook that wrote the output.
export function hookDouble({ events, receipt = "written", answer = true, sendOk = true } = {}) {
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
      if (typeof value.context === "string") events?.push("write")
      if (!sendOk) return false
      if (value.ack === true && answer) queue.push({ op: "done", outcome: receipt })
      return true
    },
    async next() {
      const frame = queue.shift() ?? null
      if (frame) events?.push("receipt")
      return frame
    },
  }
}

// `skew` returns milliseconds added to the receiver's clock, so a test can move the policy's time without moving the timers.
// `start` replaces the worker double's `startProcess`, to run the real worker wrapper over a fake child process.
// `wall` is the receiver's wall clock, read only for a wake's check before its add.
export async function rig({ handlers, gate, joinErrors, alive = () => true, startTime = () => null, config = {}, thread, queue, skew = () => 0, start, wall, sessionId = "session-1", capabilities } = {}) {
  const clock = scheduler()
  const events = []
  const worker = workerDouble({ events, handlers, gate, joinErrors, capabilities })
  let exitCode
  const receiver = createReceiver({ ...baseConfig, ...(thread ? { appServer: APP_SERVER } : {}), ...config }, { sessionId, ownerPid: 4242 }, {
    startProcess: start ?? worker.startProcess,
    openThread: options => { thread?.opened.push(options); return thread },
    ...(queue ? { openQueue: options => { queue.opened.push(options); return queue } } : {}),
    now: () => clock.now() + skew(),
    ...(wall ? { wall } : {}),
    random: () => 0.5,
    setTimeoutImpl: clock.setTimeoutImpl,
    clearTimeoutImpl: clock.clearTimeoutImpl,
    setIntervalImpl: clock.setIntervalImpl,
    clearIntervalImpl: clock.clearIntervalImpl,
    alive: pid => alive(pid),
    startTime: pid => startTime(pid),
    release: () => events.push("release"),
    exit: code => { exitCode = code; events.push(`exit:${code}`) },
  })
  void receiver.start()
  await settle()
  const rigged = {
    receiver, clock, events, worker,
    get exitCode() { return exitCode },
    async op(request, hook = hookDouble({ events })) {
      await receiver.handle(request, hook)
      return hook
    },
    // The hook that opens a session: announce the binding, as session-start does.
    async begin() {
      const hook = await rigged.op({ op: "start", wait_ms: 5000 })
      events.length = 0
      worker.log.length = 0
      return hook
    },
  }
  return rigged
}

export const turn = (extra = {}) => ({ op: "turn", event: "prompt", permission_mode: "default", patience_ms: 6000, ...extra })

// The app-server end of one thread, as a double. `observation` and `wake` answer what lib/appserver.js would. A bind
// answers `{ status }` only; the route its probe decided is the `route` property, as on the real thread. `route` is left
// out unless a test sets it, so a test that does not ask for the wake never has one (`wakeDouble` asks for it).
// `adds` holds the wakes that got as far as the add frame: lib/appserver.js asks `proceed` right before writing it and
// ends the wake as deferred, with the reason it was given, when it answers one.
// `fresh` is the reading the wake takes on its own connection right before the add and hands to `proceed`.
// `mode` answers the mode read that a turn hook takes before an output (`readMode`): not Plan Mode unless a test says so.
// `modeReads` holds the options of each such read.
export const IDLE = { reason: null, observed: { status: "idle", stopped: false, plan: false } }
export function threadDouble({ bind = { status: "bound" }, route, observation = IDLE, wake = { outcome: "handed", reason: null }, fresh = IDLE, mode = { plan: false } } = {}) {
  const thread = {
    opened: [], calls: [], wakes: [], adds: [], modeReads: [], route,
    async bind(options) { thread.calls.push("bind"); return typeof bind === "function" ? bind(options) : bind },
    async observe() { thread.calls.push("observe"); return typeof observation === "function" ? observation() : observation },
    async readMode(options) { thread.modeReads.push(options); return typeof mode === "function" ? mode(options) : mode },
    async wake(request) {
      thread.wakes.push(request)
      thread.calls.push("wake")
      const stale = request.proceed?.(typeof fresh === "function" ? fresh() : fresh) ?? null
      if (stale !== null) return { outcome: "deferred", reason: stale }
      thread.adds.push(request)
      return typeof wake === "function" ? wake(request) : wake
    },
  }
  return thread
}
// A thread whose bind probed the queue positively: the wake poll runs for it.
export const wakeDouble = (options = {}) => threadDouble({ route: true, ...options })
export const deliverable = (extra = {}) => ({
  pending: () => ({ messages: [uid(1)] }),
  claim: fields => ({ dispatch: true, attempt_id: "attempt-1", reservation_ms: 30_000, messages: fields.messages.map(id => validRow(id)) }),
  ...extra,
})
export async function idleSession(r) {
  await r.begin()
  await r.op(turn())
  await r.op({ op: "stop", permission_mode: "default" })
  r.worker.log.length = 0
  r.events.length = 0
}

const contract = readFileSync(new URL("../../../agent_chat/contract.py", import.meta.url), "utf8")
export const REASONS = Object.fromEntries([...contract.matchAll(/^\s+"(\w+)": frozenset\(\{([^}]*)\}\),$/gm)].map(([, outcome, list]) => [
  outcome, list.split(",").map(item => item.trim()).filter(Boolean).map(item => (item === "None" ? null : item.replaceAll('"', ""))),
]))
export const settleVocabulary = result => REASONS[result.outcome]?.includes(result.reason)

export const reading = (reason, observed) => ({ reason, observed: { status: "idle", stopped: false, plan: false, ...observed } })
export const lastBeat = r => r.worker.ops("heartbeat").at(-1).state
export const CLEAR_BEAT = { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false }

export const WAKE_POLL_MS = 2_000
export const eventually = async (check, what, limit = 5000) => {
  for (let waited = 0; !check() && waited < limit; waited += 5) await new Promise(resolve => setTimeout(resolve, 5))
  assert.ok(check(), `${what} never happened`)
}
// The app-server end of an idle, default-mode main thread that records what is queued. `deleted` is its answer to the queue
// probe, and to the fence after an add: `true` is not the documented answer to a probe, `false` is.
export function controlSocket(deleted, queued) {
  const record = { id: "session-1", parentThreadId: null, agentRole: null, ephemeral: false, source: "cli", modelProvider: "openai", status: { type: "idle" } }
  const ok = result => ({ result })
  return message => {
    switch (message.method) {
      case "thread/loaded/list": return ok({ data: ["session-1"], nextCursor: null })
      case "thread/read": return ok({ thread: record })
      case "thread/turns/list": return ok({ data: [{ id: "t1", status: "completed" }], nextCursor: null })
      case "thread/resume": return ok({ thread: record, collaborationMode: { mode: "default", settings: {} } })
      case "thread/queue/delete": return ok({ deleted })
      case "thread/queue/add":
        queued.push(message.params)
        return ok({ queuedSubmission: { id: `q${queued.length}`, input: message.params.input, clientUserMessageId: message.params.clientUserMessageId } })
      case "thread/items/list":
        return ok({ data: queued.map(entry => ({ turnId: "t", item: { type: "userMessage", id: "i", clientId: entry.clientUserMessageId, content: entry.input } })), nextCursor: null })
      default: return { error: { code: -32601, message: "method not found" } }
    }
  }
}
