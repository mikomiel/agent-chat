// The place where the idle waiter (scripts/wait.js) meets its receiver. The terminal sandbox of Antigravity shows a command
// the system temp directory, but not the state directory and not the plugin. So the wake has a second socket and a copy of the
// waiter there, in a private random directory that only this user can open. The socket carries one word to the waiter and
// accepts no operation.
import { createHash, randomBytes, randomUUID } from "node:crypto"
import {
  closeSync,
  constants,
  fstatSync,
  lstatSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  realpathSync,
  renameSync,
  rmdirSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import os from "node:os"
import { basename, dirname, isAbsolute, join, resolve } from "node:path"
import { armText } from "./channel.js"
import { assertPrivateDirectory, serve } from "./ipc.js"
import { refusal } from "./ipc-core.js"

const WAITER = new URL("../scripts/wait.js", import.meta.url)
const TOKEN_RE = /^[0-9a-f]{12}$/
const MAX_SYMLINK_HOPS = 8
const MAX_TOKEN_BYTES = 32n
const MAX_SOCKET_PATH_BYTES = 100
const processTokens = new Map()
const quote = text => `'${text.replaceAll("'", "'\\''")}'`
const mintToken = () => randomBytes(6).toString("hex")

function unfollowed(path) {
  let text = path
  while (text.length > 1) {
    if (text.endsWith("/")) text = text.slice(0, -1)
    else if (text.endsWith("/.")) text = text.slice(0, -2) || "/"
    else break
  }
  return text
}

function isSafeAncestor(info, uid) {
  if (!info.isDirectory()) return false
  if (info.uid !== uid && info.uid !== 0n) return false
  return (info.mode & 0o022n) === 0n || (info.mode & 0o1000n) !== 0n
}

function checkAncestors(spelled, uid) {
  let current = "/"
  let remaining = spelled.split("/").filter(Boolean)
  let hops = 0
  const rootInfo = lstatSync(current, { bigint: true })
  if (!isSafeAncestor(rootInfo, uid)) throw refusal("CHAT_SOCKET_DIRECTORY")
  while (remaining.length) {
    const part = remaining.shift()
    if (part === ".") continue
    if (part === "..") {
      current = dirname(current)
      continue
    }
    const next = join(current, part)
    const info = lstatSync(next, { bigint: true })
    if (info.isSymbolicLink()) {
      if (info.uid !== uid && info.uid !== 0n) throw refusal("CHAT_SOCKET_DIRECTORY")
      hops += 1
      if (hops > MAX_SYMLINK_HOPS) throw refusal("CHAT_SOCKET_DIRECTORY")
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
  if (typeof temporary !== "string" || !temporary || !isAbsolute(temporary)) {
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  const uid = BigInt(process.geteuid())
  const spelled = unfollowed(temporary)
  let leaf
  try {
    leaf = lstatSync(spelled, { bigint: true })
  } catch {
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  if (leaf.isSymbolicLink() || !isSafeAncestor(leaf, uid)) {
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  let realTemp
  try {
    checkAncestors(spelled, uid)
    realTemp = realpathSync.native(spelled)
    let prefix = "/"
    if (!isSafeAncestor(lstatSync(prefix, { bigint: true }), uid)) {
      throw refusal("CHAT_SOCKET_DIRECTORY")
    }
    for (const part of realTemp.split("/").filter(Boolean)) {
      prefix = join(prefix, part)
      if (!isSafeAncestor(lstatSync(prefix, { bigint: true }), uid)) {
        throw refusal("CHAT_SOCKET_DIRECTORY")
      }
    }
  } catch {
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  return realTemp
}

function writeToken(stateDirectory, token) {
  assertPrivateDirectory(stateDirectory)
  const tokenPath = join(stateDirectory, "wake.id")
  const tempPath = `${tokenPath}.${randomUUID()}`
  writeFileSync(tempPath, `${token}\n`, { flag: "wx", mode: 0o600 })
  try {
    renameSync(tempPath, tokenPath)
  } catch (error) {
    try { unlinkSync(tempPath) } catch { /* best effort cleanup */ }
    throw error
  }
  return token
}

function readOrCreateToken(stateDirectory) {
  assertPrivateDirectory(stateDirectory)
  const tokenPath = join(stateDirectory, "wake.id")
  let fd
  try {
    fd = openSync(tokenPath, constants.O_RDONLY | constants.O_NOFOLLOW)
  } catch (error) {
    if (error.code === "ENOENT") return writeToken(stateDirectory, mintToken())
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  try {
    const info = fstatSync(fd, { bigint: true })
    if (
      !info.isFile() ||
      info.uid !== BigInt(process.geteuid()) ||
      (info.mode & 0o077n) !== 0n ||
      info.nlink !== 1n ||
      info.size > MAX_TOKEN_BYTES
    ) {
      throw refusal("CHAT_SOCKET_DIRECTORY")
    }
    const text = readFileSync(fd, "utf8").trim()
    if (!TOKEN_RE.test(text)) throw refusal("CHAT_SOCKET_DIRECTORY")
    return text
  } finally {
    closeSync(fd)
  }
}

function resolveWakeDirectory(realTemp, stateDirectory) {
  let token
  if (stateDirectory !== null) {
    token = readOrCreateToken(stateDirectory)
  } else {
    token = processTokens.get(realTemp)
    if (!token) {
      token = mintToken()
      processTokens.set(realTemp, token)
    }
  }
  return join(realTemp, `agent-chat-${token}`)
}

function wakeSocket(directory, conversationId) {
  const digest = createHash("sha256").update(conversationId).digest("hex").slice(0, 12)
  const socket = join(directory, `${digest}.sock`)
  if (Buffer.byteLength(socket, "utf8") > MAX_SOCKET_PATH_BYTES) throw refusal("CHAT_SOCKET_PATH")
  return socket
}

export function wakeDirectory(temporary = os.tmpdir(), stateDirectory = null) {
  return resolveWakeDirectory(validatedTemp(temporary), stateDirectory)
}

function cleanupWakeDirectory(directory) {
  try {
    const entries = readdirSync(directory)
    if (!entries.every(name => name === "wait.js")) return
    if (readdirSync(directory).some(name => name.endsWith(".sock"))) return
    if (entries.length) unlinkSync(join(directory, "wait.js"))
    rmdirSync(directory)
  } catch (error) {
    if (!["ENOENT", "ENOTEMPTY", "EACCES"].includes(error?.code)) throw error
  }
}

// Rejects when the directory is not private or the socket cannot be served: there is then no wake, and nothing asks for one.
export async function openWake(conversationId, onWaiter, temporary = os.tmpdir(), stateDirectory = null) {
  const realTemp = validatedTemp(temporary)
  const uid = BigInt(process.geteuid())
  let directory = resolveWakeDirectory(realTemp, stateDirectory)
  const rotate = () => {
    const fresh = mintToken()
    if (stateDirectory !== null) writeToken(stateDirectory, fresh)
    else processTokens.set(realTemp, fresh)
    const nextDir = join(realTemp, `agent-chat-${fresh}`)
    mkdirSync(nextDir, { mode: 0o700 })
    return nextDir
  }
  let existing = null
  try {
    existing = lstatSync(directory, { bigint: true })
  } catch (error) {
    if (error.code !== "ENOENT") throw error
  }
  if (existing === null) {
    try {
      mkdirSync(directory, { mode: 0o700 })
    } catch (error) {
      if (error.code !== "EEXIST") throw error
      const raced = lstatSync(directory, { bigint: true })
      if (raced.uid !== uid) directory = rotate()
    }
  } else if (existing.uid !== uid) {
    directory = rotate()
  }
  assertPrivateDirectory(directory)
  const socket = wakeSocket(directory, conversationId)
  // Renamed into place: another conversation can start its waiter from the same path at this moment.
  const script = join(directory, "wait.js")
  const copy = `${script}.${randomUUID()}`
  writeFileSync(copy, readFileSync(WAITER), { flag: "wx", mode: 0o600 })
  renameSync(copy, script)
  const listener = await serve(socket, (_first, link) => onWaiter(link))
  const close = () => { listener.close(); cleanupWakeDirectory(directory) }
  return { text: armText(`node ${quote(script)} ${quote(basename(socket, ".sock"))}`), close }
}
