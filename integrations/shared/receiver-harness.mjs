// The parts of the black-box receiver suites that no package owns: a directory, a server and the processes of one session,
// and what the suites read in the server's log. Each suite keeps its hooks, its cases and the differences of its receivers.
import assert from "node:assert/strict"
import { execFileSync, spawn } from "node:child_process"
import { once } from "node:events"
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { basename, join } from "node:path"
import { HOST_TOKEN, startServer } from "./scripted-server.mjs"

export const PYTHON = execFileSync("python3", ["-c", "import sys; assert sys.version_info >= (3, 11), sys.version; print(sys.executable)"], { encoding: "utf8" }).trim()
export const LIMIT_MS = 15_000 // for anything that should happen soon
export const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

// No event reports the end of a process or the removal of a file here, so these two are polled.
export async function eventually(done, what, ms = LIMIT_MS) {
  for (const end = performance.now() + ms; !done(); await sleep(20)) if (performance.now() > end) assert.fail(`timed out waiting for ${what}`)
}

// Each process with `tag` in an argument, as [pid, ...argv]: the receivers are detached, so no handle of them exists here.
function tagged(tag) {
  // No path here has a space, so the words of ps are the arguments.
  const all = process.platform !== "linux"
    ? execFileSync("ps", ["-axww", "-o", "pid=,args="], { encoding: "utf8" }).trim().split("\n").map(line => line.trim().split(/\s+/))
    : readdirSync("/proc").filter(name => /^\d+$/.test(name)).flatMap(name => {
      try { return [[name, ...readFileSync(`/proc/${name}/cmdline`, "utf8").split("\0")]] } catch { return [] } // it ended meanwhile
    })
  return all.filter(([, ...argv]) => argv.some(value => value.includes(tag))).map(([pid, ...argv]) => [Number(pid), ...argv])
}

// One session: its own directory, private state directory, server and config file. `tag` is the name of the directory, so it
// is in the command line of each process that is started from it. The end of the test kills `children` and each tagged process.
export async function sandbox(t, prefix, harness, extra) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), prefix))) // a package resolves its directory, and /tmp is a link on macOS
  const tag = basename(root)
  const children = new Set()
  const commands = () => tagged(tag)
  const server = await startServer(harness)
  t.after(async () => {
    for (const child of children) child.kill("SIGKILL")
    try {
      await eventually(() => {
        const left = commands()
        for (const [pid] of left) try { process.kill(pid, "SIGKILL") } catch (error) { if (error.code !== "ESRCH") throw error }
        return !left.length
      }, "the processes of this session to end")
    } finally {
      server.close()
      rmSync(root, { recursive: true, force: true })
    }
  })
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  // `python` is for the CLI only: no part of a package starts it, and it does not exist.
  const config = { chatEnabled: true, directory: state, serverOrigin: server.origin, hostToken: HOST_TOKEN, python: join(root, "python"), ...extra }
  const file = join(root, "chat.json")
  const configure = change => writeFileSync(file, JSON.stringify(Object.assign(config, change)), { mode: 0o600 })
  configure({})
  return { root, tag, state, server, config, file, configure, children, commands }
}

// Runs one command with `input` on its stdin, until it ends.
export async function run(children, command, args, { env, input = "" }) {
  const child = spawn(command, args, { env, stdio: ["pipe", "pipe", "pipe"] })
  children.add(child)
  const result = { stdout: "", stderr: "" }
  for (const stream of ["stdout", "stderr"]) child[stream].setEncoding("utf8").on("data", chunk => { result[stream] += chunk })
  child.stdin.on("error", () => {})
  child.stdin.end(input)
  const [exit] = await once(child, "close")
  children.delete(child)
  return { ...result, exit }
}

export const kill = (pids, signal = "SIGKILL") => { for (const pid of pids) process.kill(pid, signal) }
// The registrations and ends that the server accepted, each with the number of its instance.
export const lifecycle = server => server.log.filter(({ op, code }) => ["register", "end"].includes(op) && code === null)
  .map(({ op, boot }) => `${op} ${server.instances.findIndex(instance => instance.boot === boot)}`)
export const conflicts = server => server.of("register").filter(({ code }) => code === "BINDING_CONFLICT")
export const notice = n => new RegExp(`"history_after":"${1000 + n}"`)
