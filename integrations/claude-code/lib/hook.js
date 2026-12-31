// Hook commands. Claude Code runs one short-lived process per hook event. Each
// asks the session's receiver (lib/receiver.js) over its private socket and
// prints at most one documented output. Only `mcp-call` needs no receiver.
//
// Every refusal exits 0, and is silent except with a hard-linked config file:
// a session start then says so, and a call to the agent-chat MCP server is
// denied. A hook must never block a prompt, a tool result or a stop. Only the idle-wake waiter exits 2, and only after the
// notice is written, because that is the documented way for an asyncRewake hook
// to wake the model. A delegated agent never joins and never receives a
// delivery: a payload that carries `agent_id` is ignored, and so is a process
// that inherited AGENT_CHAT_DELEGATED_CHILD=1 (the config loader refuses it).
// With `mcpSessionArgument` enabled, `mcp-call` exits 0 and emits
// `permissionDecision: "deny"` for a mismatched `session`, a missing
// `session_id`, or a delegated payload carrying `agent_id`. With
// `AGENT_CHAT_DELEGATED_CHILD=1`, `mcp-call` also denies `mcp__agent-chat__*`
// calls while exiting 0.
import { spawn, spawnSync } from "node:child_process"
import { fileURLToPath } from "node:url"
import { CLAUDE_CHAT_CONFIG_ENV, CONNECTION_KEY_DIGEST_ENV, loadConfig } from "./config.js"
import { linkRefusal } from "./config-core.js"
import { assertPrivateDirectory, connect, connectOrStart, paths, setupHash, sinceReader } from "./ipc.js"
import { MAX_OUTPUT_BYTES } from "./channel.js"
import { connectionKey } from "./worker.js"
import { NATIVE_WORKER_ENV, nativeWorker } from "./worker-core.js"

// hooks/hooks.json sets the matching `timeout` values in seconds. Claude Code
// enforces the timeout of an asyncRewake hook, so the waiter always leaves before
// it: after HOLD_MS by default, and after at most MAX_HOLD_MS when the config asks
// for a longer hold. MIN_HOLD_MS is the other end: the receiver's first poll comes
// 2,000 ms after the waiter registers (POLL_MS in lib/receiver.js), so a shorter
// hold could end before a message that was already queued is ever seen.
// test/plugin.test.js pins these relations.
export const HOLD_MS = 3_540_000
export const MIN_HOLD_MS = 10_000
export const MAX_HOLD_MS = 8_385_000

// The hold, in milliseconds, for a configured number of seconds: the default when
// none is configured, raised to the minimum and cut to the maximum otherwise. It
// names no harness and reads no state, so another package can copy it. The config
// loader refuses a value that is not a positive integer; this falls back to the
// default for one, so a bad value can never make the hold zero or NaN.
export const effectiveHoldMs = seconds => (
  Number.isInteger(seconds) && seconds > 0 ? Math.min(Math.max(seconds * 1000, MIN_HOLD_MS), MAX_HOLD_MS) : HOLD_MS
)

export const LIMITS_MS = { "session-start": 13_000, prompt: 9_000, "mcp-call": 4_000, tool: 9_000, stop: 4_000, "session-end": 1_000 }
const PATIENCE_MS = 6_000
// A turn hook's reply comes within its own limit: what the connect (and a receiver start) took comes off the REPLY_MS it waits,
// EXIT_MS stays for the write, the receipt and the exit, and the receiver's patience ends REPLY_MARGIN_MS before that wait.
const REPLY_MS = 7_500
const REPLY_MARGIN_MS = 1_500
const EXIT_MS = 500
const MAX_STDIN = 32 * 1024 * 1024
const ORPHAN_MS = 5_000
const RECEIVER = fileURLToPath(new URL("../scripts/receiver.js", import.meta.url))
const NATIVE_RECEIVER_ENV = "AGENT_CHAT_NATIVE_RECEIVER"
const PROBE_MS = 1_000 // less than half of the shortest `startMs` below, so that Node can still start and join after it

// The cap is on characters; a UTF-8 byte count is never smaller, so one bound serves.
const fits = text => text.length <= MAX_OUTPUT_BYTES && Buffer.byteLength(text, "utf8") <= MAX_OUTPUT_BYTES

// A delivery names the last moment for its write (`write_by`). After it the receiver has settled the attempt `uncertain`, so a hook
// that was paused, or slept with the host, writes nothing and answers `refused`. An older receiver names none.
const sinceOf = io => io.since ?? sinceReader(process.platform)
const lapsed = (reply, io) => "write_by" in reply && reply.write_by !== undefined
  && (typeof reply.write_by !== "number" || !Number.isFinite(reply.write_by) || sinceOf(io)() >= reply.write_by)

// agent_chat.models.Heartbeat: <=128 characters, <=512 UTF-8 bytes, no control
// or bidirectional characters. An unusable advisory title is omitted. The rules
// of `safeTitle` in the Pi package; a lone surrogate, which the worker refuses, is replaced too.
const BIDI = /[\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g
function safeTitle(value) {
  if (typeof value !== "string") return undefined
  const cleaned = value.toWellFormed().replace(/[\u0000-\u001f\u007f-\u009f]/g, " ").replace(BIDI, "").replace(/\s+/g, " ").trim()
  let out = ""
  let characters = 0
  for (const character of cleaned) {
    if (characters >= 128 || Buffer.byteLength(out + character, "utf8") > 512) break
    out += character
    characters += 1
  }
  return out.trim() || undefined
}

async function readPayload(stream) {
  const chunks = []
  let size = 0
  for await (const chunk of stream) {
    size += chunk.length
    if (size > MAX_STDIN) return null
    chunks.push(chunk)
  }
  try {
    const value = JSON.parse(Buffer.concat(chunks).toString("utf8"))
    return value !== null && typeof value === "object" && !Array.isArray(value) ? value : null
  } catch { return null }
}

// One request, one reply, and a write receipt when the reply carries context. Null when the receiver retired (`again`).
// `notice` goes to the user beside the reply's own message.
async function converse(link, event, request, waitMs, io, notice = null) {
  try {
    const reply = await link.call(request, waitMs)
    if (reply.retired === true) return null
    const output = {}
    const message = [typeof reply.message === "string" ? reply.message.slice(0, 500) : "", notice].filter(Boolean).join("\n")
    if (message) output.systemMessage = message
    let outcome = "written"
    if (typeof reply.context === "string" && reply.context) {
      if (fits(reply.context) && !lapsed(reply, io)) output.hookSpecificOutput = { hookEventName: event, additionalContext: reply.context }
      else outcome = "refused"
    }
    if (Object.keys(output).length && !(await io.write("stdout", `${JSON.stringify(output)}\n`))) outcome = "failed"
    if (reply.ack === true) await link.send({ op: "done", outcome })
    return 0
  } finally { link.close() }
}

// A receiver that runs with another config or connection key than this hook's ends its instance and answers `retired` (`handle`
// in lib/receiver.js). The request then goes once more, and starts the next receiver: a tool hook too, because a turn that has
// begun may have no later prompt, and a session without a receiver cannot be woken.
const again = async ask => (await ask(false)) ?? (await ask(true)) ?? 0

async function quiet(link, request, waitMs) {
  try { await link.call(request, waitMs) } finally { link.close() }
  return 0
}

// The asyncRewake waiter: it holds the connection open and exits 2 with the
// notice on stderr when the receiver delivers one. Everything else, including
// the hold running out and a vanished parent process, exits 0 without output.
// The hold is the configured `idleWakeHoldSeconds`, clamped to the limits; `io.holdMs` is the
// test seam and wins when set. `spent` is what an earlier request of the same hook used of it (see `resume-wait`).
async function waitForWake(link, io, config, setup, resume = {}, spent = 0) {
  const origin = io.ppid()
  // The receiver cannot see this hook's timer, so the wait frame names the hold it is about to take.
  const hold = (io.holdMs ?? effectiveHoldMs(config.idleWakeHoldSeconds)) - Math.floor(spent)
  if (hold <= 0) { link.close(); return 0 }
  // The hold starts before the frame is sent, and `started_at` says when, on the clock the receiver reads too: a frame that it
  // handles late does not extend its view of the hold. An older receiver counts the hold from when it handles the frame.
  const startedAt = sinceOf(io)()
  const mono = io.mono ?? (() => performance.now())
  const started = mono()
  let watch
  try {
    if (!(await link.send({ op: "wait", hold_ms: hold, started_at: startedAt, owner_pid: origin, ...setup, ...resume }))) return 0
    const orphan = new Promise(resolve => {
      watch = setInterval(() => { if (io.ppid() !== origin) resolve(null) }, io.orphanMs ?? ORPHAN_MS)
    })
    const reply = await Promise.race([link.next(Math.max(0, hold - Math.floor(mono() - started))), orphan])
    if (reply?.retired === true) return null // only a resume waiter is told this (see `again`)
    const context = reply?.context
    if (typeof context !== "string" || !context) return 0
    const ok = fits(context) && !lapsed(reply, io)
    const written = ok && (await io.write("stderr", context))
    await link.send({ op: "done", outcome: !ok ? "refused" : written ? "written" : "failed" })
    return written ? 2 : 0
  } finally {
    clearInterval(watch)
    link.close()
  }
}

// With `mcpSessionArgument`, a call to the agent-chat MCP server names this session. `updatedInput` replaces the whole input, so
// it repeats what the model sent. There is no `permissionDecision` on allowed calls: the hook must not grant the call. A
// matching `session` stays unchanged; a mismatched `session`, a missing `session_id` or a delegated call (`agent_id`) is denied.
const MCP_TOOLS = "mcp__agent-chat__"

async function denyToolCall(io, reason) {
  const output = { hookEventName: "PreToolUse", permissionDecision: "deny", permissionDecisionReason: reason }
  await io.write("stdout", `${JSON.stringify({ hookSpecificOutput: output })}\n`)
  return 0
}

async function nameSession(payload, config, io) {
  const { tool_name: tool, tool_input: input } = payload
  if (config.mcpSessionArgument !== true || typeof tool !== "string" || !tool.startsWith(MCP_TOOLS)) return 0
  if ("agent_id" in payload) {
    return denyToolCall(io, "Delegated sessions cannot call agent-chat MCP tools when mcpSessionArgument is enabled.")
  }
  if (typeof payload.session_id !== "string" || !payload.session_id) {
    return denyToolCall(io, "Cannot verify the calling session ID for this agent-chat MCP call.")
  }
  if (input === null || typeof input !== "object" || Array.isArray(input)) return 0
  if (Object.hasOwn(input, "session")) {
    if (input.session === payload.session_id) return 0
    return denyToolCall(io, "The session argument must match the calling session.")
  }
  const output = { hookEventName: "PreToolUse", updatedInput: { ...input, session: payload.session_id } }
  await io.write("stdout", `${JSON.stringify({ hookSpecificOutput: output })}\n`)
  return 0
}

async function dispatch(name, { payload, config, where, io }) {
  const mode = typeof payload.permission_mode === "string" ? payload.permission_mode : undefined
  // Only a session start, a prompt, a resume wait and a repeated request (`again`) start a missing
  // receiver; tool, stop and end events just connect, so a receiver that cannot start costs one refused
  // connect per tool call and nothing more.
  let startedReceiver = false
  const key = connectionKey(io.env)
  const setup = { setup_hash: setupHash(config, key.hash) }
  // Claude Code names `session_title` at SessionStart and UserPromptSubmit, and only for a session with a custom title.
  const title = safeTitle(payload.session_title)
  const named = title === undefined ? {} : { title }
  const open = startMs => (startMs
    ? connectOrStart(where, {
      start: () => { startedReceiver = true; io.startReceiver(config, payload.session_id, key.hash) }, connectImpl: io.connect, startMs,
    })
    : io.connect(where.socket))
  // Every hook names its parent. hooks/hooks.json uses the exec form (`args`) and scripts/wait.sh replaces
  // itself, so no shell stays between: that is Claude Code. A session resumed in a new process reattaches to the old receiver, which must then watch
  // the new one and ignore a late end from the old one (`handle` in lib/receiver.js).
  // Only the prompt that started the receiver waits for its join (`wait_ms`), so that this turn already has the new binding.
  const mono = io.mono ?? (() => performance.now())
  const began = mono()
  const turn = async (event, startMs) => {
    const link = await open(startMs)
    const waitMs = Math.min(REPLY_MS, LIMITS_MS[name] - EXIT_MS - Math.ceil(mono() - began))
    const patience = Math.min(PATIENCE_MS, waitMs - REPLY_MARGIN_MS)
    const request = { op: "turn", permission_mode: mode, patience_ms: patience, owner_pid: io.ppid(), ...setup, ...(startedReceiver ? { wait_ms: patience } : {}), ...named }
    return converse(link, event, request, waitMs, io)
  }
  switch (name) {
    case "session-start":
      return again(async () => converse(await open(4_000), "SessionStart", { op: "start", wait_ms: 5_000, owner_pid: io.ppid(), ...setup, ...named }, 8_000, io, key.notice))
    case "prompt": return again(() => turn("UserPromptSubmit", 2_500))
    case "tool": return again(repeat => turn("PostToolUse", repeat ? 2_500 : 0))
    case "stop": return quiet(await open(0), { op: "stop", permission_mode: mode, owner_pid: io.ppid(), ...setup }, 3_500)
    case "wait": return waitForWake(await open(0), io, config, setup)
    // A resumed session has had no turn, so no Stop started a waiter. This one runs beside `session-start` and can reach the
    // receiver first, so it starts a missing one and replaces an outdated one the same way. The SessionStart input names no
    // permission mode; one that it does name is passed on.
    case "resume-wait": {
      if (payload.source !== "resume") return 0
      const resume = { resume: true, ...(mode === undefined ? {} : { permission_mode: mode }), ...named }
      let first // one hold for both requests: a replaced receiver can take seconds to answer the first one
      return again(async () => {
        const link = await open(4_000)
        first ??= mono()
        return waitForWake(link, io, config, setup, resume, mono() - first)
      })
    }
    default: return quiet(await open(0), { op: "end", owner_pid: io.ppid() }, 800)
  }
}

export async function runHook(name, io) {
  const limit = LIMITS_MS[name]
  if (limit === undefined && name !== "wait" && name !== "resume-wait") return 0
  const payload = await readPayload(io.stdin)
  if (!payload) return 0
  if (name === "mcp-call" && io.env.AGENT_CHAT_DELEGATED_CHILD === "1") {
    if (typeof payload.tool_name !== "string" || !payload.tool_name.startsWith(MCP_TOOLS)) return 0
    try {
      return await Promise.race([
        denyToolCall(io, "Delegated child sessions cannot call agent-chat MCP tools."),
        io.sleep(limit).then(() => 0),
      ])
    } catch { return 0 }
  }
  const config = loadConfig(io.env)
  if (!config) {
    const refusal = linkRefusal(io.env, CLAUDE_CHAT_CONFIG_ENV)
    if (!refusal) return 0
    // The refused record may ask for `mcpSessionArgument`: without that check, a call could name another session.
    if (name === "mcp-call") {
      return typeof payload.tool_name === "string" && payload.tool_name.startsWith(MCP_TOOLS) ? denyToolCall(io, refusal) : 0
    }
    if (name === "session-start" && !("agent_id" in payload)) {
      await io.write("stdout", `${JSON.stringify({ systemMessage: refusal })}\n`)
    }
    return 0
  }
  if (name === "mcp-call") {
    try { return await Promise.race([nameSession(payload, config, io), io.sleep(limit).then(() => 0)]) }
    catch { return 0 }
  }
  if ("agent_id" in payload) return 0
  const sessionId = payload.session_id
  if (typeof sessionId !== "string" || !sessionId) return 0
  try {
    const resolved = { ...config, directory: assertPrivateDirectory(config.directory) }
    const where = paths(resolved.directory, sessionId)
    const task = dispatch(name, { payload, config: resolved, where, io })
    return limit === undefined ? await task : await Promise.race([task, io.sleep(limit).then(() => 0)])
  } catch { return 0 }
}

// The whole environment of a receiver: the config path, the digest of the connection key, when there is one, and the
// variable that selects the worker, when it is set. The native receiver gets GOMAXPROCS=1 too (`startReceiver`).
export function receiverEnv(env, keyHash) {
  const out = { [CLAUDE_CHAT_CONFIG_ENV]: env[CLAUDE_CHAT_CONFIG_ENV] }
  if (keyHash !== null) out[CONNECTION_KEY_DIGEST_ENV] = keyHash
  if (env[NATIVE_WORKER_ENV] !== undefined) out[NATIVE_WORKER_ENV] = env[NATIVE_WORKER_ENV]
  return out
}

export function nodeIo() {
  // A reader that closed the pipe gets EPIPE twice: through the write callback, which
  // reports the write as failed, and then as an 'error' event. Left unhandled, that
  // event ends the hook with a trace before it can send its receipt.
  for (const stream of [process.stdout, process.stderr]) stream.on("error", () => {})
  return {
    stdin: process.stdin,
    env: process.env,
    connect,
    ppid: () => process.ppid,
    mono: () => performance.now(),
    sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
    write: (stream, text) => new Promise(resolve => {
      try { process[stream].write(text, error => resolve(!error)) } catch { resolve(false) }
    }),
    // The receiver must outlive this hook and carry no session credential: it is
    // detached, its stdio is ignored and receiverEnv is its whole environment.
    // The native receiver is for Linux only: elsewhere it has no clock that counts a suspend, and would hand nothing over. The
    // Node receiver then starts the native worker, as each package does.
    // The native receiver is the native worker's program and does the worker's work itself, so AGENT_CHAT_NATIVE_WORKER=0
    // selects Node too (#350). It must first answer a probe with its name: `connectOrStart` holds the start lock here. After a
    // good probe Node follows once, only when no process started: two receivers would join for one start. A Node receiver in
    // place of an unusable program gets Python, or it would start that same program as its worker.
    // One processor is enough for a session, and keeps the Go runtime small.
    startReceiver(config, sessionId, keyHash) {
      const session = [sessionId, String(process.ppid)]
      const options = extra => ({ cwd: config.directory, env: { ...receiverEnv(process.env, keyHash), ...extra } })
      const launch = (command, args, extra) => {
        const child = spawn(command, args, { ...options(extra), detached: true, stdio: "ignore" })
        child.on("error", () => {})
        child.unref()
        return child.pid !== undefined
      }
      const program = process.platform !== "linux" || process.env[NATIVE_RECEIVER_ENV] === "0" ? null : nativeWorker()
      if (program === null) return void launch(process.execPath, [RECEIVER, ...session])
      const single = { GOMAXPROCS: "1" }
      const probe = spawnSync(program, ["probe"], {
        ...options(single), stdio: ["ignore", "pipe", "ignore"], encoding: "utf8", timeout: PROBE_MS, killSignal: "SIGKILL",
      })
      if (probe.status === 0 && probe.stdout === "agent-chat-session\n") {
        try { if (launch(program, ["receiver", ...session], single)) return } catch { /* no process started */ }
      }
      launch(process.execPath, [RECEIVER, ...session], { [NATIVE_WORKER_ENV]: "0" })
    },
  }
}
