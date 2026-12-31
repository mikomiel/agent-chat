// The local transport between a hook command and its session's receiver:
// newline-delimited JSON over a Unix socket inside the private state directory.
//
// The state directory is the one the product's worker already requires to be
// owned by the user with mode 0700, so the socket needs no other access control.
// That holds only while nobody else can swap the directory or the socket, so the
// directory and every one above it must be unchangeable by others, and a client
// connects only to a socket of the current user that passed the same check as the
// app-server socket (lib/trust.js). This module owns the paths and those checks; the
// transport itself is lib/ipc-core.js, a byte-identical copy of
// integrations/shared/ipc-core.js.
import { createHash } from "node:crypto"
import { lstatSync } from "node:fs"
import { join } from "node:path"
import { HARNESS } from "./config.js"
import { ipcFor, refusal } from "./ipc-core.js"
import { fittingSocketPath, trustedDirectory, trustedSocket } from "./trust.js"

export { MAX_LINE, setupHash } from "./ipc-core.js"

const fitting = path => fittingSocketPath(path, "CHAT_SOCKET_PATH")

// The socket, the start lock and the queue-wake mark of one session, inside `directory`: the canonical path that
// `assertPrivateDirectory` returned.
// A socket name that would not fit a Unix socket path (the limit of lib/trust.js) is refused as CHAT_SOCKET_PATH.
export function paths(directory, sessionId) {
  const digest = createHash("sha256").update(sessionId).digest("hex").slice(0, 16)
  const socket = fitting(join(directory, `${HARNESS}-${digest}.sock`))
  return { socket, lock: join(directory, `${HARNESS}-${digest}.lock`), wake: join(directory, `${HARNESS}-${digest}.wake`) }
}

// The state directory must be the user's own, mode 0700, not a symlink, and below directories that nobody else can change
// (lib/trust.js). It returns the directory's canonical path, every symlink above it resolved, and the caller uses that
// path, and no other spelling of it, for everything it keeps there: the start lock, the receiver's socket and its bind
// lock, the binding file, and the worker's directory. A spelling that goes through a link would let the link be moved
// between the check and the use.
export function assertPrivateDirectory(directory) {
  const real = trustedDirectory(directory, { refuse: "CHAT_SOCKET_DIRECTORY" })
  const info = lstatSync(real)
  if (!info.isDirectory() || info.uid !== process.geteuid() || (info.mode & 0o777) !== 0o700) {
    throw refusal("CHAT_SOCKET_DIRECTORY")
  }
  return real
}

// A client connects to the checked real path: a socket that another user owns, that sits below a directory others can
// change, or whose real path is too long for a Unix socket is refused as CHAT_SOCKET_UNTRUSTED before anything is
// connected to.
const trustPath = path => trustedSocket(path, { refuse: "CHAT_SOCKET_UNTRUSTED" })
export const { connect, serve, connectOrStart } = ipcFor({ fitting, trustPath })
