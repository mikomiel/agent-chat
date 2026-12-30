import test from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { fileURLToPath } from "node:url"
import { connect, paths } from "../lib/ipc.js"
import { CHAT_PREFIX, MAX_OUTPUT_BYTES } from "../lib/channel.js"

// Issue #164: another plugin's hooks run for the same events, and another asyncRewake hook can wake the same session. The
// producers are independent: they share no protocol and have no priority. These tests run the real hook commands and the
// real detached receiver beside a foreign hook process. Only the product's Python worker is replaced. The double keeps the
// ledger's rule (agent_chat/deliveries.py): a batch is offered again only after `failed` or `deferred`, until three of its
// attempts count (a `busy`, `plan`, `stopped` or `muted` deferral does not), never after `handed` or `uncertain`, and never
// while an attempt is open. It writes down every request that breaks the rule. The ledger's backoff is not modelled.
const HOOK = fileURLToPath(new URL("../scripts/hook.js", import.meta.url))
const ROOM = "33333333-3333-4333-8333-333333333333"
const HANDED = { outcome: "handed", reason: null }
const QUIET = { code: 0, stdout: "", stderr: "" }
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const uid = number => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`

// `hold-claim` in the state directory keeps a claim's reply back until the file is removed.
const workerSource = `#!${process.execPath}
const fs = require("node:fs")
const readline = require("node:readline")
let dir = process.cwd()
const log = entry => fs.appendFileSync(dir + "/worker.log", JSON.stringify(entry) + "\\n")
const queue = () => { try { return JSON.parse(fs.readFileSync(dir + "/queue.json", "utf8")) } catch { return [] } }
const size = row => Buffer.byteLength(row.body, "utf8")
const done = new Set()
let batch = null // { ids, counted, open }: the newest batch while it can still be offered or settled
let attempts = 0
const offer = () => {
  if (batch) return batch.open || batch.counted >= 3 ? [] : batch.ids
  return queue().filter(row => !done.has(row.id)).map(row => row.id)
}
const reply = (id, result) => process.stdout.write(JSON.stringify({ id, result }) + "\\n")
readline.createInterface({ input: process.stdin }).on("line", line => {
  const frame = JSON.parse(line)
  if (frame.op === "join") {
    dir = frame.directory
    log({ op: "join", pid: process.pid, ppid: process.ppid })
    return reply(frame.id, {
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: "${ROOM}", host: "synthetic-host", harness: "claude", instance_file: dir + "/instance.json",
    })
  }
  if (frame.op === "pending") {
    log({ op: "pending" })
    const ids = offer()
    const sizes = Object.fromEntries(queue().filter(row => ids.includes(row.id)).map(row => [row.id, size(row)]))
    return reply(frame.id, { messages: ids, ...(frame.bodies ? { sizes, retry: batch !== null } : {}) })
  }
  if (frame.op === "claim") {
    const offered = offer()
    log({ op: "claim", messages: frame.messages })
    if (!frame.messages.length || !frame.messages.every(id => offered.includes(id))) {
      log({ op: "violation", what: "claimed a batch that is not offered", messages: frame.messages })
      return reply(frame.id, { refused: "DELIVERY_CLOSED" })
    }
    attempts += 1
    batch = { ids: frame.messages, counted: batch ? batch.counted : 0, open: "attempt-" + attempts }
    const grant = {
      dispatch: true, attempt_id: batch.open, reservation_ms: 30000, admitted_at: "2026-01-01T00:00:05+00:00",
      messages: queue().filter(row => frame.messages.includes(row.id)),
    }
    const answer = () => {
      if (fs.existsSync(dir + "/hold-claim")) return setTimeout(answer, 10)
      reply(frame.id, grant)
    }
    return answer()
  }
  if (frame.op === "settle") {
    log({ op: "settle", attempt: frame.attempt, result: frame.result })
    if (!batch || batch.open !== frame.attempt) log({ op: "violation", what: "settled an attempt that is not open", attempt: frame.attempt })
    else if (["failed", "deferred"].includes(frame.result.outcome)) {
      batch.open = null
      if (!["busy", "plan", "stopped", "muted"].includes(frame.result.reason)) batch.counted += 1
    }
    else { for (const id of batch.ids) done.add(id); batch = null }
    return reply(frame.id, {})
  }
  if (frame.op === "heartbeat") log({ op: "heartbeat", state: frame.state })
  reply(frame.id, frame.op === "status" ? { muted: false } : {})
}).on("close", () => process.exit(0))
`

const row = (id, body = "synthetic body") => ({
  id, kind: "question", room_id: ROOM, history_after: "101", body, body_truncated: false,
  sender_session_id: "66666666-6666-4666-8666-666666666666", sender_principal_id: "77777777-7777-4777-8777-777777777777",
  created_at: "2026-01-01T00:00:00+00:00", thread_id: "88888888-8888-4888-8888-888888888888",
})

function run(command, args, env, input) {
  const child = spawn(command, args, { env, stdio: ["pipe", "pipe", "pipe"] })
  const ended = new Promise(resolve => {
    let stdout = ""
    let stderr = ""
    child.stdout.on("data", chunk => { stdout += chunk })
    child.stderr.on("data", chunk => { stderr += chunk })
    child.stdin.on("error", () => {})
    child.on("close", code => resolve({ code, stdout, stderr }))
  })
  child.stdin.end(input)
  return ended
}

// Another plugin's hook for the same event: it prints what it is given and exits with the given code. It shares nothing with
// this package.
const foreign = (code, { stdout = "", stderr = "" } = {}) => run(process.execPath, [
  "-e", `process.stdout.write(${JSON.stringify(stdout)});process.stderr.write(${JSON.stringify(stderr)});process.exitCode=${code}`,
], {}, "{}")

const alive = pid => { try { process.kill(pid, 0); return true } catch { return false } }

// One session, joined and past its first prompt. `output` collects what every hook of this package printed.
async function session(t, name, extra = {}) {
  const root = mkdtempSync(join(tmpdir(), "acc-"))
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  chmodSync(state, 0o700)
  const python = join(root, "worker")
  writeFileSync(python, workerSource)
  chmodSync(python, 0o755)
  const file = join(root, "chat.json")
  writeFileSync(file, JSON.stringify({
    chatEnabled: true, directory: state, serverOrigin: "https://chat.example", hostToken: "synthetic-host-token", python, ...extra,
  }))
  chmodSync(file, 0o600)
  const env = { AGENT_CHAT_CLAUDE_CONFIG: file, AGENT_CHAT_NATIVE_WORKER: "0" }
  const logFile = join(state, "worker.log")
  const held = join(state, "hold-claim")
  const entries = () => (existsSync(logFile) ? readFileSync(logFile, "utf8").split("\n").filter(Boolean).map(line => JSON.parse(line)) : [])
  const output = []
  const events = { "session-start": "SessionStart", prompt: "UserPromptSubmit", tool: "PostToolUse", stop: "Stop", wait: "Stop", "session-end": "SessionEnd" }
  const s = {
    socket: paths(state, name).socket,
    ops: op => entries().filter(entry => entry.op === op),
    claims: () => s.ops("claim").map(entry => entry.messages),
    settled: () => s.ops("settle").map(entry => entry.result),
    queue: (...rows) => writeFileSync(join(state, "queue.json"), JSON.stringify(rows)),
    hold: () => writeFileSync(held, ""),
    release: () => rmSync(held, { force: true }),
    // How many outputs of this package named the message.
    shown: id => output.filter(text => text.includes(id)).length,
    async hook(event, mode = "default") {
      const ended = await run(process.execPath, [HOOK, event], env, JSON.stringify({
        session_id: name, permission_mode: mode, hook_event_name: events[event], ...(event === "session-start" ? { source: "startup" } : {}),
      }))
      output.push(ended.stdout + ended.stderr)
      return ended
    },
    async idle(mode = "default") {
      const before = s.ops("heartbeat").length
      assert.deepEqual(await s.hook("stop", mode), QUIET)
      await s.until(() => s.ops("heartbeat").slice(before).some(entry => entry.state.native_state === "idle"), "an idle heartbeat")
    },
    // A hook of this package that delivers. One that reaches the receiver while another request of it is out is answered empty
    // by design, and the next one delivers: the log of the fake worker does not show when the receiver has its answer.
    async delivers() {
      for (let tries = 0; tries < 100; tries += 1) {
        const ended = await s.hook("tool")
        assert.equal(ended.code, 0)
        if (ended.stdout) return context(ended).additionalContext
        await sleep(25)
      }
      return assert.fail("no hook delivered")
    },
    // Tool events of a running turn until the waiter has left; each prints nothing. One event is not always enough: a waiter
    // whose poll or settlement still waits for its answer is not cancelled, and the log of the fake worker does not show when
    // the receiver has that answer. A running turn lets the waiter start no new poll, so this ends.
    async cancels(waiter) {
      for (let tries = 0; tries < 100; tries += 1) {
        assert.deepEqual(await s.hook("tool"), QUIET)
        const left = await Promise.race([waiter, sleep(100).then(() => null)])
        if (left) return left
      }
      return assert.fail("the waiter is still waiting")
    },
    // While the session is idle only a registered waiter makes the receiver ask for candidates.
    async polled() {
      const before = s.ops("pending").length
      await s.until(() => s.ops("pending").length > before, "a poll of the waiter")
    },
    async until(ready, what) {
      for (let waited = 0; waited < 15_000; waited += 25) {
        if (ready()) return
        await sleep(25)
      }
      assert.fail(`timed out waiting for ${what}`)
    },
  }
  t.after(async () => {
    s.release()
    await s.hook("session-end")
    // SessionEnd ends both processes. A process id alone does not say that it is still theirs, so nothing is signalled: a
    // receiver that did not end stops by itself once this process, which it follows, is gone, and its worker ends with it.
    const [first] = s.ops("join")
    for (let waited = 0; waited < 5_000 && Number.isInteger(first?.ppid) && alive(first.ppid); waited += 25) await sleep(25)
    if (Number.isInteger(first?.ppid) && alive(first.ppid)) t.diagnostic("the receiver had not ended 5 seconds after SessionEnd")
    rmSync(root, { recursive: true, force: true })
  })
  assert.match((await s.hook("session-start")).stdout, /Agent Chat is available to this session/)
  await s.hook("prompt")
  return s
}
const unusable = /\s/.test(process.execPath) ? "the fake worker needs an interpreter path without whitespace" : false
const options = { timeout: 90_000, skip: unusable }
const context = ended => JSON.parse(ended.stdout).hookSpecificOutput

test("another asyncRewake hook wakes the session first, with no batch for this package's waiter: the waiter leaves quietly and the next hook hands a later batch once", options, async t => {
  const s = await session(t, "coexist-empty")
  await s.idle()
  const waiter = s.hook("wait")
  await s.polled() // registered
  assert.equal((await foreign(2, { stderr: "foreign wake" })).code, 2)
  // The turn that the foreign hook started: its events of this package are tool events, with no prompt event before them.
  assert.deepEqual(await s.cancels(waiter), QUIET)
  s.queue(row(uid(1)))
  assert.ok((await s.delivers()).startsWith(CHAT_PREFIX))
  await s.until(() => s.settled().length === 1, "the settlement")
  assert.deepEqual(await s.hook("tool"), QUIET)
  assert.deepEqual(s.claims(), [[uid(1)]])
  assert.deepEqual(s.settled(), [HANDED])
  assert.equal(s.shown(uid(1)), 1)
  assert.deepEqual(s.ops("violation"), [])
})

// The foreign turn's first event arrives while the waiter's claim is out. What it reports decides the deferral: a running turn
// defers as busy, a Plan Mode turn as plan, and neither is handed until a later hook in a mode that may receive.
for (const [mode, reason] of [["default", "busy"], ["plan", "plan"]]) {
  test(`a foreign wake starts a turn in mode ${mode} while the waiter's claim is out: the claim settles deferred ${reason}, and a later hook hands the batch once`, options, async t => {
    const s = await session(t, `coexist-claim-${mode}`)
    s.hold()
    s.queue(row(uid(1)))
    await s.idle()
    const waiter = s.hook("wait")
    await s.until(() => s.claims().length === 1, "the waiter's claim")
    assert.equal((await foreign(2, { stderr: "foreign wake" })).code, 2)
    assert.deepEqual(await s.hook("tool", mode), QUIET, "the hook finds a claim out, and neither waits for it nor adds one")
    assert.deepEqual(s.claims(), [[uid(1)]])
    s.release()
    await s.until(() => s.settled().length === 1, "the waiter's settlement")
    assert.deepEqual(s.settled(), [{ outcome: "deferred", reason }])
    if (mode === "plan") {
      // Three times: the first can meet the settlement's answer still on its way, and is then answered empty for that reason.
      for (let turn = 0; turn < 3; turn += 1) assert.deepEqual(await s.hook("tool", mode), QUIET, "nothing is delivered in Plan Mode")
      assert.equal(s.claims().length, 1)
    }
    assert.ok((await s.delivers()).includes(`"id":"${uid(1)}"`))
    await s.until(() => s.settled().length === 2, "the second settlement")
    // The waiter was mid-claim, so the foreign turn's first event did not cancel it. A later one does, and it shows nothing.
    assert.deepEqual(await s.cancels(waiter), QUIET)
    await s.idle()
    const later = s.hook("wait")
    await s.polled() // the next Stop's waiter
    assert.deepEqual(s.claims(), [[uid(1)], [uid(1)]])
    assert.deepEqual(s.settled(), [{ outcome: "deferred", reason }, HANDED])
    assert.deepEqual(s.ops("settle").map(entry => entry.attempt), ["attempt-1", "attempt-2"])
    assert.equal(s.shown(uid(1)), 1)
    assert.deepEqual(s.ops("violation"), [])
    await s.hook("session-end") // ends the new waiter
    assert.deepEqual(await later, QUIET)
  })
}

// The other order: the notice is already written to the waiter when the foreign turn's first event arrives. The waiter here is
// a plain connection, so that the test decides when it confirms the write.
test("a foreign turn starts between the notice's write and its receipt: the hook shows nothing, the waiter is not cancelled, and the batch settles handed once", options, async t => {
  const s = await session(t, "coexist-written")
  s.queue(row(uid(1)))
  await s.idle()
  const waiter = await connect(s.socket)
  await waiter.send({ op: "wait", hold_ms: 60_000 })
  const notice = await waiter.next(10_000)
  assert.ok(notice.context.startsWith(CHAT_PREFIX))
  assert.ok(notice.context.includes(`"id":"${uid(1)}"`))
  assert.equal((await foreign(2, { stderr: "foreign wake" })).code, 2)
  assert.deepEqual(await s.hook("tool"), QUIET)
  assert.equal(await waiter.next(200), null, "no cancel follows the notice on its own connection")
  assert.deepEqual(s.settled(), [], "nothing is settled before the receipt")
  await waiter.send({ op: "done", outcome: "written" })
  await s.until(() => s.settled().length === 1, "the settlement")
  waiter.close()
  assert.deepEqual(await s.hook("tool"), QUIET)
  assert.deepEqual(s.claims(), [[uid(1)]])
  assert.deepEqual(s.settled(), [HANDED])
  assert.deepEqual(s.ops("violation"), [])
})

// Several asyncRewake hooks may exit 2 for one Stop. Claude Code then starts one turn or two; either way the events that
// follow are ordinary ones, and the turn that follows is shown only what the waiter did not show.
test("both waiters exit 2 for the same Stop: this package's notice is its own, and the batch is handed once", options, async t => {
  const s = await session(t, "coexist-both")
  s.queue(row(uid(1)))
  await s.idle()
  const [ours, theirs] = await Promise.all([s.hook("wait"), foreign(2, { stderr: "foreign wake" })])
  assert.equal(theirs.code, 2)
  assert.equal(ours.code, 2)
  assert.equal(ours.stdout, "")
  assert.ok(ours.stderr.startsWith(CHAT_PREFIX))
  assert.equal(ours.stderr.includes("foreign wake"), false)
  await s.until(() => s.settled().length === 1, "the settlement after the wake")
  // The first woken turn has no hook of this package and ends: a Stop and a new waiter. A second one then calls a tool.
  await s.idle()
  const second = s.hook("wait")
  await s.polled() // the batch is not offered to the new waiter
  assert.deepEqual(await s.cancels(second), QUIET, "a turn event cancels the new waiter")
  s.queue(row(uid(1)), row(uid(2))) // no waiter is left to claim it
  assert.ok((await s.delivers()).includes(`"id":"${uid(2)}"`))
  await s.until(() => s.settled().length === 2, "the settlement of the second batch")
  assert.deepEqual(await s.hook("tool"), QUIET)
  assert.deepEqual(s.claims(), [[uid(1)], [uid(2)]])
  assert.deepEqual(s.settled(), [HANDED, HANDED])
  assert.equal(s.shown(uid(1)), 1)
  assert.equal(s.shown(uid(2)), 1)
  assert.deepEqual(s.ops("violation"), [])
})

// This package's own output only: no host reads the two outputs here, and how Claude Code caps and joins them is its decision.
// The batch fills this package's bound by itself.
test("another hook prints a full additionalContext of its own on the same event: this package prints what it prints alone, within its own bound", options, async t => {
  // Line breaks: the candidate packing counts each as three bytes, which is what it renders as, so the claim fills the bound.
  const rows = Array.from({ length: 8 }, (_, index) => row(uid(index + 1), "\n".repeat(400)))
  const full = JSON.stringify({ hookSpecificOutput: { hookEventName: "UserPromptSubmit", additionalContext: "f".repeat(10_000) } })
  const shape = text => text.replace(/BODY [0-9a-f]{16}/g, "BODY NONCE") // bodies mode frames each notice with a nonce of its own
  const outputs = []
  for (const [name, beside] of [["coexist-cap-alone", false], ["coexist-cap-beside", true]]) {
    const s = await session(t, name, { noticeBodies: true })
    s.queue(...rows)
    const [ours, theirs] = await Promise.all([s.hook("prompt"), beside ? foreign(0, { stdout: full }) : null])
    if (beside) assert.equal(JSON.parse(theirs.stdout).hookSpecificOutput.additionalContext.length, 10_000)
    assert.equal(ours.code, 0)
    assert.equal(context(ours).hookEventName, "UserPromptSubmit")
    outputs.push(context(ours).additionalContext)
    await s.until(() => s.settled().length === 1, "the settlement")
    assert.deepEqual(s.settled(), [HANDED])
    assert.deepEqual(s.ops("violation"), [])
  }
  const [alone, beside] = outputs
  assert.ok(beside.length <= MAX_OUTPUT_BYTES && MAX_OUTPUT_BYTES <= 10_000, `${beside.length} characters`)
  assert.ok(beside.length > 8_000, `${beside.length} characters: the batch fills this package's bound`)
  assert.equal(beside.length, alone.length)
  const strip = text => shape(text).replaceAll(/\/[^"\s]*\/(?:s|worker)\b[^"\s]*/g, "PATH")
  assert.equal(strip(beside), strip(alone))
})
