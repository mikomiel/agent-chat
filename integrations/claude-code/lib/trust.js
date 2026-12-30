// Shared path-trust rules for local sockets and private files. Each package that uses a receiver or private-file
// ancestor check ships a byte-identical copy as lib/trust.js (integrations/shared/trust.js).
//
// Directories are walked from the root down, checking each before trusting entries beneath it, and re-verified by
// (dev, ino) using bigint stats so paths swapped during lookup or sharing high 64-bit inodes are refused.
import { lstatSync, readlinkSync, realpathSync } from "node:fs"
import { basename, dirname, join } from "node:path"

// Longest socket path accepted on every platform (macOS/BSD sun_path is 104 bytes including NUL).
export const MAX_SOCKET_PATH_BYTES = 103
export const MAX_LINK_HOPS = 8

const refusal = code => Object.assign(new Error(code), { code })
const defaultLstat = path => lstatSync(path, { bigint: true })
const sameId = (a, b) => BigInt(a) === BigInt(b)
const isOwnerOrRoot = (id, uid) => BigInt(id) === uid || BigInt(id) === 0n

export function fittingSocketPath(path, refuse) {
  if (Buffer.byteLength(path) > MAX_SOCKET_PATH_BYTES) throw refusal(refuse)
  return path
}

const guarded = (info, uid) => {
  const mode = Number(info.mode)
  return info.isDirectory() && isOwnerOrRoot(info.uid, uid) && ((mode & 0o022) === 0 || (mode & 0o1000) !== 0)
}

function classify(error, refuse) {
  if (error?.code === refuse || error?.code === "ENOENT" || error?.code === "ENOTDIR") return error
  return refusal(refuse)
}

// Drop trailing "/" and "." segments (preserving "/") because lstat("link/") and lstat("link/.") follow symlinks.
// Leave ".." intact so the walk resolves it after any link target, matching kernel traversal.
function unfollowed(directory) {
  const names = directory.split("/")
  while (names.length > 1 && ["", "."].includes(names.at(-1))) names.pop()
  return names.join("/") || (directory.startsWith("/") ? "/" : "")
}

const settings = ({
  refuse = "CHAT_UNTRUSTED",
  lstat = defaultLstat,
  realpath = realpathSync.native,
  readlink = readlinkSync,
  uid = process.geteuid(),
} = {}) => ({ refuse, lstat, realpath, readlink, uid: BigInt(uid) })

const heldName = (held, refuse) => {
  if (typeof held !== "string" || !held || held.includes("\uFFFD")) throw refusal(refuse)
  return held
}

function checkedChain(directory, { refuse, lstat, realpath, readlink, uid }) {
  const spelled = unfollowed(directory)
  if (lstat(spelled).isSymbolicLink()) throw refusal(refuse)
  const judged = new Map()
  const judge = (path, info) => {
    if (!guarded(info, uid)) throw refusal(refuse)
    if (!judged.has(path)) judged.set(path, { path, dev: info.dev, ino: info.ino })
  }
  const names = (spelled.startsWith("/") ? spelled : `${process.cwd()}/${spelled}`).split("/")
  let current = "/"
  judge(current, lstat(current))
  for (let hops = 0; names.length;) {
    const name = names.shift()
    if (name === "" || name === ".") continue
    if (name === "..") { current = dirname(current); continue }
    const next = join(current, name)
    const info = lstat(next)
    if (info.isSymbolicLink()) {
      if (++hops > MAX_LINK_HOPS || !isOwnerOrRoot(info.uid, uid)) throw refusal(refuse)
      const held = heldName(readlink(next), refuse)
      names.unshift(...held.split("/"))
      if (held.startsWith("/")) current = "/"
      continue
    }
    judge(next, info)
    current = next
  }
  if (spelled.includes("\uFFFD") || current.includes("\uFFFD") || realpath(spelled) !== current) throw refusal(refuse)
  return { spelled, real: current, chain: [...judged.values()] }
}

function unchanged({ spelled, real, chain }, { refuse, lstat, realpath }) {
  if (lstat(spelled).isSymbolicLink() || realpath(spelled) !== real) throw refusal(refuse)
  for (const { path, dev, ino } of chain) {
    const info = lstat(path)
    if (!info.isDirectory() || !sameId(info.dev, dev) || !sameId(info.ino, ino)) throw refusal(refuse)
  }
}

export function trustedDirectory(directory, options) {
  const rule = settings(options)
  try { return checkedChain(directory, rule).real } catch (error) { throw classify(error, rule.refuse) }
}

export function trustedFile(path, options = {}) {
  const rule = settings(options)
  if (typeof path !== "string" || path.endsWith("/") || path.includes("\uFFFD")) throw refusal(rule.refuse)
  try {
    const checked = checkedChain(dirname(path), rule)
    const target = join(checked.real, basename(path))
    const info = rule.lstat(target)
    unchanged(checked, rule)
    if (!info.isFile()) throw refusal(rule.refuse)
    return { path: target, dev: info.dev, ino: info.ino }
  } catch (error) { throw classify(error, rule.refuse) }
}

export function trustedSocket(path, options = {}) {
  const { follow = 0 } = options
  const rule = settings(options)
  const { refuse, lstat, readlink, uid } = rule
  if (typeof path !== "string" || path.endsWith("/") || path.includes("\uFFFD")) throw refusal(refuse)
  fittingSocketPath(path, refuse)
  try {
    for (let name = path, hops = 0; ; hops += 1) {
      const checked = checkedChain(dirname(name), rule)
      const { real } = checked
      const target = join(real, basename(name))
      fittingSocketPath(target, refuse)
      const info = lstat(target)
      unchanged(checked, rule)
      if (!sameId(info.uid, uid)) throw refusal(refuse)
      if (info.isSocket()) return { path: target, dev: info.dev, ino: info.ino }
      if (!info.isSymbolicLink() || hops >= follow) throw refusal(refuse)
      const held = readlink(target)
      if (typeof held !== "string" || !held || held.endsWith("/") || held.includes("\uFFFD")) throw refusal(refuse)
      name = held.startsWith("/") ? held : `${real === "/" ? "" : real}/${held}`
    }
  } catch (error) { throw classify(error, refuse) }
}
