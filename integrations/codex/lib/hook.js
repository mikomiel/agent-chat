// Hook commands. Codex runs one short-lived process per hook event. Each asks the
// session's receiver (lib/receiver.js) over its private socket and prints at most
// one documented output.
//
// Every refusal exits 0, and is silent except for a session start with a
// hard-linked config file: a hook must never block a prompt, a tool
// result or a stop. Stop and Interrupt print nothing at all: Stop expects JSON
// on exit 0 and a decision there would continue the turn. A delegated agent never
// joins and never receives a delivery: a payload that carries `agent_id` is
// ignored, and so is a process that inherited AGENT_CHAT_DELEGATED_CHILD=1 (the
// config loader refuses it).
import { spawn } from "node:child_process"
import { readFileSync } from "node:fs"
import { performance } from "node:perf_hooks"
import { fileURLToPath } from "node:url"
import { MAX_OUTPUT_BYTES, OLD_QUEUE_WAKE_TEXT, QUEUE_WAKE_TEXT } from "./channel.js"
import { linkRefusal } from "./config-core.js"
import { CODEX_CHAT_CONFIG_ENV, CONNECTION_KEY_DIGEST_ENV, loadConfig } from "./config.js"
import { assertPrivateDirectory, connect, connectOrStart, paths, setupHash } from "./ipc.js"
import { connectionKey } from "./worker.js"
import { codexEnv } from "./queue-wake.js"

// hooks/hooks.json sets the matching `timeout` values in seconds (SessionEnd and
// Interrupt are limited to 3); test/plugin.test.js pins every relation.
export const LIMITS_MS = {
  "session-start": 13_000, prompt: 9_000, tool: 9_000, stop: 4_000, interrupt: 2_000, "session-end": 2_000,
}
const PATIENCE_MS = 6_000
const REPLY_MS = 7_500 // the longest a turn hook waits for the receiver's reply
// A turn hook's reply comes within its own limit. What the connect (and a receiver start) took comes off the wait for the
// reply, and the receiver's patience is that wait less REPLY_MARGIN_MS, so its reply reaches the hook in time. EXIT_MS is
// left at the end for the write, the receipt and the exit.
const REPLY_MARGIN_MS = 1_500
const EXIT_MS = 500
const MAX_STDIN = 32 * 1024 * 1024
const RECEIVER = fileURLToPath(new URL("../scripts/receiver.js", import.meta.url))
const SHELLS = new Set(["sh", "bash", "dash", "zsh", "ash"])

// The output cap is on UTF-8 bytes, which is never below the token count Codex limits.
const fits = text => Buffer.byteLength(text, "utf8") <= MAX_OUTPUT_BYTES

function workspaceCwd(payload) {
  for (const value of [payload?.cwd, payload?.workspace_cwd, payload?.workspaceCwd, payload?.workspacePath, payload?.workspaceRoot, payload?.projectPath]) {
    if (typeof value === "string" && value.startsWith("/")) return value
  }
  return null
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
      if (fits(reply.context)) output.hookSpecificOutput = { hookEventName: event, additionalContext: reply.context }
      else outcome = "refused"
    }
    if (Object.keys(output).length && !(await io.write(`${JSON.stringify(output)}\n`))) outcome = "failed"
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

async function dispatch(name, { payload, config, where, io, deadline, now }) {
  const mode = typeof payload.permission_mode === "string" ? payload.permission_mode : undefined
  // Only a session start, a prompt and a repeated request (`again`) start a missing receiver; tool, stop,
  // interrupt and end events just connect, so a receiver that cannot start costs
  // one refused connect per tool call and nothing more.
  let startedReceiver = false
  const key = connectionKey(io.env)
  const setup = { setup_hash: setupHash(config, key.hash) }
  const cwd = workspaceCwd(payload)
  const located = cwd === null ? {} : { cwd }
  const open = startMs => (startMs
    ? connectOrStart(where, {
      start: () => { startedReceiver = true; io.startReceiver(config, payload.session_id, key.hash, cwd) }, connectImpl: io.connect, startMs,
    })
    : io.connect(where.socket))
  // A start and a turn name the process that runs this hook's command, Codex. A
  // session resumed in a new process reattaches to the old receiver, which must
  // then watch the new one (`movesWatch` in lib/receiver.js). An end, an interrupt
  // and a stop name it only when /proc proved it, so a late one from the old process
  // changes nothing for the new one, and one whose owner is a guess falls under the
  // receiver's rule for a request with no owner.
  const owner = io.owner()
  const report = async (op, waitMs, extra = {}) => {
    const proven = io.provenOwner?.() ?? null // read before the connect: Codex can exit meanwhile
    return quiet(await open(0), { op, ...(Number.isInteger(proven) ? { owner_pid: proven } : {}), ...located, ...extra }, waitMs)
  }
  // The hook's one deadline for a turn: the time to wait for the reply is what is left of it, and the receiver is given that
  // less the margin, so a reply that it sends in its time is one this hook is still there to write. Only the prompt that started
  // the receiver waits for its join (`wait_ms`), so that this turn already has the new binding.
  const turn = async (event, hookEventName, startMs) => {
    const link = await open(startMs)
    const waitMs = Math.max(0, Math.min(REPLY_MS, deadline - now() - EXIT_MS))
    const patience = Math.max(0, Math.min(PATIENCE_MS, waitMs - REPLY_MARGIN_MS))
    // The prompt of a queued wake is the proof that it ran, so the receiver may store the next one.
    const queued = event === "prompt" && typeof payload.prompt === "string"
      && [QUEUE_WAKE_TEXT, OLD_QUEUE_WAKE_TEXT].includes(payload.prompt.trim())
    const request = {
      op: "turn", event, permission_mode: mode, patience_ms: patience, owner_pid: owner, ...setup, ...located,
      ...(startedReceiver ? { wait_ms: patience } : {}), ...(queued ? { queued_wake: true } : {}),
    }
    return converse(link, hookEventName, request, waitMs, io)
  }
  switch (name) {
    case "session-start":
      return again(async () => converse(await open(4_000), "SessionStart", { op: "start", wait_ms: 5_000, owner_pid: owner, permission_mode: mode, ...setup, ...located }, 8_000, io, key.notice))
    case "prompt": return again(() => turn("prompt", "UserPromptSubmit", 2_500))
    case "tool": return again(repeat => turn("tool", "PostToolUse", repeat ? 2_500 : 0))
    case "stop": return report("stop", 3_500, {
      permission_mode: mode, ...setup, ...(config.codexProgram ? { transcript_path: payload.transcript_path } : {}),
    })
    case "interrupt": return report("interrupt", 1_500)
    default: return report("end", 800)
  }
}

export async function runHook(name, io) {
  const limit = LIMITS_MS[name]
  if (limit === undefined) return 0
  const payload = await readPayload(io.stdin)
  if (!payload || "agent_id" in payload) return 0
  const sessionId = payload.session_id
  if (typeof sessionId !== "string" || !sessionId) return 0
  const loaded = loadConfig(io.env)
  if (!loaded) {
    const refusal = name === "session-start" ? linkRefusal(io.env, CODEX_CHAT_CONFIG_ENV) : null
    if (refusal) await io.write(`${JSON.stringify({ systemMessage: refusal })}\n`)
    return 0
  }
  try {
    // The state directory is resolved and checked once. Its canonical path then stands for it everywhere in this hook: the
    // start lock, the socket, and the working directory of a receiver that the hook starts (`config.directory`).
    const config = { ...loaded, directory: assertPrivateDirectory(loaded.directory) }
    const where = paths(config.directory, sessionId)
    const now = io.now ?? (() => performance.now())
    const deadline = now() + limit
    return await Promise.race([dispatch(name, { payload, config, where, io, deadline, now }), io.sleep(limit).then(() => 0)])
  } catch { return 0 }
}

// The process that runs Codex. A hook command is a string, so Codex may run it through
// a shell, and then this process's parent is that shell, which exits with the hook.
// Skip up to two shells by reading /proc; where /proc is absent the parent is the answer.
// With `proven`, only a process that /proc shows is not a shell is the answer, and every
// fallback (no /proc, a shell with no parent, a third shell) is null. The process reached
// after the second shell is read too, so Codex under two shells is proven.
export function ownerOf(pid, read = path => readFileSync(path, "utf8"), { proven = false } = {}) {
  const fallback = value => (proven ? null : value)
  let current = pid
  for (let hop = 0; hop <= 2; hop += 1) {
    try {
      const stat = read(`/proc/${current}/stat`)
      const name = stat.slice(stat.indexOf("(") + 1, stat.lastIndexOf(")"))
      if (!SHELLS.has(name)) return current
      if (hop === 2) return fallback(current) // a third shell: two is the most it skips
      const parent = Number(stat.slice(stat.lastIndexOf(")") + 2).split(" ")[1]) // field 4: index 0 is field 3
      if (!Number.isInteger(parent) || parent <= 1) return fallback(current)
      current = parent
    } catch { return fallback(current) }
  }
  return fallback(current)
}

// The whole environment of a receiver: the config path, the digest of the connection key, when there is one, and with the
// queue wake what codex needs.
export function receiverEnv(env, keyHash, config = {}) {
  const out = { [CODEX_CHAT_CONFIG_ENV]: env[CODEX_CHAT_CONFIG_ENV] }
  if (keyHash !== null) out[CONNECTION_KEY_DIGEST_ENV] = keyHash
  if (config.codexProgram && !config.appServer) Object.assign(out, codexEnv(env))
  return out
}

export function nodeIo() {
  // A reader that closed the pipe gets EPIPE twice: through the write callback, which
  // reports the write as failed, and then as an 'error' event. Left unhandled, that
  // event ends the hook with a trace before it can send its receipt.
  process.stdout.on("error", () => {})
  return {
    stdin: process.stdin,
    env: process.env,
    connect,
    owner: () => ownerOf(process.ppid),
    provenOwner: () => ownerOf(process.ppid, undefined, { proven: true }),
    sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
    now: () => performance.now(),
    write: text => new Promise(resolve => {
      try { process.stdout.write(text, error => resolve(!error)) } catch { resolve(false) }
    }),
    // The receiver must outlive this hook and carry no session credential: it is
    // detached, its stdio is ignored and receiverEnv is its whole environment.
    // The directory this hook resolved goes in its arguments (a path is not a credential):
    // the receiver resolves the config path itself and refuses to run unless it finds this one.
    startReceiver(config, sessionId, keyHash, cwd) {
      const args = [RECEIVER, sessionId, String(ownerOf(process.ppid)), config.directory]
      if (typeof cwd === "string" && cwd.startsWith("/")) args.push(cwd)
      const child = spawn(process.execPath, args, {
        detached: true, stdio: "ignore", cwd: config.directory, env: receiverEnv(process.env, keyHash, config),
      })
      child.on("error", () => {})
      child.unref()
    },
  }
}
