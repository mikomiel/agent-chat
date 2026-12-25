// The place where the idle waiter (scripts/wait.js) meets its receiver. The terminal sandbox of Antigravity shows a command
// the system temp directory, but not the state directory and not the plugin. So the wake has a second socket and a copy of the
// waiter there, in a directory that only this user can open. The socket carries one word to the waiter and accepts no operation.
import { randomUUID } from "node:crypto"
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs"
import os from "node:os"
import { basename, join } from "node:path"
import { armText } from "./channel.js"
import { assertPrivateDirectory, paths, serve } from "./ipc.js"

const WAITER = new URL("../scripts/wait.js", import.meta.url)
const quote = text => `'${text.replaceAll("'", "'\\''")}'`

// Rejects when the directory is not private or the socket cannot be served: there is then no wake, and nothing asks for one.
export async function openWake(conversationId, onWaiter, temporary = os.tmpdir()) {
  const directory = join(temporary, `agent-chat-${process.geteuid()}`)
  try { mkdirSync(directory, { mode: 0o700 }) } catch (error) { if (error.code !== "EEXIST") throw error }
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
