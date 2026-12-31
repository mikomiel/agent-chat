// The process of a receiver. First its identity for the owner and lock checks: whether a pid is alive, and when it started. A
// pid says only which process holds the id now; the start time tells that process from an earlier one that held it. Then its
// start, for a package that has a native receiver too. Each package that runs a receiver ships a byte-identical copy as
// lib/process.js.
import { spawn, spawnSync } from "node:child_process"
import { readFileSync } from "node:fs"
import { nativeWorker } from "./worker-core.js"

const NATIVE_RECEIVER_ENV = "AGENT_CHAT_NATIVE_RECEIVER"
const PROBE_MS = 1_000 // less than half of the shortest `startMs` of a hook, so that Node can still start and join after it

export function ownerAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 1) return false
  try { process.kill(pid, 0); return true } catch (error) { return error?.code === "EPERM" }
}

// The start time of a process, in clock ticks since boot: field 22 of /proc/<pid>/stat.
// `comm`, field 2, can hold spaces and parentheses, so the fields are counted from the last ")".
// Null where /proc cannot be read (it does not exist off Linux); the check then goes by pid alone.
export function processStartTime(pid, read = path => readFileSync(path, "utf8")) {
  if (!Number.isInteger(pid) || pid <= 1) return null
  try {
    const stat = read(`/proc/${pid}/stat`)
    const field = stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19] // index 0 is field 3, so field 22 is 19
    return /^\d+$/.test(field) ? field : null
  } catch { return null }
}

// Starts one receiver: `<program> <command> <args>` of the package's native program, or `node <script> <args>`. It must outlive
// the hook that starts it and carry no session credential: it is detached, its stdio is ignored and `env` is its whole
// environment. The native receiver gets GOMAXPROCS=1 too: one processor is enough for a session, and keeps the Go runtime small.
//
// The native receiver is for Linux only: elsewhere it has no clock that counts a suspend, and would hand nothing over. The
// Node receiver then starts the native worker, as each package does.
// The native receiver is the native worker's program and does the worker's work itself (#350). It must first answer a
// probe with its name: `connectOrStart` holds the start lock here. After a good probe Node follows once, only when no
// process started: two receivers would join for one start. A Node receiver starts that same program as its worker: when
// that fails too, it turns chat off.
export function launchReceiver(command, script, args, { cwd, env }) {
  const launch = (file, argv, environment) => {
    const child = spawn(file, argv, { cwd, env: environment, detached: true, stdio: "ignore" })
    child.on("error", () => {})
    child.unref()
    return child.pid !== undefined
  }
  const program = process.platform !== "linux" || process.env[NATIVE_RECEIVER_ENV] === "0" ? null : nativeWorker()
  if (program !== null) {
    const single = { ...env, GOMAXPROCS: "1" }
    const probe = spawnSync(program, ["probe"], {
      cwd, env: single, stdio: ["ignore", "pipe", "ignore"], encoding: "utf8", timeout: PROBE_MS, killSignal: "SIGKILL",
    })
    if (probe.status === 0 && probe.stdout === "sessionyard-session\n") {
      try { if (launch(program, [command, ...args], single)) return } catch { /* no process started */ }
    }
  }
  launch(process.execPath, [script, ...args], env)
}
