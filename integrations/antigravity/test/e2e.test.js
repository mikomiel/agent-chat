import test from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { createInterface } from "node:readline"
import { paths } from "../lib/ipc.js"
import { CHAT_PREFIX } from "../lib/channel.js"
import { packageWithWorker } from "../../shared/package-copy.mjs"

// The hook commands of hooks.json, run as Antigravity runs them, with the real detached receiver over a real socket. Only
// the product's worker program is replaced: a small program that answers the worker protocol and logs every request. So the
// hooks take the Node receiver, which starts a worker.
const ROOM = "33333333-3333-4333-8333-333333333333"
const SESSION = "e2e-conversation-1"
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

const workerSource = `#!${process.execPath}
const fs = require("node:fs")
const readline = require("node:readline")
let dir = process.cwd()
const log = entry => fs.appendFileSync(dir + "/worker.log", JSON.stringify(entry) + "\\n")
const queue = () => { try { return JSON.parse(fs.readFileSync(dir + "/queue.json", "utf8")) } catch { return [] } }
const consumed = new Set()
let claimed = []
let attempts = 0
const reply = (id, result) => process.stdout.write(JSON.stringify({ id, result }) + "\\n")
readline.createInterface({ input: process.stdin }).on("line", line => {
  const frame = JSON.parse(line)
  if (frame.op === "join") {
    dir = frame.directory
    log({ op: "join", pid: process.pid, ppid: process.ppid, harness: frame.harness, native: frame.native_session_id, origin: frame.server_origin, env: Object.keys(process.env).filter(name => name !== "__CF_USER_TEXT_ENCODING") })
    if (fs.existsSync(dir + "/refuse")) return process.stdout.write(JSON.stringify({ id: frame.id, error: { code: "UNAUTHENTICATED" } }) + "\\n")
    return reply(frame.id, {
      session_id: "11111111-1111-4111-8111-111111111111", instance_id: "22222222-2222-4222-8222-222222222222",
      room_id: "${ROOM}", host: "synthetic-host", harness: "antigravity", instance_file: dir + "/instance.json",
    })
  }
  if (frame.op === "pending") return reply(frame.id, { messages: queue().filter(row => !consumed.has(row.id)).map(row => row.id) })
  if (frame.op === "claim") {
    claimed = frame.messages
    log({ op: "claim", messages: claimed })
    attempts += 1
    return reply(frame.id, {
      dispatch: true, attempt_id: "attempt-" + attempts, reservation_ms: 30000,
      messages: queue().filter(row => claimed.includes(row.id)),
    })
  }
  if (frame.op === "settle") {
    log({ op: "settle", result: frame.result })
    if (frame.result.outcome === "handed") for (const id of claimed) consumed.add(id)
    return reply(frame.id, {})
  }
  if (frame.op === "heartbeat") log({ op: "heartbeat", state: frame.state })
  reply(frame.id, frame.op === "status" ? { muted: false } : {})
}).on("close", () => { log({ op: "stdin-closed" }); process.exit(0) })
`

const PLUGIN = packageWithWorker("antigravity", workerSource)

// Stands in for the Antigravity process: each line on stdin is one hook event, run through `sh` in the plugin root.
const harnessSource = `
const { spawn } = require("node:child_process")
require("node:readline").createInterface({ input: process.stdin }).on("line", line => {
  const { command, payload } = JSON.parse(line)
  const child = spawn("sh", ["-c", command], { cwd: ${JSON.stringify(PLUGIN)}, stdio: ["pipe", "pipe", "pipe"] })
  let stdout = ""
  let stderr = ""
  child.stdout.on("data", chunk => { stdout += chunk })
  child.stderr.on("data", chunk => { stderr += chunk })
  child.on("close", code => process.stdout.write(JSON.stringify({ code, stdout, stderr }) + "\\n"))
  child.stdin.end(JSON.stringify(payload))
})
`

const row = id => ({
  id, kind: "question", room_id: ROOM, history_after: `cursor-${id}`, body: "synthetic body",
  sender_session_id: "peer-1", created_at: "2026-01-01T00:00:00Z",
})

const alive = pid => { try { process.kill(pid, 0); return true } catch { return false } }
// Cleanup kill: the process may exit between a liveness check and the kill, so a missing process is not a failure.
const reap = pid => { try { process.kill(pid, "SIGKILL") } catch (error) { if (error?.code !== "ESRCH") throw error } }

const SKIP = /\s/.test(process.execPath) && "the fake worker needs an interpreter path without whitespace"

// One state directory, config file and harness process.
function world() {
  const root = mkdtempSync(join(tmpdir(), "acg-"))
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  chmodSync(state, 0o700)
  const file = join(root, "chat.json")
  const config = { chatEnabled: true, directory: state, serverOrigin: "https://chat.example", hostToken: "synthetic-host-token", python: "/usr/bin/python3" }
  writeFileSync(file, JSON.stringify(config))
  chmodSync(file, 0o600)
  const logFile = join(state, "worker.log")
  const entries = () => (existsSync(logFile) ? readFileSync(logFile, "utf8").split("\n").filter(Boolean).map(line => JSON.parse(line)) : [])
  const ops = name => entries().filter(entry => entry.op === name)
  const until = async (done, what, limit = 15_000) => {
    for (let waited = 0; waited < limit; waited += 25) {
      if (done()) return
      await sleep(25)
    }
    assert.fail(`timed out waiting for ${what}`)
  }
  const queue = (...ids) => writeFileSync(join(state, "queue.json"), JSON.stringify(ids.map(row)))
  const socket = paths(state, SESSION).socket
  const commands = JSON.parse(readFileSync(join(PLUGIN, "hooks.json"), "utf8"))["sessionyard"]

  const harness = spawn(process.execPath, ["-e", harnessSource], {
    env: { AGENT_CHAT_ANTIGRAVITY_CONFIG: file, AGENT_CHAT_NATIVE_RECEIVER: "0", PATH: dirname(process.execPath) + ":/usr/bin:/bin" }, stdio: ["pipe", "pipe", "inherit"],
  })
  const answers = createInterface({ input: harness.stdout })[Symbol.asyncIterator]()
  const hook = async (event, extra = {}) => {
    const payload = { conversationId: SESSION, rootConversationId: SESSION, hookEventName: event, ...extra }
    harness.stdin.write(`${JSON.stringify({ command: commands[event][0].command, payload })}\n`)
    const { code, stdout, stderr } = JSON.parse((await answers.next()).value)
    assert.deepEqual([code, stderr], [0, ""])
    assert.equal(stdout.includes("synthetic-host-token"), false)
    return JSON.parse(stdout)
  }
  const turn = extra => hook("PreInvocation", { invocationNum: 0, lastUserInput: "go", ...extra })
  const text = output => {
    assert.deepEqual(Object.keys(output), ["injectSteps"])
    assert.equal(output.injectSteps.length, 1)
    return output.injectSteps[0].systemMessage.systemMessage
  }
  const cleanup = () => {
    harness.kill("SIGKILL")
    // A failed test must not leave processes behind: stop exactly the ones this test started.
    for (const { pid, ppid } of ops("join")) for (const id of [pid, ppid]) if (Number.isInteger(id) && id > 1 && alive(id)) reap(id)
    let wakeId = null
    try { wakeId = readFileSync(join(state, "wake.id"), "utf8").trim() } catch (error) { if (error?.code !== "ENOENT") throw error }
    if (wakeId && /^[0-9a-f]{12}$/.test(wakeId)) {
      rmSync(join(realpathSync.native(process.platform === "win32" ? tmpdir() : "/tmp"), `agent-chat-${wakeId}`), { recursive: true, force: true })
    }
    rmSync(root, { recursive: true, force: true })
  }
  return { state, file, config, socket, harness, ops, until, queue, hook, turn, text, cleanup }
}

test("a conversation joins, receives in a turn, reports its stops, changes its setup and ends with its owner", { timeout: 120_000, skip: SKIP }, async () => {
  const { file, config, socket, harness, ops, until, queue, hook, turn, text, cleanup } = world()
  try {
    // The first turn: the hook starts the receiver, the receiver joins, the hook injects the binding.
    const binding = text(await turn())
    assert.match(binding, /SessionYard is available to this session/)
    assert.match(binding, /"native_session_id":"e2e-conversation-1"/)
    const [joined] = ops("join")
    assert.deepEqual([joined.harness, joined.native], ["antigravity", SESSION])
    assert.deepEqual(joined.env, [], "the worker runs with an empty environment; macOS adds a variable of its own")
    assert.ok(existsSync(socket), "the receiver serves a socket in the state directory")
    if (existsSync(`/proc/${joined.ppid}/environ`)) {
      const read = name => readFileSync(`/proc/${joined.ppid}/${name}`, "utf8").split("\0").filter(Boolean)
      assert.deepEqual(read("environ"), [`AGENT_CHAT_ANTIGRAVITY_CONFIG=${file}`], "the receiver carries only the config path")
      assert.deepEqual(read("cmdline").slice(-2), [SESSION, String(harness.pid)], "the owner is the harness, not a shell")
    }

    // A later model call of the turn: the claimed batch is injected and then settled handed.
    queue("msg-1")
    const delivered = text(await turn({ invocationNum: 1 }))
    assert.ok(delivered.startsWith(CHAT_PREFIX))
    assert.match(delivered, /"history_after":"cursor-msg-1"/)
    await until(() => ops("settle").length === 1, "the settle after the delivery")
    assert.deepEqual(ops("settle")[0].result, { outcome: "handed", reason: null })

    // A subagent never claims and never gets text.
    queue("msg-1", "msg-2")
    assert.deepEqual(await turn({ conversationId: "e2e-subagent" }), {})
    assert.equal(ops("claim").length, 1)

    // A stop reports idle, a cancelled turn reports no longer idle.
    // The model runs the command that the first idle stop asks for, and the waiting message ends it without a claim.
    const asked = await hook("Stop", { terminationReason: "NO_TOOL_CALL" })
    assert.equal(asked.decision, "continue")
    await until(() => ops("heartbeat").at(-1).state.native_state === "idle", "an idle heartbeat")
    const waiter = spawn("sh", ["-c", `exec ${/`([^`]+)`/.exec(asked.reason)[1]}`], {
      env: { PATH: dirname(process.execPath) + ":/usr/bin:/bin" }, stdio: ["ignore", "ignore", "inherit"],
    })
    try {
      await until(() => waiter.exitCode === 0, "the wake")
    } finally { waiter.kill("SIGKILL") }
    assert.equal(ops("claim").length, 1)
    assert.match(text(await turn()), /"history_after":"cursor-msg-2"/)
    assert.deepEqual(await hook("Stop", { terminationReason: "USER_CANCELED" }), {})
    await until(() => ops("heartbeat").at(-1).state.stopped === true, "a stopped heartbeat")

    // A changed config: the old instance ends before the next receiver joins, and the turn gets the new binding.
    writeFileSync(file, JSON.stringify({ ...config, serverOrigin: "https://other.example" }))
    assert.match(text(await turn()), /SessionYard is available to this session/)
    assert.deepEqual(ops("join").map(entry => entry.origin), [config.serverOrigin, "https://other.example"])
    assert.equal(ops("stdin-closed").length, 1)

    // The harness reports no session end: the receiver ends at its next check after the harness is gone.
    const [, next] = ops("join")
    harness.kill("SIGKILL")
    await until(() => ops("stdin-closed").length === 2, "the worker to see its stdin close", 45_000)
    await until(() => !existsSync(socket), "the socket to be removed")
    await until(() => !alive(next.ppid), "the receiver to exit")
  } finally { cleanup() }
})

test("a refused conversation ends its receiver and stays off, until the config file is written again", {
  timeout: 120_000, skip: SKIP || (!existsSync("/proc/self/stat") && "a latch is recorded only with /proc"),
}, async () => {
  const { state, file, config, socket, ops, until, turn, text, cleanup } = world()
  const markers = () => readdirSync(state).filter(name => name.endsWith(".off"))
  try {
    writeFileSync(join(state, "refuse"), "")
    assert.deepEqual(await turn(), {})
    const [{ ppid }] = ops("join")
    await until(() => !existsSync(socket), "the latched receiver to release its socket", 45_000)
    await until(() => !alive(ppid), "the latched receiver to exit")
    assert.equal(markers().length, 1)

    // The refusal has gone, but chat stays off for this process and config.
    rmSync(join(state, "refuse"))
    for (const invocationNum of [0, 1]) assert.deepEqual(await turn({ invocationNum }), {})
    assert.deepEqual([ops("join").length, existsSync(socket)], [1, false])

    writeFileSync(file, JSON.stringify(config))
    assert.match(text(await turn()), /SessionYard is available to this session/)
    assert.deepEqual([ops("join").length, markers()], [2, []])
  } finally { cleanup() }
})

test("a config file that is written while the latched receiver still runs counts once that receiver has ended", {
  timeout: 120_000, skip: SKIP || (!existsSync("/proc/self/stat") && "a latch is recorded only with /proc"),
}, async () => {
  const { state, file, config, socket, ops, until, turn, text, cleanup } = world()
  try {
    writeFileSync(join(state, "refuse"), "")
    assert.deepEqual(await turn(), {})
    const [{ ppid }] = ops("join")
    rmSync(join(state, "refuse"))
    writeFileSync(file, JSON.stringify(config))
    assert.deepEqual(await turn({ invocationNum: 1 }), {}, "the latched receiver answers")
    assert.deepEqual([ops("join").length, alive(ppid)], [1, true])

    await until(() => !existsSync(socket) && !alive(ppid), "the latched receiver to exit", 45_000)
    assert.match(text(await turn({ invocationNum: 2 })), /SessionYard is available to this session/)
    assert.equal(ops("join").length, 2)
    assert.deepEqual(readdirSync(state).filter(name => name.endsWith(".off")), [])
  } finally { cleanup() }
})
