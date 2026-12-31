// The queue wake: `codex queue --thread <id> --message <text>` (Codex 0.180.0), for a session without a control socket.
//
// Exit 0 means only that the message is stored: one for a closed session stays stored and runs at its next resume, and no
// command lists or removes it. So one mark file per session says that a wake may be stored. It is written before the command
// runs, whatever the command then does, and only the prompt hook of the queued turn removes it (`ran`). A second file keeps the
// message ids of the newest wake (`seen`), so a receiver that starts later does not wake again for the same messages.
//
// The hooks of 0.180.0 never say `plan`, so the mode is read from the session file that they name (`sessionMode`).
import { spawn } from "node:child_process"
import { closeSync, constants, existsSync, fstatSync, lstatSync, openSync, readFileSync, readSync, rmSync, writeFileSync } from "node:fs"
import { QUEUE_WAKE_TEXT } from "./channel.js"
import { trustedFile } from "./trust.js"

const COMMAND_MS = 5_000
// The most that is read from the end of the session file.
const TAIL_BYTES = 8 * 1024 * 1024
// A session id that is not a thread id could be read as a session name or an option.
const THREAD_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

// What codex reads to find its own state, and nothing else of the environment.
export const codexEnv = env => Object.fromEntries(["HOME", "CODEX_HOME"].flatMap(name => (typeof env[name] === "string" ? [[name, env[name]]] : [])))

// The collaboration mode of the session, from its session file (`transcript_path` of the hooks), or null. The newest record
// that names it decides: a `turn_context`, written for each turn and without the field until the first Plan turn, or a
// `thread_settings_applied`, written also for a switch with no turn. The format is not a stable interface of Codex, so
// whatever cannot be read is null.
export function sessionMode(path, limit = TAIL_BYTES) {
  let text
  let cut
  try {
    const fd = openSync(path, constants.O_RDONLY | constants.O_NONBLOCK)
    try {
      const info = fstatSync(fd)
      if (!info.isFile()) return null
      const tail = Buffer.alloc(Math.min(info.size, limit))
      readSync(fd, tail, 0, tail.length, info.size - tail.length)
      cut = info.size > tail.length // then the first line is a part of one
      text = tail.toString("utf8")
    } finally { closeSync(fd) }
  } catch { return null }
  const lines = text.split("\n")
  if (lines.pop() !== "") return null // a record is being written
  for (let index = lines.length - 1; index >= (cut ? 1 : 0); index -= 1) {
    const line = lines[index]
    if (!line.includes('"turn_context"') && !line.includes('"thread_settings_applied"')) continue
    let record
    try { record = JSON.parse(line) } catch { return null }
    const payload = record?.payload
    if (record?.type === "turn_context" && payload) return payload.collaboration_mode == null ? "default" : payload.collaboration_mode.mode ?? null
    if (record?.type === "event_msg" && payload?.type === "thread_settings_applied") return payload.thread_settings?.collaboration_mode?.mode ?? null
  }
  return null
}

// Checked before every command: the path rule of the config file (trust.js), and a program of the user or of root that
// nobody else can write. The file itself is not followed, so a link is refused. The canonical path, or null.
function trustedProgram(path, trust) {
  try {
    const found = trustedFile(path, { ...trust, refuse: "CHAT_PROGRAM_UNTRUSTED" })
    const info = (trust.lstat ?? (name => lstatSync(name, { bigint: true })))(found.path)
    const mode = Number(info.mode)
    const sound = info.isFile() && info.dev === found.dev && info.ino === found.ino
      && (info.uid === BigInt(process.geteuid()) || info.uid === 0n) && (mode & 0o022) === 0 && (mode & 0o111) !== 0
    return sound ? found.path : null
  } catch { return null }
}

// An argument list and no shell. Its input is closed and its output is dropped. The exit code is not read.
const run = (program, args, options) => new Promise(resolve => {
  try {
    spawn(program, args, { ...options, stdio: "ignore", killSignal: "SIGKILL" }).on("error", () => resolve()).on("exit", () => resolve())
  } catch { resolve() }
})

// `trust` is for tests: the file-system seams of trust.js.
export function createQueueWake({ program, sessionId, mark, cwd, env, ms = COMMAND_MS, trust = {} }) {
  const ids = `${mark}.ids`
  const drop = () => { try { rmSync(mark, { force: true }) } catch { /* the mark stays, and no wake follows it */ } }
  return {
    stored: () => existsSync(mark),
    // The message ids that were pending at the newest wake of this session, also one of an earlier receiver.
    seen() {
      try {
        const found = JSON.parse(readFileSync(ids, "utf8"))
        return Array.isArray(found) ? found : []
      } catch { return [] }
    },
    // Starts the command and resolves when it has ended. Null when nothing was started: also in Plan Mode, or when the
    // session file at `transcript` does not give the mode. `pending` is what `seen` answers from now on.
    send(transcript, pending = []) {
      const path = THREAD_ID.test(sessionId) && sessionMode(transcript) === "default" ? trustedProgram(program, trust) : null
      if (path === null) return null
      try { writeFileSync(mark, "", { flag: "wx", mode: 0o600 }) } catch { return null }
      try { writeFileSync(ids, JSON.stringify(pending), { mode: 0o600 }) } catch {
        drop() // no command has run
        return null
      }
      return run(path, ["queue", "--thread", sessionId, "--message", QUEUE_WAKE_TEXT], { cwd, env, timeout: ms })
    },
    ran: drop,
  }
}
