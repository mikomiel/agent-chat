// The local transport between a hook command and its session's receiver: newline-delimited JSON over a Unix socket inside
// the private state directory. It owns framing, the client connection, the ownership of the socket path and the
// connect-or-start handshake. It owns no chat policy. Each package that runs a receiver ships a byte-identical copy as
// lib/ipc-core.js; its lib/ipc.js names the paths, checks the directory and passes `ipcFor` its own limit and trust rule.
import { createHash, randomBytes, randomUUID } from "node:crypto"
import { chmodSync, closeSync, constants, fstatSync, linkSync, lstatSync, openSync, readSync, unlinkSync, writeFileSync } from "node:fs"
import net from "node:net"
import { dirname, join } from "node:path"
import { ownerAlive, processStartTime } from "./process.js"

export const MAX_LINE = 64 * 1024
const MAX_LOCK_BYTES = 512
const LOCK_STALE_MS = 30_000
const ABSENT = new Set(["ENOENT", "ECONNREFUSED"])

export const refusal = code => Object.assign(new Error(code), { code })

// The digest of what a receiver runs with: the effective config and the digest of the connection key it joins with. A hook
// sends its own (`setup_hash`) with each start and turn, and the receiver compares it with the one of the config that it
// loaded itself. It covers the host token: it travels over the private socket only, and goes into no file, log or message.
export const setupHash = (config, connectionKeyHash) => (
  createHash("sha256").update(JSON.stringify([Object.entries(config).sort(), connectionKeyHash])).digest("hex")
)

// One socket as an ordered stream of JSON objects. `next` resolves null on close
// or timeout; a malformed or oversized line destroys the socket.
function channel(socket) {
  const queue = []
  const listeners = []
  let waiting = null
  let closed = false
  let buffer = ""
  const give = value => { const resolve = waiting; waiting = null; resolve?.(value) }
  socket.setEncoding("utf8")
  socket.on("data", chunk => {
    buffer += chunk
    for (let newline = buffer.indexOf("\n"); newline >= 0; newline = buffer.indexOf("\n")) {
      const line = buffer.slice(0, newline)
      buffer = buffer.slice(newline + 1)
      if (line.length > MAX_LINE) {
        socket.destroy()
        return
      }
      let value
      try { value = JSON.parse(line) } catch { socket.destroy(); return }
      if (value === null || typeof value !== "object" || Array.isArray(value)) {
        socket.destroy()
        return
      }
      queue.push(value)
      if (waiting) give(queue.shift())
    }
    if (buffer.length > MAX_LINE) socket.destroy()
  })
  socket.on("error", () => socket.destroy())
  socket.on("close", () => {
    closed = true
    give(null)
    for (const listener of listeners) listener()
  })
  return {
    get closed() { return closed },
    onClose(listener) { listeners.push(listener) },
    send(value) {
      return new Promise(resolve => {
        if (closed) return resolve(false)
        try { socket.write(`${JSON.stringify(value)}\n`, error => resolve(!error)) } catch { resolve(false) }
      })
    },
    next(ms) {
      return new Promise(resolve => {
        if (queue.length) return resolve(queue.shift())
        if (closed) return resolve(null)
        const on = value => { clearTimeout(timer); resolve(value) }
        const timer = setTimeout(() => { if (waiting === on) waiting = null; resolve(null) }, ms)
        waiting = on
      })
    },
    close() { try { socket.end() } catch { /* already closed */ } },
  }
}

function readLockFile(path) {
  let fd
  try { fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK) }
  catch (error) { return error.code === "ENOENT" ? { missing: true } : null }
  try {
    const info = fstatSync(fd, { bigint: true })
    if (!info.isFile() || info.size > BigInt(MAX_LOCK_BYTES)) return null
    const buffer = Buffer.alloc(MAX_LOCK_BYTES + 1)
    let total = 0
    while (total < buffer.length) {
      const read = readSync(fd, buffer, total, buffer.length - total, null)
      if (read === 0) break
      total += read
    }
    if (total > MAX_LOCK_BYTES) return null
    return { info, seen: buffer.subarray(0, total).toString("utf8") }
  } catch (error) {
    return error.code === "ENOENT" ? { missing: true } : null
  } finally {
    try { closeSync(fd) } catch { /* already closed */ }
  }
}

// A lock names its holder, `<pid> <start time, or "-"> <token>`, and is created whole: written to a private
// temporary file and linked into place, so no reader sees a half-written one. It is taken over only when that exact
// process is gone (the receiver's owner check: the pid is not running, or the pid now has another start time). A lock
// whose holder line cannot be read counts as held.
const holderLine = () => `${process.pid} ${processStartTime(process.pid) ?? "-"} ${randomUUID()}`

function holderGone(line, { alive, startTime }) {
  const [pid, start, token, ...rest] = line.split(" ")
  const id = Number(pid)
  if (!Number.isInteger(id) || id <= 1 || !start || !token || rest.length) return false
  if (!alive(id)) return true
  const current = start === "-" ? null : startTime(id)
  return current !== null && current !== start
}

// Remove the lock that was just read, if its holder is gone. True when the caller should try to take the lock again.
// The removal cannot hit a successor's lock: the lock is first given a second name that only the first contender to
// retire this holder line can create, and the lock itself is unlinked only if what that name holds is the line that
// was read. A contender with an old reading that finds a successor's lock under the lock name only adds and drops
// its own extra name; the successor's lock never moves.
function retire(path, deps, preRead = null) {
  const current = preRead ?? readLockFile(path)
  if (!current) return false
  if (current.missing) return true
  const seen = current.seen
  if (!holderGone(seen, deps)) return false
  const retired = `${path}.retired-${createHash("sha256").update(seen).digest("hex").slice(0, 16)}`
  try { linkSync(path, retired) } catch (error) { return error.code === "ENOENT" } // taken by another contender: stand back
  try {
    const check = readLockFile(retired)
    if (check && !check.missing && check.seen === seen) unlinkSync(path)
  } catch { /* the lock went with its holder */ } finally {
    try { unlinkSync(retired) } catch { /* already gone */ }
  }
  return true
}

function retireEmptyLock(path, info) {
  const retired = `${path}.retired-empty-${info.dev}-${info.ino}`
  try { linkSync(path, retired) } catch (error) { return error.code === "ENOENT" }
  try {
    const check = lstatSync(retired, { bigint: true })
    if (
      check.isFile()
      && check.dev === info.dev
      && check.ino === info.ino
      && check.size === 0n
      && check.mtimeNs === info.mtimeNs
    ) {
      unlinkSync(path)
    }
  } catch { /* lock already gone */ } finally {
    try { unlinkSync(retired) } catch { /* already gone */ }
  }
  return true
}

function takeLock(path, now, deps) {
  const line = holderLine()
  const temporary = `${path}.${randomUUID()}`
  try {
    writeFileSync(temporary, line, { flag: "wx", mode: 0o600 })
    const own = lstatSync(temporary, { bigint: true })
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try { linkSync(temporary, path); return { dev: own.dev, ino: own.ino, line } }
      catch (error) { if (error.code !== "EEXIST") throw error }
      const current = readLockFile(path)
      if (!current) return null
      if (current.missing) continue
      if (current.seen.length > 0) {
        if (!retire(path, deps, current)) return null
      } else {
        if (now() - Number(current.info.mtimeMs) <= LOCK_STALE_MS) return null
        if (!retireEmptyLock(path, current.info)) return null
      }
    }
    return null
  } finally {
    try { unlinkSync(temporary) } catch { /* already gone */ }
  }
}

function takeBindLock(path, deps) {
  const temporary = `${path}.${randomUUID()}`
  try {
    writeFileSync(temporary, holderLine(), { flag: "wx", mode: 0o600 })
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try { linkSync(temporary, path); return true } catch (error) { if (error.code !== "EEXIST") throw error }
      if (!retire(path, deps)) return false
    }
    return false
  } finally { try { unlinkSync(temporary) } catch { /* already gone */ } }
}

// The transport of one package. `fitting` returns a pathname that fits a Unix socket path and refuses any other with
// CHAT_SOCKET_PATH. `trustPath` returns `{ path }`, the path to connect to, or refuses the one it was given; without it a
// client connects to the path as it is.
export function ipcFor({ fitting, trustPath = path => ({ path }) }) {
  // A client connection: `call` sends one object and waits for one reply. The path is trusted first, and the connection goes
  // to the path that the check returned. `trust` replaces the check, for tests.
  function connect(path, { timeoutMs = 1500, trust = trustPath } = {}) {
    return new Promise((resolve, reject) => {
      let target
      try { target = trust(path).path } catch (error) { return reject(error) }
      const socket = net.createConnection(target)
      const link = channel(socket)
      const timer = setTimeout(() => { socket.destroy(); reject(refusal("CHAT_RECEIVER_TIMEOUT")) }, timeoutMs)
      socket.once("connect", () => {
        clearTimeout(timer)
        resolve({
          send: link.send,
          next: link.next,
          close: link.close,
          async call(value, ms) {
            if (!(await link.send(value))) throw refusal("CHAT_RECEIVER_CLOSED")
            const reply = await link.next(ms)
            if (reply === null) throw refusal("CHAT_RECEIVER_NO_REPLY")
            return reply
          },
        })
      })
      socket.once("error", error => { clearTimeout(timer); reject(error) })
    })
  }

  // Serve one handler per connection. The first frame selects the request; the
  // handler may reply, then read follow-up frames from the same session. A socket
  // left by a dead receiver is removed; a live one is never taken over.
  //
  // Two receivers can start for one session (the hook's start lock is released after
  // its own wait, whether or not the child has bound). So the probe, the unlink and the
  // bind run under the bind lock, a file next to the socket, held until the listener is up: a
  // second receiver then finds the first one bound and stops, and cannot unlink a live
  // listener's path. The lock is not the one the hooks hold to start a receiver. A
  // receiver that cannot take it exits as a running one.
  //
  // The listener is bound under a private name and linked to the public path, then the private name is dropped. Closing
  // a Node listener unlinks the name it was bound under, whatever is there by then, so with the public path as that
  // name a receiver that closed late would remove its successor's socket. With the private name, closing touches
  // nothing public: `close` removes the public path itself, only while that path is still this listener's file, and
  // only under the bind lock, so no successor can publish its socket between the check and the removal.
  //
  // `path` lies in the directory that the package's `assertPrivateDirectory` accepted. Both pathnames that are bound, the
  // private one and the public one, must fit a Unix socket path or `serve` refuses with CHAT_SOCKET_PATH before it listens.
  // The lock names are longer, but they are ordinary files, so that limit does not hold for them.
  async function serve(path, handler, { connectImpl = connect, alive = ownerAlive, startTime = processStartTime } = {}) {
    fitting(path)
    const gate = `${path}.bind`
    if (!takeBindLock(gate, { alive, startTime })) throw refusal("CHAT_RECEIVER_RUNNING")
    let server
    let own // dev and ino of the public path as this listener linked it
    try {
      let existing = null
      try { existing = lstatSync(path) } catch (error) { if (error.code !== "ENOENT") throw error }
      if (existing) {
        if (!existing.isSocket() || existing.uid !== process.geteuid()) throw refusal("CHAT_SOCKET_UNSAFE")
        // Only a refused connection (or a path that vanished) proves the listener is gone. A timeout or any other
        // error can come from a live receiver, so it is treated as one.
        const evidence = await connectImpl(path, { timeoutMs: 500 }).then(link => { link.close(); return "live" }, error => error?.code)
        if (!ABSENT.has(evidence)) throw refusal("CHAT_RECEIVER_RUNNING")
        try { unlinkSync(path) } catch (error) { if (error.code !== "ENOENT") throw error }
      }
      const bound = fitting(join(dirname(path), randomBytes(6).toString("hex")))
      server = net.createServer(async socket => {
        const session = channel(socket)
        try {
          const first = await session.next(5000)
          if (first) await handler(first, session)
        } catch { /* a handler failure ends only this connection */ }
        session.close()
      })
      await new Promise((resolve, reject) => {
        server.once("error", reject)
        server.listen(bound, () => { server.off("error", reject); resolve() })
      })
      try {
        chmodSync(bound, 0o600)
        linkSync(bound, path) // EEXIST: something took the path under the lock, so a receiver is running
        own = lstatSync(path, { bigint: true })
      } catch (error) {
        server.close()
        throw error.code === "EEXIST" ? refusal("CHAT_RECEIVER_RUNNING") : error
      } finally {
        try { unlinkSync(bound) } catch { /* already gone */ }
      }
    } finally {
      try { unlinkSync(gate) } catch { /* already gone */ }
    }
    return {
      // The check of the path and its removal are two system calls, so they run under the bind lock, which every receiver
      // holds while it publishes a socket: no successor can link its socket between them. A close that cannot take the
      // lock leaves the public path alone, because a successor may be publishing; a dead socket file is what the next
      // `serve` already recovers. The listener closes either way.
      close() {
        let held = false
        try { held = takeBindLock(gate, { alive, startTime }) } catch { /* no lock, no unlink */ }
        if (held) {
          try {
            const now = lstatSync(path, { bigint: true })
            if (now.dev === own.dev && now.ino === own.ino) unlinkSync(path)
          } catch { /* already gone */ } finally {
            try { unlinkSync(gate) } catch { /* already gone */ }
          }
        }
        // A client that connected just before the path went can still wait in the backlog, and a close would drop it without a
        // reply. One full turn of the event loop accepts it first.
        setImmediate(() => setImmediate(() => server.close()))
      },
    }
  }

  // Connect to the session's receiver, starting it when none answers. The lock
  // serializes concurrent starters so one session never gets two receivers.
  async function connectOrStart(where, {
    start, connectImpl = connect, sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
    now = Date.now, startMs = 4000, alive = ownerAlive, startTime = processStartTime,
  }) {
    const attempt = async () => {
      try { return await connectImpl(where.socket) }
      catch (error) { if (ABSENT.has(error?.code)) return null; throw error }
    }
    const first = await attempt()
    if (first) return first
    const deadline = now() + startMs
    while (now() < deadline) {
      const lockOwn = takeLock(where.lock, now, { alive, startTime })
      if (lockOwn) {
        try {
          const raced = await attempt()
          if (raced) return raced
          start()
          while (now() < deadline) {
            await sleep(50)
            const started = await attempt()
            if (started) return started
          }
        } finally {
          try {
            const current = readLockFile(where.lock)
            if (
              current
              && !current.missing
              && current.info.dev === lockOwn.dev
              && current.info.ino === lockOwn.ino
              && current.seen === lockOwn.line
            ) {
              unlinkSync(where.lock)
            }
          } catch { /* already gone */ }
        }
        break
      }
      await sleep(50)
      const other = await attempt()
      if (other) return other
    }
    throw refusal("CHAT_RECEIVER_UNAVAILABLE")
  }

  return { connect, serve, connectOrStart }
}
