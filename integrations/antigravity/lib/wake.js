// The place where the idle waiter (scripts/wait.js) meets its receiver. The terminal sandbox of Antigravity shows a command
// the system temp directory, but not the state directory and not the plugin. So the wake has a second socket and a copy of the
// waiter there, in a private random directory that only this user can open. The socket carries one word to the waiter and
// accepts no operation.
import { createHash, randomBytes, randomUUID } from "node:crypto"
import { closeSync, constants, fstatSync, linkSync, lstatSync, mkdirSync, openSync, readdirSync, readFileSync, readlinkSync, realpathSync, renameSync, rmdirSync, unlinkSync, writeFileSync } from "node:fs"
import os from "node:os"
import { basename, dirname, isAbsolute, join, resolve } from "node:path"
import { armText } from "./channel.js"
import { assertPrivateDirectory, serve } from "./ipc.js"
import { refusal } from "./ipc-core.js"
import { ownerAlive, processStartTime } from "./process.js"

const WAITER = new URL("../scripts/wait.js", import.meta.url)
// The waiter of this receiver, and the program that the native receiver puts here. A sandboxed command can write to the
// directory, so nothing outside the sandbox runs a file of it, and this receiver only removes that program.
const WAITERS = new Set(["wait.js", "sessionyard-session"])
const TOKEN_RE = /^[0-9a-f]{12}$/
const MAX_SYMLINK_HOPS = 8
const MAX_TOKEN_BYTES = 32n
const MAX_LOCK_BYTES = 128n
const MAX_SOCKET_PATH_BYTES = 100
const LOCK_WAIT_MS = 2_000
const LOCK_STALE_MS = 30_000
const TTL_GRACE_SECONDS = 60
const LOCK_RE = /^(\d+) (\S+) (\S+)\n?$/
const processTokens = new Map()
const activeOpens = new Map()
const quote = text => `'${text.replaceAll("'", "'\\''")}'`
const mintToken = () => randomBytes(6).toString("hex")
const safeUnlink = path => { try { unlinkSync(path) } catch { /* already gone */ } }
const sameLock = (cur, ref, seen) => Boolean(cur && !cur.missing && cur.info.dev === ref.dev && cur.info.ino === ref.ino && cur.info.mtimeNs === ref.mtimeNs && cur.seen === seen)

function unfollowed(path) {
  let text = path
  while (text.length > 1) {
    if (text.endsWith("/")) text = text.slice(0, -1)
    else if (text.endsWith("/.")) text = text.slice(0, -2) || "/"
    else break
  }
  return text
}

const isSafeAncestor = (info, uid) =>
  info.isDirectory() && (info.uid === uid || info.uid === 0n) && ((info.mode & 0o022n) === 0n || (info.mode & 0o1000n) !== 0n)

function checkAncestors(spelled, uid) {
  let current = "/"
  let remaining = spelled.split("/").filter(Boolean)
  let hops = 0
  if (!isSafeAncestor(lstatSync(current, { bigint: true }), uid)) throw refusal("CHAT_SOCKET_DIRECTORY")
  while (remaining.length) {
    const part = remaining.shift()
    if (part === ".") continue
    if (part === "..") { current = dirname(current); continue }
    const next = join(current, part)
    const info = lstatSync(next, { bigint: true })
    if (info.isSymbolicLink()) {
      if ((info.uid !== uid && info.uid !== 0n) || (hops += 1) > MAX_SYMLINK_HOPS) throw refusal("CHAT_SOCKET_DIRECTORY")
      const target = readlinkSync(next)
      const expanded = isAbsolute(target) ? target : resolve(current, target)
      current = "/"
      remaining = [...expanded.split("/").filter(Boolean), ...remaining]
      continue
    }
    if (!isSafeAncestor(info, uid)) throw refusal("CHAT_SOCKET_DIRECTORY")
    current = next
  }
}

function validatedTemp(temporary) {
  if (typeof temporary !== "string" || !temporary || !isAbsolute(temporary)) throw refusal("CHAT_SOCKET_DIRECTORY")
  const uid = BigInt(process.geteuid())
  const spelled = unfollowed(temporary)
  try {
    checkAncestors(spelled, uid)
    const realTemp = realpathSync.native(spelled)
    let prefix = "/"
    if (!isSafeAncestor(lstatSync(prefix, { bigint: true }), uid)) throw refusal("CHAT_SOCKET_DIRECTORY")
    for (const part of realTemp.split("/").filter(Boolean)) {
      prefix = join(prefix, part)
      if (!isSafeAncestor(lstatSync(prefix, { bigint: true }), uid)) throw refusal("CHAT_SOCKET_DIRECTORY")
    }
    return realTemp
  } catch { throw refusal("CHAT_SOCKET_DIRECTORY") }
}

function readLock(lockPath) {
  let fd
  try { fd = openSync(lockPath, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK) } catch (error) {
    return error.code === "ENOENT" ? { missing: true } : null
  }
  try {
    const info = fstatSync(fd, { bigint: true })
    if (!info.isFile() || info.uid !== BigInt(process.geteuid()) || info.size > MAX_LOCK_BYTES) return null
    return { info, seen: readFileSync(fd, "utf8") }
  } catch { return null } finally { closeSync(fd) }
}

function retireLock(lockPath, current) {
  const match = LOCK_RE.exec(current.seen)
  const pid = match ? Number(match[1]) : 0
  if (match && Number.isInteger(pid) && pid > 1) {
    const startNow = match[2] !== "-" ? processStartTime(pid) : null
    if (ownerAlive(pid) && (startNow === null || startNow === match[2])) return false
  } else if (Date.now() - Number(current.info.mtimeMs) <= LOCK_STALE_MS) return false
  const key = current.seen || `${current.info.dev}-${current.info.ino}-${current.info.mtimeNs}`
  const retired = `${lockPath}.retired-${createHash("sha256").update(key).digest("hex").slice(0, 16)}`
  try { linkSync(lockPath, retired) } catch (error) { return error.code === "ENOENT" }
  try { if (sameLock(readLock(retired), current.info, current.seen)) safeUnlink(lockPath) } finally { safeUnlink(retired) }
  return true
}

function tryLockSync(lockPath) {
  const line = `${process.pid} ${processStartTime(process.pid) ?? "-"} ${randomUUID()}\n`
  const temp = `${lockPath}.${randomUUID()}`
  writeFileSync(temp, line, { flag: "wx", mode: 0o600 })
  try {
    const own = lstatSync(temp, { bigint: true })
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try { linkSync(temp, lockPath); return () => { if (sameLock(readLock(lockPath), own, line)) safeUnlink(lockPath) } }
      catch (error) { if (error.code !== "EEXIST") throw error }
      const current = readLock(lockPath)
      if (!current) return null
      if (!current.missing && !retireLock(lockPath, current)) return null
    }
    return null
  } finally { safeUnlink(temp) }
}

async function acquireLockAsync(lockPath) {
  const deadline = Date.now() + LOCK_WAIT_MS
  for (;;) {
    const unlock = tryLockSync(lockPath)
    if (unlock) return unlock
    if (Date.now() >= deadline) throw refusal("CHAT_SOCKET_DIRECTORY")
    await new Promise(resolve => setTimeout(resolve, 10))
  }
}

function writeToken(stateDirectory, token, { replace = false } = {}) {
  assertPrivateDirectory(stateDirectory)
  const tokenPath = join(stateDirectory, "wake.id")
  const tempPath = `${tokenPath}.${randomUUID()}`
  writeFileSync(tempPath, `${token}\n`, { flag: "wx", mode: 0o600 })
  try {
    if (replace) renameSync(tempPath, tokenPath)
    else try { linkSync(tempPath, tokenPath) } catch (error) {
      if (error.code === "EEXIST") return readOrCreateToken(stateDirectory)
      throw error
    }
    return token
  } finally { safeUnlink(tempPath) }
}

function readOrCreateToken(stateDirectory, { allowRepair = false } = {}) {
  assertPrivateDirectory(stateDirectory)
  let fd
  try { fd = openSync(join(stateDirectory, "wake.id"), constants.O_RDONLY | constants.O_NOFOLLOW) } catch (error) {
    if (error.code === "ENOENT") return writeToken(stateDirectory, mintToken())
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  try {
    const info = fstatSync(fd, { bigint: true })
    if (!info.isFile() || info.uid !== BigInt(process.geteuid()) || (info.mode & 0o077n) !== 0n || info.nlink !== 1n || info.size > MAX_TOKEN_BYTES) throw refusal("CHAT_SOCKET_DIRECTORY")
    const text = readFileSync(fd, "utf8").trim()
    if (TOKEN_RE.test(text)) return text
    if (!allowRepair) throw refusal("CHAT_SOCKET_DIRECTORY")
  } finally { closeSync(fd) }
  return writeToken(stateDirectory, mintToken(), { replace: true })
}

function resolveWakeDirectory(realTemp, stateDirectory, allowRepair = false) {
  if (stateDirectory !== null) return join(realTemp, `agent-chat-${readOrCreateToken(stateDirectory, { allowRepair })}`)
  let token = processTokens.get(realTemp)
  if (!token) { token = mintToken(); processTokens.set(realTemp, token) }
  return join(realTemp, `agent-chat-${token}`)
}

function wakeSocket(directory, conversationId) {
  const socket = join(directory, `${createHash("sha256").update(conversationId).digest("hex").slice(0, 12)}.sock`)
  if (Buffer.byteLength(socket, "utf8") > MAX_SOCKET_PATH_BYTES) throw refusal("CHAT_SOCKET_PATH")
  return socket
}

// Checks and removes the empty marker of a retired waiter. It reads nothing from it, and refuses a link, another owner, a
// second name and any content: a command in the sandbox can write to the directory.
export function consumeExpired(socket) {
  const path = `${socket}.expired`
  try {
    const info = lstatSync(path, { bigint: true })
    if (!info.isFile() || info.uid !== BigInt(process.geteuid()) || info.nlink !== 1n || info.size !== 0n) return false
  } catch { return false }
  safeUnlink(path)
  safeUnlink(socket.replace(/\.sock$/, ".ttl"))
  return true
}

export function wakeDirectory(temporary = os.tmpdir(), stateDirectory = null) {
  return resolveWakeDirectory(validatedTemp(temporary), stateDirectory)
}

function ttlExpired(path) {
  let fd
  try { fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK) } catch { return true }
  try {
    const info = fstatSync(fd, { bigint: true })
    if (!info.isFile() || info.uid !== BigInt(process.geteuid()) || info.nlink !== 1n || info.size > 32n) return true
    const expiry = Number.parseInt(readFileSync(fd, "utf8").trim(), 10)
    return !Number.isFinite(expiry) || Math.floor(Date.now() / 1000) > expiry
  } catch { return true } finally { closeSync(fd) }
}

function pruneExpiredTTLs(directory) {
  let entries
  try { entries = readdirSync(directory) } catch { return }
  for (const name of entries) {
    if (!name.endsWith(".ttl")) continue
    const path = join(directory, name)
    if (ttlExpired(path)) safeUnlink(path)
  }
}

function cleanupWakeDirectory(directory) {
  try {
    pruneExpiredTTLs(directory)
    const entries = readdirSync(directory)
    if (!entries.every(name => WAITERS.has(name))) return // an expiry marker, TTL handoff or another socket keeps the directory
    for (const name of entries) safeUnlink(join(directory, name)) // what is no file stays, and so does the directory
    rmdirSync(directory)
  } catch (error) {
    if (!["ENOENT", "ENOTEMPTY", "EACCES"].includes(error?.code)) throw error
  }
}

// Rejects when the directory is not private or the socket cannot be served: there is then no wake, and nothing asks for one.
export async function openWake(conversationId, onWaiter, temporary = os.tmpdir(), stateDirectory = null, maxDisconnectedSeconds = 0) {
  const realTemp = validatedTemp(temporary)
  const uid = BigInt(process.geteuid())
  activeOpens.set(realTemp, (activeOpens.get(realTemp) ?? 0) + 1)
  try {
    let unlock = null
    if (stateDirectory !== null) {
      assertPrivateDirectory(stateDirectory)
      unlock = await acquireLockAsync(join(stateDirectory, "wake.lock"))
    }
    try {
      let directory = resolveWakeDirectory(realTemp, stateDirectory, true)
      const rotate = () => {
        const fresh = mintToken()
        if (stateDirectory !== null) writeToken(stateDirectory, fresh, { replace: true })
        else processTokens.set(realTemp, fresh)
        const nextDir = join(realTemp, `agent-chat-${fresh}`)
        mkdirSync(nextDir, { mode: 0o700 })
        return nextDir
      }
      let existing = null
      try { existing = lstatSync(directory, { bigint: true }) } catch (error) { if (error.code !== "ENOENT") throw error }
      if (existing === null) {
        try { mkdirSync(directory, { mode: 0o700 }) } catch (error) {
          if (error.code !== "EEXIST") throw error
          if (lstatSync(directory, { bigint: true }).uid !== uid) directory = rotate()
        }
      } else if (existing.uid !== uid) directory = rotate()
      assertPrivateDirectory(directory)
      pruneExpiredTTLs(directory)
      const socket = wakeSocket(directory, conversationId)
      const maxDisconnected = Number.isInteger(maxDisconnectedSeconds) && maxDisconnectedSeconds > 0 ? maxDisconnectedSeconds : 0
      const ttlMarker = socket.replace(/\.sock$/, ".ttl")
      let connected = false
      const armed = () => {
        if (maxDisconnected <= 0) return
        try {
          const expiry = Math.floor(Date.now() / 1000) + maxDisconnected + TTL_GRACE_SECONDS
          const temp = `${ttlMarker}.${randomUUID()}`
          writeFileSync(temp, `${expiry}\n`, { flag: "wx", mode: 0o600 })
          try { renameSync(temp, ttlMarker) } finally { safeUnlink(temp) }
        } catch { /* the directory may be gone */ }
      }
      const disarmed = () => { safeUnlink(ttlMarker) }
      if (maxDisconnected <= 0) disarmed()
      // Renamed into place: another conversation can start its waiter from the same path at this moment.
      const script = join(directory, "wait.js")
      const copy = `${script}.${randomUUID()}`
      writeFileSync(copy, readFileSync(WAITER), { flag: "wx", mode: 0o600 })
      renameSync(copy, script)
      const listener = await serve(socket, (_first, link) => {
        connected = true
        armed()
        return onWaiter(link)
      })
      const close = () => {
        listener.close()
        if (connected) armed()
        if ((activeOpens.get(realTemp) ?? 0) > 0) return
        if (stateDirectory === null) return cleanupWakeDirectory(directory)
        let drop
        try { drop = tryLockSync(join(stateDirectory, "wake.lock")) } catch { return }
        if (drop) try { cleanupWakeDirectory(directory) } finally { drop() }
      }
      const command = `node ${quote(script)} ${quote(basename(socket, ".sock"))}` + (maxDisconnected > 0 ? ` ${maxDisconnected}` : "")
      let sawExpired = consumeExpired(socket)
      const takeExpired = () => {
        const found = sawExpired || consumeExpired(socket)
        sawExpired = false
        return found
      }
      return { text: armText(command), close, expired: sawExpired, takeExpired, armed, disarmed }
    } finally { unlock?.() }
  } finally {
    const left = (activeOpens.get(realTemp) ?? 1) - 1
    if (left > 0) activeOpens.set(realTemp, left); else activeOpens.delete(realTemp)
  }
}
