// The product's stdin/stdout lifecycle worker, shared by every package. This file is the source; each package ships a
// byte-identical copy as lib/worker-core.js, and its lib/worker.js fixes the harness name, and may narrow the
// operations, with workerFor (#250).
//
// This module owns process lifetime, one in-flight request and frame validation.
// It owns no chat policy: join, heartbeat, pending, claim and settle are requests
// of the worker, which is the native program `sessionyard-session worker`.
// Nothing starts on import.
import { createHash } from "node:crypto"
import { execFileSync, spawn } from "node:child_process"
import { accessSync, constants, lstatSync } from "node:fs"
import { machine, type } from "node:os"
import { isAbsolute } from "node:path"
import { fileURLToPath } from "node:url"
import { CONFIG_FILE } from "./config-core.js"

const MAX_FRAME = 128 * 1024
const FORGES = new Set(["forgejo", "github", "gitlab"])
const BUILTIN_FORGE_HOSTS = Object.freeze({ "github.com": "github", "gitlab.com": "gitlab" })
const REPOSITORY_PATTERN = /^[A-Za-z0-9_.-]{1,40}(?:\/[A-Za-z0-9_.-]{1,40}){0,3}\/[A-Za-z0-9_.-]{1,80}$/
const REPOSITORY_LOOKUP_MS = 500

// The workspace of a harness session maps its origin remote to a forge room map. Both helpers fail closed to an empty
// object on any error and never return or log the remote URL, so URL userinfo cannot leak.
export function repositoriesForRemote(remote, forgeHosts = {}) {
  if (typeof remote !== "string") return {}
  const text = remote.trim()
  if (!text || /[\x00-\x20\x7f]/.test(text)) return {}
  let host
  let path
  if (text.includes("://")) {
    let parsed
    try { parsed = new URL(text) } catch { return {} }
    if (!["https:", "http:", "ssh:"].includes(parsed.protocol)) return {}
    host = parsed.hostname.toLowerCase()
    path = parsed.pathname
  } else {
    const match = /^(?:[^/@:\s]+@)?([^/:\s]+):(.+)$/.exec(text)
    if (!match) return {}
    host = match[1].toLowerCase()
    path = match[2]
  }
  if (!host) return {}
  path = path.replace(/^\/+/, "").replace(/\/+$/, "")
  if (path.endsWith(".git")) path = path.slice(0, -4)
  path = path.replace(/\/+$/, "")
  if (!path || !REPOSITORY_PATTERN.test(path)) return {}
  const hosts = { ...BUILTIN_FORGE_HOSTS }
  if (forgeHosts && typeof forgeHosts === "object" && !Array.isArray(forgeHosts)) {
    for (const [name, forge] of Object.entries(forgeHosts)) {
      if (typeof name === "string" && typeof forge === "string" && FORGES.has(forge)) hosts[name.toLowerCase()] = forge
    }
  }
  const forge = Object.prototype.hasOwnProperty.call(hosts, host) ? hosts[host] : null
  return forge !== null && FORGES.has(forge) ? { [forge]: [path] } : {}
}

export function repositoriesForCwd(cwd, forgeHosts = {}) {
  if (typeof cwd !== "string" || !isAbsolute(cwd)) return {}
  let remote
  try {
    remote = execFileSync("git", ["-C", cwd, "config", "--get", "remote.origin.url"], {
      encoding: "utf8", timeout: REPOSITORY_LOOKUP_MS, stdio: ["ignore", "pipe", "ignore"],
    })
  } catch { return {} }
  return repositoriesForRemote(remote, forgeHosts)
}

export function workspaceIdentity(config, identity, cwd) {
  if (typeof cwd !== "string" || !isAbsolute(cwd)) return identity
  const repositories = repositoriesForCwd(cwd, config?.forgeHosts)
  return { ...identity, cwd, ...(Object.keys(repositories).length ? { repositories } : {}) }
}
const WORKER_MS = 20_000 // the worker's I/O deadline for one request
const REQUEST_MS = WORKER_MS + 2_000 // plus exit/IPC margin
const TERM_MS = 4000 // past the 3 s /v1/instance/end step, before SIGKILL at CLOSE_MS
export const CLOSE_MS = 5000
const OPERATIONS = new Set(["join", "heartbeat", "status", "end", "pending", "claim", "settle", "receipts", "receipts_delivered"])
// A receipts request is the only one a signal may end: the worker answers it `refused` and serves on. Only a worker whose
// join reply names the capability is signalled, because one without the handler would die of the signal, and only such a
// worker is asked for receipts at all (`cancelsReceipts`): a receipts request that cannot be ended would hold the worker's
// one request slot, and every hook, heartbeat and state report behind it.
const CANCELLABLE = new Set(["receipts", "receipts_delivered"])
// A signal names no request. The worker drops one that lands after it answered a receipts request and before it read the
// next, because that one may be late for the request it answered; so a cancel is sent again every CANCEL_REPEAT_MS until
// the answer is read, and the first signal the worker takes after it read the request ends it.
const CANCEL_REPEAT_MS = 5
const CANCEL_CAPABILITY = "receipts-cancel"
const names = (joined, capability) => Array.isArray(joined?.capabilities) && joined.capabilities.includes(capability)
export const cancelsReceipts = joined => names(joined, CANCEL_CAPABILITY)

// The claim field that says for how many milliseconds, from now, the package can still use an answer. The worker sends a
// claim that got no answer once more inside that time. Only a worker whose join reply names the capability is sent the
// field: an older one would refuse the frame and end. A package with no deadline of its own passes no `ms`: the worker's
// own deadline is then the bound. One that has a deadline and does not know it passes Infinity, and no field is sent.
const BUDGET_CAPABILITY = "claim-budget"
export const claimBudget = (joined, ms = WORKER_MS) =>
  names(joined, BUDGET_CAPABILITY) && Number.isFinite(ms) ? { budget_ms: Math.max(0, Math.floor(ms)) } : {}

// The connection key of this harness process, from its environment (integrations/README.md, "Connection key"). Only the
// digest leaves this function: the key goes into no frame, file, log line or other process. `notice` is what a package
// tells the user, once, about a value that is not a key, an unexpanded `${...}` included; the join then has no key.
// The format is `connection_key_digest` in agent_chat/protocol.py.
const CONNECTION_KEY_NOTICE = "SessionYard: AGENT_CHAT_CONNECTION_KEY is malformed, so this session joins without a connection key. A key is ack_ and 43 to 128 base64url characters."
export function connectionKey(env = process.env) {
  const key = env.AGENT_CHAT_CONNECTION_KEY
  if (key === undefined) return { hash: null, notice: null }
  if (!/^ack_[A-Za-z0-9_-]{43,128}$/.test(key)) return { hash: null, notice: CONNECTION_KEY_NOTICE }
  return { hash: createHash("sha256").update(key).digest("hex"), notice: null }
}

const failure = (code, operation) => Object.assign(new Error(code), operation === undefined ? { code } : { code, operation })

// Local and remote codes that may reach a notice. Only fixed values, never raw
// output or a remote label. A code outside this set becomes CHAT_WORKER_REFUSED.
const SAFE_CODES = new Set([
  "UNAUTHENTICATED", "SESSION_FORBIDDEN", "CSRF_FORBIDDEN", "ROOM_FORBIDDEN", "STATE_KEY_FORBIDDEN",
  "BINDING_CONFLICT", "ROOM_CONFLICT", "ROLE_CONFLICT", "STALE_INSTANCE", "IDEMPOTENCY_CONFLICT",
  "NOT_FOUND", "MESSAGE_EXPIRED", "CURSOR_EXPIRED", "INVALID_REQUEST", "INVALID_RESPONSE",
  "INVALID_RECIPIENT", "INVALID_CURSOR", "INVALID_ORIGIN", "DELIVERY_DISABLED", "DELIVERY_BLOCKED",
  "DELIVERY_INELIGIBLE", "DELIVERY_IN_FLIGHT", "DELIVERY_BATCH_CONFLICT", "DELIVERY_CLOSED",
  "DELIVERY_EXHAUSTED", "DELIVERY_BACKOFF", "CONSULTATION_LIMIT", "WAKE_LIMIT", "INSTANCE_LIMIT",
  "REGISTRATION_LIMIT", "PUBLICATION_LIMIT", "BINDING_FILE_UNSAFE", "BINDING_FILE_INVALID",
  "BINDING_FILE_CONFLICT", "REQUEST_UNCERTAIN", "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE",
  "REDIRECT_REFUSED", "HTTP_REFUSED", "CONFIG_FILE_UNSAFE",
])

// What the notice adds to the code when nothing was started because the package has no program to start.
const NO_PROGRAM = "lib/native has no usable sessionyard-session program for this system"

export function describeFailure(error) {
  const code = typeof error?.code === "string" ? error.code : "CHAT_LIFECYCLE_FAILED"
  const workerCode = typeof error?.workerCode === "string" && SAFE_CODES.has(error.workerCode) ? error.workerCode : null
  const codes = [OPERATIONS.has(error?.operation) ? error.operation : null, code, workerCode].filter(Boolean).join(":")
  return error?.noProgram === true ? `${codes}, ${NO_PROGRAM}` : codes
}

// The start function of one package's worker. The package's lib/worker.js calls this once with its own harness name:
// the worker joins as that name and refuses any other, so a caller can choose no other harness. `operations` narrows
// the requests the worker takes to some of OPERATIONS: a package may drop an operation and add none, and a name
// outside OPERATIONS throws here, when the package loads. The list is copied: a later change to the caller's array
// changes nothing.
export function workerFor(expected, operations = OPERATIONS) {
  const allowed = new Set(operations)
  for (const op of allowed) {
    if (!OPERATIONS.has(op)) throw new TypeError("workerFor may narrow the worker's operations, never add one")
  }
  return (config, identity, impls) => start(expected, allowed, config, identity, impls)
}

// The program of this package for this system and machine, or null when there is no usable one (#350). The pack step gives
// the file the names of `uname -s` and `uname -m`, which are type() and machine(). Nothing is started to test it: three
// packages run this code inside the harness process, and a probe would block it. The program is also the native receiver of
// claude-code and antigravity: launchReceiver in process.js selects that one here too, and then probes it.
export function nativeWorker() {
  try {
    const program = fileURLToPath(new URL(`native/sessionyard-session-${type()}-${machine()}`, import.meta.url))
    if (!lstatSync(program).isFile()) return null
    accessSync(program, constants.X_OK)
    return program
  } catch { return null }
}

// The worker environment is deliberately empty: the harness process carries provider and
// tool credentials that do not belong in it. The host token travels on stdin. Without a
// program that starts there is no worker: the package then turns chat off with this code.
function start(expected, allowed, config, { nativeSessionId, bootId, connectionKeyHash = null, harness = expected, cwd = null, repositories = null }, {
  spawnImpl = spawn, setIntervalImpl = setInterval, clearIntervalImpl = clearInterval, program = nativeWorker(),
  platform = process.platform,
} = {}) {
  if (![config.python, config.directory].every(value => typeof value === "string" && isAbsolute(value)) ||
      typeof nativeSessionId !== "string" || !nativeSessionId ||
      typeof bootId !== "string" || !bootId ||
      harness !== expected) {
    throw failure("CHAT_CONFIGURATION_INVALID")
  }
  if (program === null) throw Object.assign(failure("CHAT_WORKER_UNAVAILABLE", "join"), { noProgram: true })
  let child
  try { child = spawnImpl(program, ["worker"], { cwd: config.directory, env: {}, stdio: ["pipe", "pipe", "ignore"] }) }
  catch { throw failure("CHAT_WORKER_UNAVAILABLE", "join") }
  let pending = null
  let buffer = Buffer.alloc(0)
  let sequence = 0
  let stopping = false
  let exited = false
  let termTimer = null
  let killTimer = null
  let cancels = false // the join reply said that this worker ends a receipts request on SIGUSR1
  let resolveClosed
  const closed = new Promise(resolve => { resolveClosed = resolve })

  // The request has its answer or has failed: its deadline and the repeat of its cancel end with it.
  function settle(request) {
    pending = null
    clearTimeout(request.timer)
    clearIntervalImpl(request.repeat)
  }

  function rejectPending(code, workerCode) {
    if (!pending) return
    const request = pending
    settle(request)
    request.reject(Object.assign(failure(code, request.op), workerCode === undefined ? {} : { workerCode }))
  }

  function stop() {
    if (stopping || exited) return closed
    stopping = true
    rejectPending("CHAT_REQUEST_UNCERTAIN")
    try { child.stdin.end() } catch { /* already closed */ }
    termTimer = setTimeout(() => { try { child.kill("SIGTERM") } catch { /* gone */ } }, TERM_MS)
    killTimer = setTimeout(() => { try { child.kill("SIGKILL") } catch { /* gone */ } }, CLOSE_MS)
    return closed
  }

  // Ends the receipts request in flight, if there is one: the worker answers it `refused` within milliseconds, and the request
  // that waited behind it goes next. The signal goes at once and is repeated until the answer is read (CANCEL_REPEAT_MS); a
  // second call adds nothing. A repeat that crosses the answer lands before the next request is read, and the worker drops
  // it. A worker that is stopping or has exited has no request in flight: stop() and the close handler settle it first.
  function cancel() {
    if (!cancels || !pending || !CANCELLABLE.has(pending.op) || pending.repeat !== undefined) return
    const request = pending
    const signal = () => {
      if (pending !== request) return
      try { child.kill("SIGUSR1") } catch { /* gone */ }
    }
    request.repeat = setIntervalImpl(signal, CANCEL_REPEAT_MS)
    signal()
  }

  // Installed before anything touches the pipes: a spawn that fails after it
  // returned (EMFILE, ENFILE) emits `error` on the next tick, and an `error` with
  // no listener would end the harness process.
  child.on("error", () => { rejectPending("CHAT_WORKER_UNAVAILABLE"); void stop() })
  if (!child.stdin || !child.stdout) {
    // No pipes were made, so nothing can be asked and no `close` will come: the
    // start failed, and nothing is left to end.
    exited = true
    resolveClosed({ code: null, signal: null, started: false })
    return { ready: Promise.reject(failure("CHAT_WORKER_UNAVAILABLE", "join")), request, cancel, stop, closed }
  }
  child.stdin.on("error", () => { rejectPending("CHAT_REQUEST_UNCERTAIN"); void stop() })
  child.on("close", (code, signal) => {
    exited = true
    clearTimeout(termTimer)
    clearTimeout(killTimer)
    rejectPending("CHAT_REQUEST_UNCERTAIN")
    buffer = Buffer.alloc(0)
    resolveClosed({ code, signal })
  })
  child.stdout.on("data", chunk => {
    if (stopping) return
    buffer = Buffer.concat([buffer, chunk])
    if (buffer.length > MAX_FRAME) { rejectPending("CHAT_PROTOCOL_INVALID"); void stop(); return }
    const newline = buffer.indexOf(10)
    if (newline < 0) return
    // One request in flight. A trailing or unsolicited frame is not a receipt.
    let workerCode
    try {
      if (!pending || newline !== buffer.length - 1) throw failure("CHAT_PROTOCOL_INVALID")
      const frame = JSON.parse(buffer.subarray(0, newline).toString("utf8"))
      buffer = Buffer.alloc(0)
      if (!frame || frame.id !== pending.id) throw failure("CHAT_PROTOCOL_INVALID")
      if (frame.error) {
        if (!frame.result && SAFE_CODES.has(frame.error.code)) workerCode = frame.error.code
        throw failure("CHAT_WORKER_REFUSED")
      }
      if (!frame.result || typeof frame.result !== "object" || Array.isArray(frame.result)) {
        throw failure("CHAT_PROTOCOL_INVALID")
      }
      const request = pending
      settle(request)
      request.resolve(frame.result)
    } catch (error) {
      const code = error?.code === "CHAT_PROTOCOL_INVALID" || error?.code === "CHAT_WORKER_REFUSED"
        ? error.code : "CHAT_PROTOCOL_INVALID"
      rejectPending(code, code === "CHAT_WORKER_REFUSED" ? workerCode : undefined)
      void stop()
    }
  })

  function request(op, fields = {}) {
    if (stopping || exited) return Promise.reject(failure("CHAT_WORKER_CLOSED", op))
    if (pending) return Promise.reject(failure("CHAT_WORKER_BUSY", op))
    if (!allowed.has(op)) return Promise.reject(failure("CHAT_REQUEST_INVALID", op))
    let frame
    try { frame = JSON.stringify({ ...fields, op, id: sequence++ }) + "\n" }
    catch { return Promise.reject(failure("CHAT_REQUEST_INVALID", op)) }
    if (Buffer.byteLength(frame) > MAX_FRAME) return Promise.reject(failure("CHAT_REQUEST_INVALID", op))
    return new Promise((resolve, reject) => {
      const id = sequence - 1
      // A request whose outcome is unknown is the core's REQUEST_UNCERTAIN, which the
      // receiver or lifecycle rejoins. The CHAT_ code stays for a worker that stopped or died.
      pending = { id, op, resolve, reject, timer: setTimeout(() => {
        rejectPending("REQUEST_UNCERTAIN")
        void stop()
      }, REQUEST_MS) }
      child.stdin.write(frame)
    })
  }

  const detected = repositories === null || repositories === undefined
    ? (typeof cwd === "string" && isAbsolute(cwd) ? repositoriesForCwd(cwd, config.forgeHosts) : {})
    : repositories
  const repositoryField = detected && typeof detected === "object" && !Array.isArray(detected) && Object.keys(detected).length
    ? { repositories: detected } : {}
  const ready = request("join", {
    enabled: config.enabled !== false,
    directory: config.directory,
    server_origin: config.serverOrigin,
    host_token: config.hostToken,
    native_session_id: nativeSessionId,
    boot_id: bootId,
    harness,
    // Only when there is a key: a core up to 0.11.0 refuses the field.
    ...(connectionKeyHash === null ? {} : { connection_key_hash: connectionKeyHash }),
    ...repositoryField,
    // Only on macOS, where the worker checks the access list of the file, which Node cannot read. It refuses a join there
    // that names no file, and elsewhere it refuses the field.
    ...(platform === "darwin" ? { config_file: config[CONFIG_FILE] } : {}),
  }).then(joined => {
    cancels = cancelsReceipts(joined)
    return joined
  })
  return { ready, request, cancel, stop, closed }
}
