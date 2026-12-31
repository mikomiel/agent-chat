import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, linkSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { Readable } from "node:stream"
import { HOLD_MS, LIMITS_MS, MAX_HOLD_MS, MIN_HOLD_MS, effectiveHoldMs, receiverEnv, runHook } from "../lib/hook.js"
import { loadConfig } from "../lib/config.js"
import { setupHash } from "../lib/ipc.js"
import { MAX_OUTPUT_BYTES } from "../lib/channel.js"

const absent = () => Object.assign(new Error("absent"), { code: "ENOENT" })
const never = () => new Promise(() => {})
const delay = ms => new Promise(resolve => setTimeout(resolve, ms))
// A wait that never keeps the test process alive after the test is done.
const idle = ms => new Promise(resolve => setTimeout(resolve, ms).unref())

function world(extra = {}) {
  const root = mkdtempSync(join(tmpdir(), "acc-"))
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  chmodSync(state, 0o700)
  const file = join(root, "chat.json")
  writeFileSync(file, JSON.stringify({
    chatEnabled: true, directory: state, serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token", python: "/usr/bin/python3", ...extra,
  }))
  chmodSync(file, 0o600)
  return { root, state, file, env: { AGENT_CHAT_CLAUDE_CONFIG: file } }
}

// Runs one hook command against doubles. The receiver connection answers `reply`
// to a request and serves `frames` to a waiter; the output records every write
// in order, so a test can say what happened before what. `config` adds keys to
// the config file; `holdMs: null` leaves the hold to that config, and `holds`
// records each wait the waiter asked the connection for.
async function run(name, payload, {
  env, config = {}, reply = { context: null }, frames = [], up = true, writeOk = true, writeDelay = 0,
  hang = false, holdMs = 50, orphanMs = 10, ppid = () => 100, sleep = never, sendElapsedMs = 0, startElapsedMs = 0, pauseMs = 0,
  shared,
} = {}) {
  const w = shared?.world ?? world(config)
  const setup_hash = setupHash(loadConfig(w.env) ?? {}, null)
  const out = { setup_hash, stdout: [], stderr: [], started: [], calls: [], sent: [], log: [], connects: 0, holds: [], waits: [] }
  const pending = [...frames]
  // A monotonic clock that moves only when a send or a receiver start takes time, so a test can delay either.
  let clock = 0
  // The clock that a hook shares with its receiver. `pauseMs` is a pause of the hook just before each write.
  let paused = 0
  const link = {
    async call(request, ms) {
      out.calls.push(request)
      out.waits.push(ms)
      out.log.push(`call:${request.op}`)
      if (hang) await never()
      paused += pauseMs
      return typeof reply === "function" ? reply(request) : reply
    },
    async send(frame) { out.sent.push(frame); out.log.push(`send:${frame.op}`); clock += sendElapsedMs; return true },
    // A hold that the code under test got wrong must fail a test, not stall the run for the hour it asked for.
    next: ms => {
      out.holds.push(ms)
      paused += pauseMs
      return pending.length ? Promise.resolve(pending.shift()) : idle(Math.min(ms, 10_000)).then(() => null)
    },
    close() { out.log.push("close") },
  }
  const io = {
    stdin: Readable.from([Buffer.from(typeof payload === "string" ? payload : JSON.stringify(payload))]),
    env: env ?? w.env,
    connect: async () => {
      out.connects += 1
      if (!up && !out.started.length && !shared?.started.length) throw absent()
      return link
    },
    startReceiver: (_config, sessionId) => { out.started.push(sessionId); shared?.started.push(sessionId); clock += startElapsedMs },
    write: async (stream, text) => {
      out.log.push(`write:${stream}:start`)
      if (writeDelay) await delay(writeDelay)
      out.log.push(`write:${stream}:end`)
      out[stream].push(text)
      return writeOk
    },
    ppid, orphanMs, holdMs, sleep, mono: () => clock, since: () => clock + paused,
  }
  try {
    out.code = await runHook(name, io)
    return out
  } finally { if (!shared) rmSync(w.root, { recursive: true, force: true }) }
}

const base = { session_id: "session-1", permission_mode: "default", hook_event_name: "UserPromptSubmit" }
const json = lines => JSON.parse(lines.join(""))
const everyHook = ["session-start", "prompt", "tool", "stop", "wait", "session-end"]
const silent = result => {
  assert.equal(result.code, 0)
  assert.equal(result.connects, 0, "not even a connection")
  assert.deepEqual(result.log, [])
  assert.deepEqual(result.started, [])
  assert.deepEqual(result.stdout.concat(result.stderr), [])
}

test("session start prints the binding as additionalContext and acknowledges only after the write", async () => {
  const result = await run("session-start", { ...base, hook_event_name: "SessionStart", source: "startup" }, {
    reply: { context: "SessionYard is available to this session.", ack: true, message: "SessionYard: joined as s in room r." },
    writeDelay: 20,
  })
  assert.equal(result.code, 0)
  assert.deepEqual(json(result.stdout), {
    systemMessage: "SessionYard: joined as s in room r.",
    hookSpecificOutput: { hookEventName: "SessionStart", additionalContext: "SessionYard is available to this session." },
  })
  assert.equal(result.stdout.length, 1, "one JSON object, written once")
  assert.deepEqual(result.calls, [{ op: "start", wait_ms: 5000, owner_pid: 100, setup_hash: result.setup_hash }])
  assert.deepEqual(result.sent, [{ op: "done", outcome: "written" }])
  assert.deepEqual(result.log, ["call:start", "write:stdout:start", "write:stdout:end", "send:done", "close"])
})

test("a prompt and a tool event deliver through their own hookEventName", async () => {
  for (const [name, event] of [["prompt", "UserPromptSubmit"], ["tool", "PostToolUse"]]) {
    const result = await run(name, { ...base, permission_mode: "acceptEdits", hook_event_name: event }, {
      reply: { context: "SessionYard message(s) delivered by the native adapter.\n{}", ack: true },
    })
    assert.equal(result.code, 0)
    assert.deepEqual(json(result.stdout), {
      hookSpecificOutput: { hookEventName: event, additionalContext: "SessionYard message(s) delivered by the native adapter.\n{}" },
    })
    assert.deepEqual(result.calls, [{ op: "turn", permission_mode: "acceptEdits", patience_ms: 6000, owner_pid: 100, setup_hash: result.setup_hash }])
    assert.deepEqual(result.sent, [{ op: "done", outcome: "written" }])
  }
})

test("a start and a turn name the hook's parent process, so a resumed session moves the owner watch", async () => {
  for (const name of ["session-start", "prompt", "tool"]) {
    const result = await run(name, base, { ppid: () => 777 })
    assert.equal(result.calls[0].owner_pid, 777, name)
  }
})

test("a start and a prompt pass a usable session_title on, and leave an unusable one out", async () => {
  for (const name of ["session-start", "prompt"]) {
    for (const [session_title, title] of [
      ["  auth\n\u202erefactor\ud800 ", "auth refactor\ufffd"],
      ["\u{1f600}".repeat(200), "\u{1f600}".repeat(128)],
      [" \u0007\u200f ", undefined],
      [7, undefined],
    ]) {
      const result = await run(name, { ...base, session_title })
      assert.equal(result.calls[0].title, title, name)
      assert.equal("title" in result.calls[0], title !== undefined, name)
    }
  }
})

test("a mode Claude Code did not report is left out of the request, never guessed", async () => {
  const { permission_mode: _omitted, ...payload } = base
  for (const unusable of [payload, { ...base, permission_mode: 7 }, { ...base, permission_mode: null }]) {
    const result = await run("tool", unusable)
    assert.equal(JSON.stringify(result.calls[0]).includes("permission_mode"), false)
  }
})

test("a turn with nothing to deliver prints nothing and acknowledges nothing", async () => {
  for (const name of ["session-start", "prompt", "tool"]) {
    const result = await run(name, base, { reply: { context: null } })
    assert.equal(result.code, 0)
    assert.deepEqual(result.stdout, [], name)
    assert.deepEqual(result.sent, [], name)
  }
})

test("a user-visible message is clipped, and is never the delivery", async () => {
  const result = await run("session-start", base, { reply: { message: "m".repeat(900) } })
  assert.equal(json(result.stdout).systemMessage.length, 500)
  assert.equal("hookSpecificOutput" in json(result.stdout), false)
})

test("output is never over the 10,000-character cap, and a refused write is never acknowledged as written", async () => {
  const over = "x".repeat(MAX_OUTPUT_BYTES + 1)
  const multibyte = "€".repeat(3400) // 3,400 characters, 10,200 bytes
  assert.ok(multibyte.length < MAX_OUTPUT_BYTES && Buffer.byteLength(multibyte) > MAX_OUTPUT_BYTES)
  for (const context of [over, multibyte]) {
    const result = await run("prompt", base, { reply: { context, ack: true } })
    assert.equal(result.code, 0)
    assert.deepEqual(result.stdout, [])
    assert.deepEqual(result.sent, [{ op: "done", outcome: "refused" }])
  }
  const fits = await run("prompt", base, { reply: { context: "y".repeat(MAX_OUTPUT_BYTES), ack: true } })
  assert.equal(json(fits.stdout).hookSpecificOutput.additionalContext.length, MAX_OUTPUT_BYTES)
  assert.deepEqual(fits.sent, [{ op: "done", outcome: "written" }])
  const message = await run("prompt", base, { reply: { context: over, ack: true, message: "SessionYard stopped." } })
  assert.deepEqual(json(message.stdout), { systemMessage: "SessionYard stopped." })
  assert.deepEqual(message.sent, [{ op: "done", outcome: "refused" }])
})

test("an output that failed to write is reported failed, never written", async () => {
  const result = await run("prompt", base, { reply: { context: "notice", ack: true }, writeOk: false })
  assert.equal(result.code, 0)
  assert.deepEqual(result.sent, [{ op: "done", outcome: "failed" }])
  assert.deepEqual(result.log.slice(0, 3), ["call:turn", "write:stdout:start", "write:stdout:end"])
})

test("a delegated agent never joins, claims or prints", async () => {
  for (const payload of [
    { ...base, agent_id: "agent-7", agent_type: "Explore" },
    { ...base, agent_id: "agent-7" },
    { ...base, agent_id: "" },
    { ...base, agent_id: null },
  ]) {
    for (const name of everyHook) {
      silent(await run(name, payload, { reply: { context: "notice", ack: true }, frames: [{ context: "notice", ack: true }] }))
    }
  }
})

test("a main session started with --agent still joins: agent_type alone is not delegation", async () => {
  const result = await run("prompt", { ...base, agent_type: "security-reviewer" }, { reply: { context: "notice", ack: true } })
  assert.equal(json(result.stdout).hookSpecificOutput.additionalContext, "notice")
})

test("the delegated-child environment variable keeps every hook silent", async () => {
  const w = world()
  try {
    for (const name of everyHook) {
      silent(await run(name, base, {
        env: { ...w.env, AGENT_CHAT_DELEGATED_CHILD: "1" }, reply: { context: "notice" }, frames: [{ context: "notice" }],
      }))
    }
  } finally { rmSync(w.root, { recursive: true, force: true }) }
})

test("a session start says that a config file with a second hard link keeps chat off", async () => {
  const w = world()
  try {
    linkSync(w.file, join(w.root, "second.json"))
    const result = await run("session-start", { ...base, source: "startup" }, { env: w.env })
    assert.equal(result.code, 0)
    assert.equal(result.connects, 0)
    assert.deepEqual(result.started, [])
    assert.deepEqual(result.stderr, [])
    assert.equal(result.stdout.length, 1)
    assert.deepEqual(json(result.stdout), {
      systemMessage: "SessionYard is off (CONFIG_HARD_LINKED): the config file has more than one hard link. Use a separate copy of the file.",
    })
    for (const value of [w.root, "synthetic-host-token"]) assert.equal(result.stdout[0].includes(value), false, value)
  } finally { rmSync(w.root, { recursive: true, force: true }) }
})

test("only a main session start speaks for a hard-linked config", async () => {
  const w = world()
  try {
    linkSync(w.file, join(w.root, "second.json"))
    for (const name of [...everyHook.filter(hook => hook !== "session-start"), "resume-wait", "mcp-call"]) {
      silent(await run(name, { ...base, source: "resume" }, { env: w.env }))
    }
    silent(await run("session-start", { ...base, agent_id: "agent-7" }, { env: w.env }))
    silent(await run("session-start", base, { env: { ...w.env, AGENT_CHAT_DELEGATED_CHILD: "1" } }))
  } finally { rmSync(w.root, { recursive: true, force: true }) }
})

// The refused record could have asked for the session check, and nobody reads it. Under a shared key, a call that passes here
// could name another live session.
test("a hard-linked config denies every sessionyard MCP call, and no other call", async () => {
  const w = world()
  try {
    linkSync(w.file, join(w.root, "second.json"))
    for (const change of [{}, { tool_input: { room: "r", session: "another" } }, { tool_input: { room: "r", session: "session-1" } }, { agent_id: "agent-7" }]) {
      const result = await run("mcp-call", { ...mcpCall, ...change }, { env: w.env })
      assert.equal(result.code, 0)
      const { hookSpecificOutput: output } = json(result.stdout)
      assert.deepEqual([output.hookEventName, output.permissionDecision], ["PreToolUse", "deny"])
      assert.match(output.permissionDecisionReason, /^SessionYard is off \(CONFIG_HARD_LINKED\)/)
    }
    silent(await run("mcp-call", { ...mcpCall, tool_name: "mcp__other__send" }, { env: w.env }))
  } finally { rmSync(w.root, { recursive: true, force: true }) }
})

test("a session start says nothing of a hard link for a file that is refused for another reason", async () => {
  const w = world()
  try {
    linkSync(w.file, join(w.root, "second.json"))
    chmodSync(w.file, 0o640)
    silent(await run("session-start", base, { env: w.env }))
    chmodSync(w.file, 0o600)
    const geteuid = process.geteuid
    const uid = geteuid()
    try {
      process.geteuid = () => uid + 1
      silent(await run("session-start", base, { env: w.env }))
    } finally { process.geteuid = geteuid }
    const link = join(w.root, "link.json")
    symlinkSync(w.file, link)
    // A private directory has more than one link too, and is no config file.
    for (const path of [link, w.state, join(w.root, "absent.json"), "chat.json"]) {
      silent(await run("session-start", base, { env: { AGENT_CHAT_CLAUDE_CONFIG: path } }))
    }
  } finally { rmSync(w.root, { recursive: true, force: true }) }
})

test("no config, a bad config or a bad payload keeps every hook silent", async () => {
  for (const env of [{}, { AGENT_CHAT_CLAUDE_CONFIG: "relative.json" }, { AGENT_CHAT_CLAUDE_CONFIG: "/nonexistent/chat.json" }]) {
    silent(await run("prompt", base, { env, reply: { context: "notice", ack: true } }))
  }
  for (const payload of ["", "not json", "[]", "null", "7", JSON.stringify({ permission_mode: "default" }),
    JSON.stringify({ session_id: "" }), JSON.stringify({ session_id: 7 })]) {
    silent(await run("prompt", payload, { reply: { context: "notice", ack: true } }))
  }
  silent(await run("nope", base))
})

test("a config directory that is not private keeps every hook silent", async () => {
  const w = world()
  chmodSync(w.state, 0o755)
  try { silent(await run("prompt", base, { env: w.env, reply: { context: "notice", ack: true } })) }
  finally { rmSync(w.root, { recursive: true, force: true }) }
})

test("a stop event reports the mode and prints nothing, whatever the receiver answers", async () => {
  const result = await run("stop", base, { reply: { context: "should never be printed", ack: true, message: "nor this" } })
  assert.equal(result.code, 0)
  assert.deepEqual(result.calls, [{ op: "stop", permission_mode: "default", owner_pid: 100, setup_hash: result.setup_hash }])
  assert.deepEqual(result.stdout.concat(result.stderr), [])
  assert.deepEqual(result.sent, [])
})

test("a session end asks the receiver to end and never starts one", async () => {
  const result = await run("session-end", { ...base, hook_event_name: "SessionEnd", reason: "other" }, { reply: { ok: true } })
  assert.equal(result.code, 0)
  assert.deepEqual(result.calls, [{ op: "end", owner_pid: 100 }])
  const gone = await run("session-end", base, { up: false })
  assert.equal(gone.code, 0)
  assert.deepEqual(gone.started, [])
})

// Issue #274: the receiver ends for this pid only while it is the process it follows.
test("a session end names the hook's parent process, so an end from a replaced process can be told apart", async () => {
  const result = await run("session-end", { ...base, hook_event_name: "SessionEnd", reason: "other" }, { ppid: () => 777, reply: { ok: true } })
  assert.deepEqual(result.calls, [{ op: "end", owner_pid: 777 }])
})

// Issue #193: only the prompt that starts the receiver asks it to wait for the join. What the start took comes off the time to
// wait for the reply, which stays 1.5 s longer than the receiver's patience and ends 0.5 s before the hook's own limit.
test("a prompt that starts the receiver asks it to wait for the join, inside the hook's own limit", async () => {
  for (const [startElapsedMs, patience, wait] of [[0, 6000, 7500], [1000, 6000, 7500], [2500, 4500, 6000]]) {
    const result = await run("prompt", base, { up: false, startElapsedMs })
    assert.deepEqual(result.calls, [
      { op: "turn", permission_mode: "default", patience_ms: patience, owner_pid: 100, wait_ms: patience, setup_hash: result.setup_hash },
    ], `a start of ${startElapsedMs} ms`)
    assert.deepEqual(result.waits, [wait])
    assert.ok(startElapsedMs + wait < LIMITS_MS.prompt)
  }
  const running = await run("prompt", base)
  assert.deepEqual(running.started, [])
  assert.equal("wait_ms" in running.calls[0], false, "a prompt that finds a running receiver waits for no join")
  assert.deepEqual(running.waits, [7500])
})

test("only a session start and a prompt start a missing receiver", async () => {
  for (const name of ["session-start", "prompt"]) {
    const result = await run(name, base, { up: false, reply: { context: null } })
    assert.deepEqual(result.started, ["session-1"], name)
    assert.equal(result.calls.length, 1, name)
  }
  for (const name of ["tool", "stop", "wait", "session-end"]) {
    const result = await run(name, base, { up: false, reply: { context: null } })
    assert.equal(result.code, 0, name)
    assert.deepEqual(result.started, [], name)
    assert.deepEqual(result.calls, [], name)
  }
})

test("only the idle-wake waiter ever exits with code 2", async () => {
  const hostile = [{ context: "notice", ack: true }, { context: "notice" }, { message: "m" }, { error: "bad_op" }, { disabled: true }, {}]
  for (const name of ["session-start", "prompt", "tool", "stop", "session-end"]) {
    for (const reply of hostile) {
      const result = await run(name, base, { reply })
      assert.equal(result.code, 0, `${name} ${JSON.stringify(reply)}`)
    }
  }
})

test("a receiver that never answers cannot hold a hook past its budget", async () => {
  const result = await run("prompt", base, { hang: true, sleep: () => delay(30) })
  assert.equal(result.code, 0)
  assert.deepEqual(result.stdout, [])
  assert.deepEqual(result.sent, [])
})

test("the waiter acknowledges the write only after stderr is flushed, then exits 2", async () => {
  const result = await run("wait", base, { frames: [{ context: "SessionYard notice.", ack: true }], writeDelay: 20 })
  assert.equal(result.code, 2)
  assert.deepEqual(result.stderr, ["SessionYard notice."])
  assert.deepEqual(result.stdout, [])
  assert.deepEqual(result.log, ["send:wait", "write:stderr:start", "write:stderr:end", "send:done", "close"])
  assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 50, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }, { op: "done", outcome: "written" }])
})

test("a waiter whose stderr write failed exits 0 and reports failed", async () => {
  const result = await run("wait", base, { frames: [{ context: "notice", ack: true }], writeOk: false })
  assert.equal(result.code, 0)
  assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 50, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }, { op: "done", outcome: "failed" }])
})

test("a waiter never writes an oversized notice", async () => {
  for (const context of ["x".repeat(MAX_OUTPUT_BYTES + 1), "€".repeat(3400)]) {
    const result = await run("wait", base, { frames: [{ context, ack: true }] })
    assert.equal(result.code, 0)
    assert.deepEqual(result.stderr, [])
    assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 50, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }, { op: "done", outcome: "refused" }])
  }
  const exact = await run("wait", base, { frames: [{ context: "y".repeat(MAX_OUTPUT_BYTES), ack: true }] })
  assert.equal(exact.code, 2)
  assert.equal(exact.stderr[0].length, MAX_OUTPUT_BYTES)
})

test("a waiter that is cancelled, disabled, closed or out of hold leaves quietly", async () => {
  for (const frames of [[{ cancelled: true }], [{ disabled: true }], [null], [{ context: "" }], []]) {
    const result = await run("wait", base, { frames, holdMs: 30 })
    assert.equal(result.code, 0, JSON.stringify(frames))
    assert.deepEqual(result.stderr.concat(result.stdout), [])
    assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 30, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }], "no acknowledgement for a notice it never wrote")
  }
})

test("a waiter whose parent process vanished leaves without waiting out the hold", async () => {
  let reads = 0
  const started = Date.now()
  const result = await run("wait", base, { ppid: () => (reads++ === 0 ? 100 : 1), orphanMs: 10, holdMs: 3000 })
  assert.equal(result.code, 0)
  assert.deepEqual(result.stderr, [])
  assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 3000, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }])
  assert.ok(Date.now() - started < 1500, "the orphan check, not the hold, ended the wait")
})

// Issue #133: the waiter holds for the configured `idleWakeHoldSeconds`, clamped between the shortest and the longest hold. A refused config
// also exits 0 and says nothing, the same as a waiter that held, so these cases check what a refusal cannot show: the
// waiter connected and sent its `wait` frame (`sent`), and it asked the connection for the hold the config names
// (`holds`). `holdMs: null` takes the test seam away, so the config alone decides.
test("the effective hold is the configured seconds, raised to the shortest hold, cut to the longest, and the default when none is usable", () => {
  assert.equal(HOLD_MS, 3_540_000, "59 minutes by default")
  assert.equal(MIN_HOLD_MS, 10_000, "10 seconds at least")
  assert.equal(MAX_HOLD_MS, 8_385_000, "8,385 seconds at most")
  assert.equal(effectiveHoldMs(undefined), HOLD_MS)
  // A hold below the floor is raised, never refused.
  for (const seconds of [1, 2, 9]) assert.equal(effectiveHoldMs(seconds), MIN_HOLD_MS, String(seconds))
  assert.equal(effectiveHoldMs(MIN_HOLD_MS / 1000), MIN_HOLD_MS)
  assert.equal(effectiveHoldMs(MIN_HOLD_MS / 1000 + 1), MIN_HOLD_MS + 1000)
  assert.equal(effectiveHoldMs(MAX_HOLD_MS / 1000), MAX_HOLD_MS)
  for (const seconds of [MAX_HOLD_MS / 1000 + 1, 10_000, 86_400, Number.MAX_SAFE_INTEGER]) {
    assert.equal(effectiveHoldMs(seconds), MAX_HOLD_MS, String(seconds))
  }
  // The loader refuses these. The function still never returns a zero, negative or NaN hold.
  for (const unusable of [0, -1, 0.5, 1.5, "60", "", null, true, [60], {}, Number.NaN, Infinity, -Infinity]) {
    assert.equal(effectiveHoldMs(unusable), HOLD_MS, String(unusable))
  }
})

test("the waiter holds for the configured seconds, raises a shorter hold, clamps a longer one and keeps the default when none is set", async () => {
  const cap = MAX_HOLD_MS / 1000
  for (const [seconds, expected] of [
    [undefined, HOLD_MS], [1, MIN_HOLD_MS], [9, MIN_HOLD_MS], [10, 10_000], [11, 11_000], [120, 120_000], [3540, HOLD_MS],
    [cap, MAX_HOLD_MS], [cap + 1, MAX_HOLD_MS], [86_400, MAX_HOLD_MS], [Number.MAX_SAFE_INTEGER, MAX_HOLD_MS],
  ]) {
    // A cancel frame ends the wait at once, so the case does not wait out the hold it measures.
    const result = await run("wait", base, {
      config: seconds === undefined ? {} : { idleWakeHoldSeconds: seconds }, holdMs: null, frames: [{ cancelled: true }],
    })
    assert.equal(result.code, 0, String(seconds))
    assert.deepEqual(result.sent, [{ op: "wait", hold_ms: expected, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }], `${seconds}: the waiter registered and named its hold`)
    assert.deepEqual(result.holds, [expected], String(seconds))
  }
})

// The receiver cannot see the hook's timer, so the wait frame names the hold the waiter asks the connection for: the
// same value, whether it comes from the config or from the test seam.
test("the wait frame carries hold_ms equal to the effective hold the waiter asks the connection for", async () => {
  for (const [config, holdMs] of [[{}, null], [{ idleWakeHoldSeconds: 120 }, null], [{ idleWakeHoldSeconds: 1 }, null], [{}, 50]]) {
    const result = await run("wait", base, { config, holdMs, frames: [{ cancelled: true }] })
    assert.equal(result.holds.length, 1)
    assert.deepEqual(result.sent, [{ op: "wait", hold_ms: result.holds[0], started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }], JSON.stringify([config, holdMs]))
  }
})

// The receiver registers the waiter when it handles the frame, which can be before the hook's send completes. The
// hook's hold therefore starts before the send: a send that completes 30 s late leaves 30 s less to wait, so the hook
// never outlasts the receiver's view of its hold by more than the receiver's safety margin.
test("the hold starts before the wait frame is sent: a send that completes late shortens the wait by that time", async () => {
  const result = await run("wait", base, { holdMs: 3_540_000, sendElapsedMs: 30_000, frames: [{ cancelled: true }] })
  assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 3_540_000, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }])
  assert.deepEqual(result.holds, [3_510_000])
})

// The hold bounds how long the hook waits for a frame, not whether it shows one it already has. A context frame that
// the receiver wrote while the hold ran is still shown when the hook resumes after a stall: dropping it would leave the
// write unconfirmed (`uncertain`) and show nothing. Claude Code's own timeout stays the hard limit. With nothing
// queued, a hook whose hold is spent leaves at once.
test("a hook that resumes after its hold is spent shows a context frame already queued, and otherwise leaves quietly", async () => {
  const shown = await run("wait", base, { holdMs: 10_000, sendElapsedMs: 12_000, frames: [{ context: "queued notice" }] })
  assert.deepEqual(shown.holds, [0])
  assert.equal(shown.code, 2)
  assert.deepEqual(shown.stderr, ["queued notice"])
  assert.deepEqual(shown.sent.at(-1), { op: "done", outcome: "written" })
  const quiet = await run("wait", base, { holdMs: 10_000, sendElapsedMs: 12_000 })
  assert.deepEqual(quiet.holds, [0])
  assert.equal(quiet.code, 0)
  assert.deepEqual(quiet.stderr, [])
  assert.equal(quiet.sent.length, 1, "no receipt")
})

// Issue #228: a delivery names the last moment for its write. A hook that was paused past it, by a stall or a host suspend, writes
// nothing, does not wake the session and says so; its own monotonic clock can have stood still meanwhile.
test("a hook paused between the receipt of a delivery and its write writes only before the delivery's write_by", async () => {
  const frame = { context: "notice", ack: true, write_by: 5000 }
  for (const [name, stream] of [["wait", "stderr"], ["prompt", "stdout"], ["tool", "stdout"]]) {
    for (const [pauseMs, writes] of [[4999, true], [5000, false], [60_000, false]]) {
      const result = await run(name, base, { frames: [frame], reply: frame, pauseMs })
      const what = `${name}, paused ${pauseMs} ms`
      assert.equal(result.code, writes && name === "wait" ? 2 : 0, what)
      assert.equal(result[stream].length, writes ? 1 : 0, what)
      assert.deepEqual(result.sent.at(-1), { op: "done", outcome: writes ? "written" : "refused" }, what)
    }
  }
})

test("a delivery without write_by, from an older receiver, is written however long the hook was paused", async () => {
  const frame = { context: "notice", ack: true }
  for (const [name, code] of [["wait", 2], ["prompt", 0]]) {
    const result = await run(name, base, { frames: [frame], reply: frame, pauseMs: 60_000 })
    assert.equal(result.code, code, name)
    assert.deepEqual(result.sent.at(-1), { op: "done", outcome: "written" }, name)
  }
})

// The test seam `holdMs` wins over the config, so a case that must see the hold run out does not wait for the
// 10-second floor. The e2e suite runs the real 10-second hold.
test("when the hold runs out the waiter leaves quietly and sends no receipt, and the seam wins over the config", async () => {
  const result = await run("wait", base, { config: { idleWakeHoldSeconds: 1 }, holdMs: 50 })
  assert.equal(result.code, 0)
  assert.deepEqual(result.stdout.concat(result.stderr), [])
  assert.deepEqual(result.sent, [{ op: "wait", hold_ms: 50, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash }], "it registered, naming its hold, waited and acknowledged nothing: no done frame")
  assert.deepEqual(result.holds, [50])
})

test("a bad idleWakeHoldSeconds keeps the waiter silent: no connection, no wait, no output", async () => {
  for (const idleWakeHoldSeconds of [0, -1, 1.5, "60", null]) {
    silent(await run("wait", base, {
      config: { idleWakeHoldSeconds }, holdMs: null, frames: [{ context: "notice", ack: true }],
    }))
  }
})

// Issue #345: a call to the shared MCP service names the session of this hook's payload.
const mcpCall = { ...base, hook_event_name: "PreToolUse", tool_name: "mcp__sessionyard__send", tool_input: { room: "r", body: "synthetic body" } }
const naming = { config: { mcpSessionArgument: true } }
const OLD_SERVER = "agent-chat" // the hook accepts the old name of the server entry for one release

test("a sessionyard MCP call gets the session beside its whole input, with no permission decision and no receiver", async () => {
  const result = await run("mcp-call", mcpCall, naming)
  assert.equal(result.code, 0)
  assert.deepEqual(json(result.stdout), {
    hookSpecificOutput: { hookEventName: "PreToolUse", updatedInput: { room: "r", body: "synthetic body", session: "session-1" } },
  })
  assert.equal(result.connects, 0)
  assert.deepEqual(result.started, [])
})

test("a call under the old name of the MCP server gets the session, and is denied for a delegated child", async () => {
  const old = { ...mcpCall, tool_name: `mcp__${OLD_SERVER}__send` }
  assert.equal(json((await run("mcp-call", old, naming)).stdout).hookSpecificOutput.updatedInput.session, "session-1")
  assert.equal(json((await run("mcp-call", { ...old, agent_id: "agent-7" }, naming)).stdout).hookSpecificOutput.permissionDecision, "deny")
  const child = await run("mcp-call", old, { env: { AGENT_CHAT_DELEGATED_CHILD: "1" } })
  assert.equal(json(child.stdout).hookSpecificOutput.permissionDecision, "deny")
  silent(await run("mcp-call", { ...old, tool_name: `mcp__${OLD_SERVER}-other__send` }, naming))
})

test("an MCP call keeps its input when the setting is off, the tool is another one, the session matches or input is not an object", async () => {
  for (const config of [{}, { mcpSessionArgument: false }]) {
    silent(await run("mcp-call", mcpCall, { config }))
    silent(await run("mcp-call", { ...mcpCall, agent_id: "agent-7" }, { config }))
  }
  silent(await run("mcp-call", mcpCall, { ...naming, env: {} }))
  for (const change of [
    { tool_name: "mcp__other__send" }, { tool_name: "mcp__sessionyard-other__send" }, { tool_name: "Bash" }, { tool_name: undefined },
    { tool_input: { session: "session-1" } }, { tool_input: null }, { tool_input: undefined }, { tool_input: [] },
  ]) silent(await run("mcp-call", { ...mcpCall, ...change }, naming))
})

test("an MCP call with mcpSessionArgument denies a mismatched session, a delegated agent or a missing session_id", async () => {
  for (const change of [
    { tool_input: { room: "r", body: "synthetic body", session: "another" } },
    { tool_input: { body: "synthetic body", session: "" } },
    { tool_input: { body: "synthetic body", session: null } },
    { tool_input: { body: "synthetic body", session: 42 } },
    { agent_id: "agent-7" },
    { agent_id: "agent-7", tool_input: { body: "synthetic body", session: "another" } },
    { agent_id: "" },
    { agent_id: null },
    { session_id: "" },
    { session_id: undefined },
    { session_id: "", tool_input: { body: "synthetic body", session: "another" } },
  ]) {
    const result = await run("mcp-call", { ...mcpCall, ...change }, naming)
    assert.equal(result.code, 0, JSON.stringify(change))
    const output = json(result.stdout)?.hookSpecificOutput
    assert.equal(output?.hookEventName, "PreToolUse", JSON.stringify(change))
    assert.equal(output?.permissionDecision, "deny", JSON.stringify(change))
    assert.equal(typeof output?.permissionDecisionReason, "string", JSON.stringify(change))
    assert.ok(output.permissionDecisionReason.length > 0, JSON.stringify(change))
    assert.equal(result.connects, 0, JSON.stringify(change))
    assert.deepEqual(result.started, [], JSON.stringify(change))
  }
  const mainWithAgentType = await run("mcp-call", { ...mcpCall, agent_type: "Explore" }, naming)
  assert.deepEqual(json(mainWithAgentType.stdout), {
    hookSpecificOutput: { hookEventName: "PreToolUse", updatedInput: { room: "r", body: "synthetic body", session: "session-1" } },
  })
  const w = world({ mcpSessionArgument: true })
  chmodSync(w.state, 0o755)
  try {
    const denied = await run("mcp-call", { ...mcpCall, tool_input: { body: "synthetic body", session: "another" } }, { env: w.env })
    assert.equal(json(denied.stdout)?.hookSpecificOutput?.permissionDecision, "deny")
  } finally { rmSync(w.root, { recursive: true, force: true }) }
})

test("AGENT_CHAT_DELEGATED_CHILD=1 denies sessionyard MCP calls even without config or mcpSessionArgument", async () => {
  for (const env of [{ AGENT_CHAT_DELEGATED_CHILD: "1" }, { ...naming.env, AGENT_CHAT_DELEGATED_CHILD: "1" }]) {
    for (const tool_input of [{ body: "synthetic body" }, { body: "synthetic body", session: "another" }]) {
      const result = await run("mcp-call", { ...mcpCall, tool_input }, { env })
      assert.equal(result.code, 0)
      const output = json(result.stdout)?.hookSpecificOutput
      assert.equal(output?.hookEventName, "PreToolUse")
      assert.equal(output?.permissionDecision, "deny")
      assert.ok(output?.permissionDecisionReason?.length > 0)
      assert.equal(result.connects, 0)
      assert.deepEqual(result.started, [])
    }
    silent(await run("mcp-call", { ...mcpCall, tool_name: "mcp__other__send" }, { env }))
    silent(await run("mcp-call", { ...mcpCall, tool_name: "Bash" }, { env }))
  }
})

// SessionStart names a `source` and no `permission_mode`.
const resumed = { session_id: "session-1", hook_event_name: "SessionStart", source: "resume" }

test("a resume wait starts a missing receiver, waits as the Stop waiter does and exits 2 with the notice", async () => {
  const result = await run("resume-wait", resumed, { up: false, frames: [{ context: "SessionYard notice.", ack: true }] })
  assert.equal(result.code, 2)
  assert.deepEqual(result.started, ["session-1"])
  assert.deepEqual(result.stderr, ["SessionYard notice."])
  assert.deepEqual(result.stdout, [])
  assert.deepEqual(result.sent, [
    { op: "wait", hold_ms: 50, started_at: 0, owner_pid: 100, setup_hash: result.setup_hash, resume: true },
    { op: "done", outcome: "written" },
  ])
})

test("a resume wait passes on a mode that the input names", async () => {
  const result = await run("resume-wait", { ...resumed, permission_mode: "plan", session_title: "my name" }, { frames: [{ cancelled: true }] })
  assert.equal(result.sent[0].title, "my name")
  assert.equal(result.code, 0)
  assert.equal(result.sent[0].permission_mode, "plan")
})

test("a resume wait does nothing for any other SessionStart source", async () => {
  for (const source of ["startup", "clear", "compact", "fork", undefined]) {
    const result = await run("resume-wait", { ...resumed, source }, { up: false, frames: [{ context: "notice", ack: true }] })
    assert.equal(result.code, 0, String(source))
    assert.equal(result.connects, 0, String(source))
    assert.deepEqual(result.started, [], String(source))
    assert.deepEqual(result.sent.concat(result.stderr), [], String(source))
  }
})

test("a resume wait that a replaced receiver refuses asks once more", async () => {
  const result = await run("resume-wait", resumed, { frames: [{ retired: true }, { context: "SessionYard notice.", ack: true }] })
  assert.equal(result.code, 2)
  assert.deepEqual(result.sent.map(frame => frame.op), ["wait", "wait", "done"])
  const twice = await run("resume-wait", resumed, { frames: [{ retired: true }, { retired: true }] })
  assert.equal(twice.code, 0)
})

test("the second request of a resume wait gets only what is left of the hold", async () => {
  const frames = [{ retired: true }, { cancelled: true }]
  const late = await run("resume-wait", resumed, { frames, holdMs: 1000, sendElapsedMs: 400 })
  assert.deepEqual(late.sent.map(frame => frame.hold_ms), [1000, 600])
  assert.deepEqual(late.holds, [600, 200])
  const over = await run("resume-wait", resumed, { frames, holdMs: 1000, sendElapsedMs: 1000 })
  assert.deepEqual([over.code, over.sent.length], [0, 1])
})

// Both SessionStart hooks start in the same second. They share the start lock of the state directory (`connectOrStart`).
test("the two resume hooks that run at once start one receiver", async () => {
  const shared = { world: world(), started: [] }
  try {
    const results = await Promise.all([
      run("session-start", resumed, { up: false, shared }),
      run("resume-wait", resumed, { up: false, shared, frames: [{ cancelled: true }] }),
    ])
    assert.deepEqual(shared.started, ["session-1"])
    assert.deepEqual(results.map(result => result.code), [0, 0])
    assert.deepEqual(results[0].calls.map(call => call.op), ["start"])
    assert.deepEqual(results[1].sent.map(frame => frame.op), ["wait"])
  } finally { rmSync(shared.world.root, { recursive: true, force: true }) }
})

test("receiverEnv forwards only the config and the key digest", () => {
  const config = { AGENT_CHAT_CLAUDE_CONFIG: "/etc/agent-chat/claude-code.json" }
  const env = { ...config, HOME: "/root", AGENT_CHAT_CONNECTION_KEY: "synthetic", SYNTHETIC_CREDENTIAL: "synthetic" }
  assert.deepEqual(receiverEnv(env, null), config)
  assert.deepEqual(receiverEnv(env, "digest-1"), { ...config, AGENT_CHAT_CONNECTION_KEY_DIGEST: "digest-1" })
})
