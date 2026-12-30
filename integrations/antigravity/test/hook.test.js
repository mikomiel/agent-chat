import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { Readable } from "node:stream"
import { receiverEnv, runHook } from "../lib/hook.js"
import { loadConfig } from "../lib/config.js"
import { paths, setupHash } from "../lib/ipc.js"
import { configIdentity, writeLatch } from "../lib/latch.js"
import { processStartTime } from "../lib/process.js"
import { connectionKey } from "../lib/worker.js"
import { MAX_OUTPUT_BYTES } from "../lib/channel.js"

const absent = () => Object.assign(new Error("absent"), { code: "ENOENT" })
const never = () => new Promise(() => {})
const delay = ms => new Promise(resolve => setTimeout(resolve, ms))

function world() {
  const root = mkdtempSync(join(tmpdir(), "acg-"))
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  chmodSync(state, 0o700)
  const file = join(root, "chat.json")
  writeFileSync(file, JSON.stringify({
    chatEnabled: true, directory: state, serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token", python: "/usr/bin/python3",
  }))
  chmodSync(file, 0o600)
  return { root, state, file, env: { AGENT_CHAT_ANTIGRAVITY_CONFIG: file } }
}

// Runs one hook command against doubles. The receiver answers each request with the next of `replies`, the last one again
// and again; `up: false` means that no receiver runs until the hook has started one.
async function run(name, payload, {
  env = {}, replies = [{ context: null }], up = true, writeOk = true, answerAfter = 0, hang = false, sleep = never, since = 1_000,
  ppid = 100, prepare = () => {},
} = {}) {
  const w = world()
  prepare(w)
  const merged = { ...w.env, ...env }
  const out = {
    setup_hash: setupHash(loadConfig(w.env), connectionKey(merged).hash),
    stdout: [], calls: [], sent: [], started: [], log: [], connects: 0, closed: 0,
  }
  const link = {
    async call(request) {
      out.calls.push(request)
      out.log.push(`call:${request.op}`)
      if (hang) await never()
      if (answerAfter) await delay(answerAfter)
      return replies.length > 1 ? replies.shift() : replies[0]
    },
    async send(frame) { out.sent.push(frame); out.log.push(`send:${frame.op}`); return true },
    close() { out.closed += 1 },
  }
  const io = {
    stdin: Readable.from([Buffer.from(typeof payload === "string" ? payload : JSON.stringify(payload))]),
    env: merged,
    connect: async () => {
      out.connects += 1
      if (!up && !out.started.length) throw absent()
      return link
    },
    startReceiver: (_config, conversationId, keyHash) => { out.started.push([conversationId, keyHash]) },
    write: async text => { out.log.push("write"); out.stdout.push(text); return writeOk },
    ppid: () => ppid, sleep, mono: () => 0, since: () => since,
  }
  try {
    out.code = await runHook(name, io)
    // A request that the time limit left behind goes on: let it finish against the doubles.
    if (answerAfter) await delay(answerAfter * 2)
    out.files = existsSync(w.state) ? readdirSync(w.state) : []
    return out
  } finally { rmSync(w.root, { recursive: true, force: true }) }
}

const ID = "conversation-1"
const base = { conversationId: ID, rootConversationId: ID, invocationNum: 0, lastUserInput: "go" }
const NOTHING = ["{}\n"]
const step = text => ({ injectSteps: [{ systemMessage: { systemMessage: text } }] })
const json = result => {
  assert.equal(result.stdout.length, 1, "one JSON object, written once")
  return JSON.parse(result.stdout[0])
}

test("a context becomes one system message step, and the receipt follows the write", async () => {
  for (const reply of [{ context: "Agent Chat message(s)", ack: true, write_by: 2_000 }, { context: "binding", ack: true }]) {
    const result = await run("turn", base, { replies: [reply] })
    assert.equal(result.code, 0)
    assert.deepEqual(json(result), step(reply.context))
    assert.deepEqual(result.calls, [{ op: "turn", plan: false, patience_ms: 6_000, owner_pid: 100, setup_hash: result.setup_hash }])
    assert.deepEqual(result.sent, [{ op: "done", outcome: "written" }])
    assert.deepEqual(result.log, ["call:turn", "write", "send:done"])
    assert.equal(result.closed, 1)
  }
})

test("an answer without text prints an empty object and sends no receipt", async () => {
  for (const reply of [{ context: null }, { disabled: true }, { error: "bad_op" }]) {
    const result = await run("turn", base, { replies: [reply] })
    assert.deepEqual([result.code, result.stdout, result.sent], [0, NOTHING, []])
  }
})

test("a text that is too long, or comes at or after its last write time, is refused and not written", async () => {
  for (const [reply, since] of [
    [{ context: "x".repeat(MAX_OUTPUT_BYTES + 1), ack: true }, 1_000],
    [{ context: "\u00e9".repeat(MAX_OUTPUT_BYTES / 2 + 1), ack: true }, 1_000],
    [{ context: "late", ack: true, write_by: 1_000 }, 1_000],
  ]) {
    const result = await run("turn", base, { replies: [reply], since })
    assert.deepEqual(result.stdout, NOTHING)
    assert.deepEqual(result.sent, [{ op: "done", outcome: "refused" }])
  }
})

test("a write that fails is answered as failed", async () => {
  const result = await run("turn", base, { replies: [{ context: "text", ack: true }], writeOk: false })
  assert.equal(result.stdout.length, 1)
  assert.deepEqual(result.sent, [{ op: "done", outcome: "failed" }])
})

test("a time limit prints the empty object, and a delivery that comes after it is not written", async () => {
  const hung = await run("turn", base, { hang: true, sleep: () => Promise.resolve() })
  assert.deepEqual([hung.code, hung.stdout], [0, NOTHING])
  const late = await run("turn", base, { replies: [{ context: "text", ack: true }], answerAfter: 20, sleep: () => delay(1) })
  assert.deepEqual([late.code, late.stdout], [0, NOTHING])
  assert.deepEqual(late.sent, [{ op: "done", outcome: "failed" }])
})

test("a subagent, a payload without a conversation and a process without chat do nothing", async () => {
  for (const [label, payload, options] of [
    ["subagent", { ...base, conversationId: "child-1" }, {}],
    ["no conversation id", { rootConversationId: ID }, {}],
    ["empty conversation id", { ...base, conversationId: "", rootConversationId: "" }, {}],
    ["no config", base, { env: { AGENT_CHAT_ANTIGRAVITY_CONFIG: "" } }],
    ["delegated child", base, { env: { AGENT_CHAT_DELEGATED_CHILD: "1" } }],
    ["bad JSON", "{", {}],
    ["no object", "[]", {}],
  ]) {
    for (const name of ["turn", "stop"]) {
      const result = await run(name, payload, { up: false, ...options })
      assert.deepEqual([result.code, result.stdout, result.connects, result.started], [0, NOTHING, 0, []], `${label}: ${name}`)
    }
  }
  const unknown = await run("other", base)
  assert.deepEqual([unknown.code, unknown.stdout, unknown.connects], [0, NOTHING, 0])
})

test("every turn hook starts a missing receiver, in the middle of a turn too, and only that hook waits for the join", async () => {
  for (const invocationNum of [0, 3]) {
    const result = await run("turn", { ...base, invocationNum }, { up: false })
    assert.deepEqual(result.started, [[ID, null]])
    assert.equal(result.calls[0].wait_ms, 6_000)
    assert.deepEqual(result.stdout, NOTHING)
  }
  const running = await run("turn", base)
  assert.deepEqual([running.started, "wait_ms" in running.calls[0]], [[], false])
})

test("a receiver that retired gets the request once more, and the repeat can start the next one", async () => {
  const replaced = await run("turn", base, { replies: [{ retired: true }, { context: "new binding", ack: true }] })
  assert.deepEqual(json(replaced), step("new binding"))
  assert.equal(replaced.calls.length, 2)
  const twice = await run("turn", base, { replies: [{ retired: true }] })
  assert.deepEqual([twice.calls.length, twice.stdout, twice.sent], [2, NOTHING, []])
})

test("Plan Mode is the /plan command at the start of the last user input", async () => {
  for (const [lastUserInput, plan] of [
    ["/plan", true], ["/plan add a test", true], ["/plan\nadd a test", true],
    ["/planner", false], ["please /plan", false], ["go", false], [undefined, false], [7, false],
  ]) {
    const result = await run("turn", { ...base, lastUserInput })
    assert.equal(result.calls[0].plan, plan, String(lastUserInput))
  }
})

test("a stop reports whether the user cancelled, prints an empty object and starts no receiver", async () => {
  for (const [terminationReason, stopped] of [["USER_CANCELED", true], ["NO_TOOL_CALL", false], ["ERROR", false]]) {
    const result = await run("stop", { ...base, terminationReason }, { replies: [{ ok: true }] })
    assert.deepEqual(result.calls, [{ op: "stop", stopped, owner_pid: 100, setup_hash: result.setup_hash }])
    assert.deepEqual([result.code, result.stdout, result.closed], [0, NOTHING, 1])
  }
  const gone = await run("stop", base, { up: false })
  assert.deepEqual([gone.code, gone.stdout, gone.started], [0, NOTHING, []])
})

// A marker that this test process owns, which is a live process with a readable start time.
const mark = ({ start = processStartTime(process.pid), identity } = {}) => ({ state, file }) => {
  assert.equal(writeLatch(paths(state, ID).socket, process.pid, start, identity ?? configIdentity(file)), true)
}

test("a turn starts no receiver while a marker holds, prints the empty object and leaves no lock", { skip: !existsSync("/proc/self/stat") }, async () => {
  const held = await run("turn", base, { up: false, ppid: process.pid, prepare: mark() })
  assert.deepEqual([held.code, held.stdout, held.started, held.calls], [0, NOTHING, [], []])
  assert.equal(held.files.length, 1)
  assert.match(held.files[0], /\.off$/)
  const up = await run("turn", base, { ppid: process.pid, prepare: mark(), replies: [{ context: "text", ack: true }] })
  assert.deepEqual(json(up), step("text"), "a receiver that runs is asked, whatever the markers say")
})

test("a turn starts a receiver when the marker is of an ended process or another config", { skip: !existsSync("/proc/self/stat") }, async () => {
  for (const [label, prepare] of [
    ["another start time", mark({ start: "1" })],
    ["another config", mark({ identity: "0".repeat(16) })],
  ]) {
    const result = await run("turn", base, { up: false, ppid: process.pid, prepare })
    assert.deepEqual(result.started, [[ID, null]], label)
    assert.deepEqual(result.files, [], label)
  }
})

test("the receiver gets the digest of the connection key, and a malformed key adds no text", async () => {
  const key = `ack_${"a".repeat(43)}`
  const keyed = await run("turn", base, { env: { AGENT_CHAT_CONNECTION_KEY: key }, up: false })
  assert.deepEqual(keyed.started, [[ID, connectionKey({ AGENT_CHAT_CONNECTION_KEY: key }).hash]])
  assert.equal(keyed.calls[0].setup_hash, keyed.setup_hash)
  const malformed = await run("turn", base, { env: { AGENT_CHAT_CONNECTION_KEY: "${AGENT_CHAT_CONNECTION_KEY}" } })
  assert.deepEqual(malformed.stdout, NOTHING)
})

test("a stop without a tool call prints the ask for a waiter; any other stop, and a write that fails, refuses it", async () => {
  const replies = [{ ok: true, arm: "start the waiter" }]
  const asked = await run("stop", { ...base, terminationReason: "NO_TOOL_CALL" }, { replies })
  assert.deepEqual(json(asked), { decision: "continue", reason: "start the waiter" })
  assert.deepEqual(asked.sent, [])
  const refused = [{ op: "done", outcome: "refused" }]
  const failed = await run("stop", { ...base, terminationReason: "ERROR" }, { replies })
  assert.deepEqual([failed.stdout, failed.sent], [NOTHING, refused])
  const unwritten = await run("stop", { ...base, terminationReason: "NO_TOOL_CALL" }, { replies, writeOk: false })
  assert.deepEqual(unwritten.sent, refused)
})

test("the time limit covers a payload that never ends", async () => {
  const written = []
  const io = { stdin: new Readable({ read() {} }), env: {}, sleep: () => delay(1), write: async text => { written.push(text); return true } }
  assert.equal(await runHook("turn", io), 0)
  assert.deepEqual(written, NOTHING)
})

test("receiverEnv forwards only config, optional key digest, AGENT_CHAT_NATIVE_WORKER, and absolute TMPDIR", () => {
  const baseEnv = {
    AGENT_CHAT_ANTIGRAVITY_CONFIG: "/etc/agent-chat/antigravity.package.json",
    HOME: "/root",
    XDG_RUNTIME_DIR: "/run/user/0",
    TMPDIR: "/tmp/custom-wake",
  }
  assert.deepEqual(receiverEnv(baseEnv, "digest-1"), {
    AGENT_CHAT_ANTIGRAVITY_CONFIG: "/etc/agent-chat/antigravity.package.json",
    AGENT_CHAT_CONNECTION_KEY_DIGEST: "digest-1",
    TMPDIR: "/tmp/custom-wake",
  })
  assert.deepEqual(receiverEnv({ ...baseEnv, TMPDIR: "relative/tmp" }, null), {
    AGENT_CHAT_ANTIGRAVITY_CONFIG: "/etc/agent-chat/antigravity.package.json",
  })
  assert.deepEqual(receiverEnv({ ...baseEnv, TMPDIR: undefined, AGENT_CHAT_NATIVE_WORKER: "0" }, null), {
    AGENT_CHAT_ANTIGRAVITY_CONFIG: "/etc/agent-chat/antigravity.package.json",
    AGENT_CHAT_NATIVE_WORKER: "0",
  })
})
