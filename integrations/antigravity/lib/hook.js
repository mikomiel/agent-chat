// Hook commands. Antigravity runs one short-lived process for each hook event. Each asks the conversation's receiver
// (lib/receiver.js, or the native one) over its private socket and prints exactly one JSON object.
//
// A hook never fails the harness: every refusal and error prints `{}` and exits 0. Antigravity has no channel that only the
// user sees, so no notice for the user is printed. A subagent never joins and never receives a delivery: its payload names
// a root conversation other than its own, and the config loader refuses a process with AGENT_CHAT_DELEGATED_CHILD=1.
import { isAbsolute } from "node:path"
import { fileURLToPath } from "node:url"
import { MAX_OUTPUT_BYTES } from "./channel.js"
import { ANTIGRAVITY_CHAT_CONFIG_ENV, CONNECTION_KEY_DIGEST_ENV, loadConfig } from "./config.js"
import { assertPrivateDirectory, connect, connectOrStart, paths, setupHash, sinceReader } from "./ipc.js"
import { refusal } from "./ipc-core.js"
import { configIdentity, isLatched } from "./latch.js"
import { launchReceiver } from "./process.js"
import { connectionKey } from "./worker.js"

// hooks.json sets the matching `timeout` values in seconds; test/plugin.test.js pins the relation.
export const LIMITS_MS = { turn: 9_000, stop: 4_000 }
const START_MS = 2_500
const STOP_REPLY_MS = 3_500
const PATIENCE_MS = 6_000
// A turn hook's reply comes within its own limit: what the connect (and a receiver start) took comes off the REPLY_MS it waits,
// EXIT_MS stays for the write, the receipt and the exit, and the receiver's patience ends REPLY_MARGIN_MS before that wait.
const REPLY_MS = 7_500
const REPLY_MARGIN_MS = 1_500
const EXIT_MS = 500
const MAX_STDIN = 32 * 1024 * 1024
const PLAN = /^\/plan(\s|$)/

function workspaceCwd(payload) {
  const candidates = [
    payload?.cwd, payload?.workspace_cwd, payload?.workspaceCwd, payload?.workspacePath, payload?.workspaceRoot,
    payload?.workingDirectory, payload?.projectPath, payload?.directory, payload?.workspace,
    ...(Array.isArray(payload?.workspacePaths) ? payload.workspacePaths : []),
  ]
  for (const value of candidates) {
    if (typeof value === "string" && value.startsWith("/")) return value
    if (value !== null && typeof value === "object" && !Array.isArray(value)) {
      for (const nested of [value.cwd, value.path, value.root, value.directory]) {
        if (typeof nested === "string" && nested.startsWith("/")) return nested
      }
    }
  }
  return null
}
const RECEIVER = fileURLToPath(new URL("../scripts/receiver.js", import.meta.url))

async function readPayload(stream) {
  const chunks = []
  let size = 0
  for await (const chunk of stream) {
    size += chunk.length
    if (size > MAX_STDIN) return null
    chunks.push(chunk)
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"))
}

// One request, one reply, and a write receipt when the reply carries context. A delivery names the last moment for its write
// (`write_by`): after it the receiver has settled the attempt `uncertain`, so nothing is written. True when the receiver
// retired.
async function converse(link, request, waitMs, io, print) {
  try {
    const reply = await link.call(request, waitMs)
    if (reply.retired === true) return true
    const { context } = reply
    let outcome = "written"
    if (typeof context === "string" && context) {
      const since = io.since ?? sinceReader(process.platform)
      const badWriteBy = "write_by" in reply && reply.write_by !== undefined
        && (typeof reply.write_by !== "number" || !Number.isFinite(reply.write_by) || since() >= reply.write_by)
      if (Buffer.byteLength(context, "utf8") > MAX_OUTPUT_BYTES || badWriteBy) {
        outcome = "refused"
      } else if (!(await print({ injectSteps: [{ systemMessage: { systemMessage: context } }] }))) outcome = "failed"
    }
    if (reply.ack === true) await link.send({ op: "done", outcome })
    return false
  } finally { link.close() }
}

async function dispatch(name, { payload, config, where, io, print, mono, began }) {
  const key = connectionKey(io.env)
  const cwd = workspaceCwd(payload)
  const hook = { owner_pid: io.ppid(), setup_hash: setupHash(config, key.hash), ...(cwd === null ? {} : { cwd }) }
  if (name === "stop") {
    const link = await io.connect(where.socket)
    try {
      const { arm } = await link.call({ op: "stop", stopped: payload.terminationReason === "USER_CANCELED", ...hook }, STOP_REPLY_MS)
      // The request for an idle waiter: the turn goes on with one more model call. A turn that ended otherwise gets none.
      if (typeof arm === "string") {
        const written = payload.terminationReason === "NO_TOOL_CALL" && await print({ decision: "continue", reason: arm })
        if (!written) await link.send({ op: "done", outcome: "refused" })
      }
    } finally { link.close() }
    return
  }
  const plan = typeof payload.lastUserInput === "string" && PLAN.test(payload.lastUserInput)
  // No event starts a session, so any turn hook starts a missing receiver, in the middle of a turn too. Only the hook that
  // started it waits for its join (`wait_ms`), so that this model call already has the binding.
  const turn = async () => {
    let started = false
    // `connectOrStart` calls this under the start lock, after no receiver answered.
    const start = () => {
      if (isLatched(where.socket, hook.owner_pid, configIdentity(io.env[ANTIGRAVITY_CHAT_CONFIG_ENV]))) throw refusal("CHAT_LATCHED")
      started = true
      io.startReceiver(config, payload.conversationId, key.hash, cwd)
    }
    const link = await connectOrStart(where, { start, connectImpl: io.connect, startMs: START_MS })
    const waitMs = Math.min(REPLY_MS, LIMITS_MS.turn - EXIT_MS - Math.ceil(mono() - began))
    const patience = Math.min(PATIENCE_MS, waitMs - REPLY_MARGIN_MS)
    const request = { op: "turn", plan, patience_ms: patience, ...hook, ...(started ? { wait_ms: patience } : {}) }
    return converse(link, request, waitMs, io, print)
  }
  // A receiver that runs with another config or connection key ends its instance and answers `retired` (`handle` in
  // lib/receiver.js). The request then goes once more, and starts the next receiver.
  if (await turn()) await turn()
}

export async function runHook(name, io) {
  let printed = null
  // One JSON object for each run: the first print wins, and a later one only waits for it.
  const print = output => {
    if (printed) return printed.then(() => false)
    printed = io.write(`${JSON.stringify(output)}\n`)
    return printed
  }
  const mono = io.mono ?? (() => performance.now())
  const began = mono()
  const run = async () => {
    const payload = await readPayload(io.stdin)
    const id = payload?.conversationId
    const loaded = typeof id === "string" && id && id === payload.rootConversationId ? loadConfig(io.env) : null
    if (!loaded) return
    const config = { ...loaded, directory: assertPrivateDirectory(loaded.directory) }
    const where = paths(config.directory, id)
    await dispatch(name, { payload, config, where, io, print, mono, began })
  }
  try {
    // The limit covers the read of stdin too.
    if (Object.hasOwn(LIMITS_MS, name)) await Promise.race([run(), io.sleep(LIMITS_MS[name])])
  } catch { /* a hook never fails the harness */ }
  await print({})
  return 0
}

// The whole environment of a receiver: the config path, the digest of the connection key when there is one, and an absolute TMPDIR
// when it is set. The native receiver gets GOMAXPROCS=1 too (`launchReceiver`).
export function receiverEnv(env, keyHash) {
  const out = { [ANTIGRAVITY_CHAT_CONFIG_ENV]: env[ANTIGRAVITY_CHAT_CONFIG_ENV] }
  if (keyHash !== null) out[CONNECTION_KEY_DIGEST_ENV] = keyHash
  if (typeof env.TMPDIR === "string" && isAbsolute(env.TMPDIR)) out.TMPDIR = env.TMPDIR
  return out
}

export function nodeIo() {
  // A reader that closed the pipe gets EPIPE twice: through the write callback, which reports the write as failed, and then
  // as an 'error' event. Left unhandled, that event ends the hook with a trace before it can send its receipt.
  process.stdout.on("error", () => {})
  return {
    stdin: process.stdin,
    env: process.env,
    connect,
    ppid: () => process.ppid,
    sleep: ms => new Promise(resolve => setTimeout(resolve, ms)),
    write: text => new Promise(resolve => {
      try { process.stdout.write(text, error => resolve(!error)) } catch { resolve(false) }
    }),
    // Antigravity kills the process group of this hook at the timeout, and a receiver is not in it. The parent of this hook is
    // the harness process: hooks.json starts it with `exec`.
    startReceiver(config, conversationId, keyHash, cwd) {
      const args = [conversationId, String(process.ppid)]
      if (typeof cwd === "string" && cwd.startsWith("/")) args.push(cwd)
      launchReceiver("antigravity-receiver", RECEIVER, args, { cwd: config.directory, env: receiverEnv(process.env, keyHash) })
    },
  }
}
