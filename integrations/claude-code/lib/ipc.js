// The local transport between a hook command and its session's receiver:
// newline-delimited JSON over a Unix socket inside the private state directory.
//
// The state directory is the one the product's worker already requires to be
// owned by the user with mode 0700, so the socket needs no other access control.
// This module owns the paths, the directory check and the reservation's clock; the
// transport itself is lib/ipc-core.js, a byte-identical copy of
// integrations/shared/ipc-core.js.
import { createHash } from "node:crypto"
import { lstatSync } from "node:fs"
import os from "node:os"
import { join } from "node:path"
import { ipcFor, refusal } from "./ipc-core.js"
import { trustedDirectory, trustedSocket } from "./trust.js"

export { MAX_LINE, setupHash } from "./ipc-core.js"

// sun_path holds 104 bytes on macOS and 108 on Linux, including the terminator.
const MAX_PATH_BYTES = 100

function fitting(path) {
  if (Buffer.byteLength(path) > MAX_PATH_BYTES) throw refusal("CHAT_SOCKET_PATH")
  return path
}

// The clock that counts a reservation (reservation.js): milliseconds on a clock that counts time spent suspended, which neither the wall
// clock (a step moves it) nor `performance.now` (on Linux a suspend stops it) does. On macOS it is process.hrtime, which libuv reads from
// mach_continuous_time, a clock that counts sleep. Elsewhere it is os.uptime: on Linux CLOCK_BOOTTIME, read from /proc/uptime in steps
// of 10 ms. It is one clock for the whole host, so a hook and its receiver can compare times on it (`write_by`, `started_at`).
export const sinceReader = platform => (platform === "darwin" ? () => Number(process.hrtime.bigint()) / 1e6 : () => os.uptime() * 1000)

export function paths(directory, sessionId) {
  const digest = createHash("sha256").update(sessionId).digest("hex").slice(0, 16)
  const socket = fitting(join(directory, `claude-${digest}.sock`))
  return { socket, lock: join(directory, `claude-${digest}.lock`) }
}

export function assertPrivateDirectory(directory) {
  const real = trustedDirectory(directory, { refuse: "CHAT_SOCKET_DIRECTORY" })
  const info = lstatSync(real, { bigint: true })
  if (!info.isDirectory() || info.uid !== BigInt(process.geteuid()) || (Number(info.mode) & 0o777) !== 0o700) {
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  return real
}

const trustPath = path => trustedSocket(path, { refuse: "CHAT_SOCKET_UNTRUSTED" })
export const { connect, serve, connectOrStart } = ipcFor({ fitting, trustPath })
