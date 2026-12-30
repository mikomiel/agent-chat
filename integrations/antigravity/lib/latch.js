// The record of a latch: an empty file in the private state directory. A receiver whose chat is latched off writes it and
// ends, and a turn hook that finds it starts no receiver. Its name is the whole record:
//   <socket base>-<owner pid>-<owner start time>-<config identity>.off
// It never holds `setupHash` or the digest of the connection key, because neither may be in a file.
import { createHash } from "node:crypto"
import { lstatSync, readdirSync, unlinkSync, writeFileSync } from "node:fs"
import { basename, dirname, join } from "node:path"
import { ownerAlive, processStartTime } from "./process.js"

const MARKER = /^(antigravity-[0-9a-f]{16})-([1-9]\d*)-(\d+)-([0-9a-f]{16})\.off$/
const base = socket => basename(socket, ".sock")

export const latchName = (socket, pid, start, identity) => `${base(socket)}-${pid}-${start}-${identity}.off`

// Which file the config is, not what it holds. Every write gives another identity, also one with the same content.
export function configIdentity(path, stat = lstatSync) {
  try {
    const { dev, ino, size, ctimeNs } = stat(path, { bigint: true })
    return createHash("sha256").update(`${dev}:${ino}:${size}:${ctimeNs}`).digest("hex").slice(0, 16)
  } catch { return null }
}

// True when the marker is there. False leaves the caller to keep the latch itself.
export function writeLatch(socket, pid, start, identity) {
  if (start === null || identity === null) return false
  try {
    writeFileSync(join(dirname(socket), latchName(socket, pid, start, identity)), "", { flag: "wx", mode: 0o600 })
    return true
  } catch (error) { return error?.code === "EEXIST" }
}

// Whether a marker keeps chat off for this conversation. Its owner must be proved to run; a hook of another process is then
// refused too, as a running receiver does (`handle` in lib/receiver.js). A hook of the owner needs the same config as well.
// A wrong "true" turns chat off without a notice, so every error counts as no marker. A marker of this conversation that does
// not hold is removed, or it could hold after the receiver that starts now. A marker of an ended process is removed for every
// conversation: a pid with its start time does not come back before a reboot.
export function isLatched(socket, pid, identity, { alive = ownerAlive, startTime = processStartTime } = {}) {
  let held = false
  try {
    const directory = dirname(socket)
    for (const name of readdirSync(directory)) {
      const [, conversation, ownerPid, start, config] = MARKER.exec(name) ?? []
      if (!conversation) continue
      const owner = Number(ownerPid)
      const current = alive(owner) ? startTime(owner) : undefined // null: it runs, and its start time cannot be read
      const own = conversation === base(socket)
      if (own && current === start && (owner !== pid || config === identity)) held = true
      else if (own || (current !== null && current !== start)) {
        try { unlinkSync(join(directory, name)) } catch { /* already gone */ }
      }
    }
  } catch { return false }
  return held
}
