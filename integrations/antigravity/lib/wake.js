// The place where the idle waiter (scripts/wait.js) meets its receiver. The terminal sandbox of Antigravity shows a command
// the system temp directory, but not the state directory and not the plugin. So the wake has a second socket and a copy of the
// waiter there, in a directory that only this user can open. The socket carries one word to the waiter and accepts no operation.
import { randomUUID } from "node:crypto"
import { lstatSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs"
import os from "node:os"
import { basename, isAbsolute, join } from "node:path"
import { armText } from "./channel.js"
import { refusal } from "./ipc-core.js"
import { assertPrivateDirectory, paths, serve } from "./ipc.js"

const WAITER = new URL("../scripts/wait.js", import.meta.url)
const quote = text => `'${text.replaceAll("'", "'\\''")}'`

function privateRuntimeDir(candidate) {
  if (typeof candidate !== "string" || !candidate || !isAbsolute(candidate)) return false
  try {
    const info = lstatSync(candidate)
    if (!info.isDirectory() || info.uid !== process.geteuid() || (info.mode & 0o777) !== 0o700) return false
    paths(join(candidate, "agent-chat"), "0")
    return true
  } catch {
    return false
  }
}

// Prefer a verified private XDG_RUNTIME_DIR/agent-chat; fall back to ~/.local/state/agent-chat/antigravity
// instead of a predictable directory inside shared /tmp.
export function wakeDirectory(env = process.env) {
  if (privateRuntimeDir(env.XDG_RUNTIME_DIR)) return join(env.XDG_RUNTIME_DIR, "agent-chat")
  const home = env.HOME || os.homedir()
  if (typeof home !== "string" || !home || !isAbsolute(home)) throw refusal("CHAT_SOCKET_DIRECTORY")
  return join(home, ".local", "state", "agent-chat", "antigravity")
}

// Rejects when the directory is not private or the socket cannot be served: there is then no wake, and nothing asks for one.
export async function openWake(conversationId, onWaiter, directory = wakeDirectory()) {
  try { mkdirSync(directory, { recursive: true, mode: 0o700 }) } catch (error) { if (error.code !== "EEXIST") throw error }
  assertPrivateDirectory(directory)
  const { socket } = paths(directory, conversationId)
  // Renamed into place: another conversation can start its waiter from the same path at this moment.
  const script = join(directory, "wait.js")
  const copy = `${script}.${randomUUID()}`
  writeFileSync(copy, readFileSync(WAITER), { flag: "wx", mode: 0o600 })
  renameSync(copy, script)
  const listener = await serve(socket, (_first, link) => onWaiter(link))
  return { text: armText(`node ${quote(script)} ${quote(basename(socket, ".sock"))}`), close: listener.close }
}
