import { describe, it } from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawn, spawnSync } from "node:child_process"
import { once } from "node:events"
import { closeSync, cpSync, existsSync, fstatSync, mkdirSync, mkdtempSync, openSync, readFileSync, readdirSync, realpathSync, renameSync, rmSync, statSync, truncateSync, unlinkSync, writeFileSync } from "node:fs"
import { machine, tmpdir } from "node:os"
import { basename, join } from "node:path"
import { fileURLToPath } from "node:url"
import { CHAT_PREFIX, MAX_OUTPUT_BYTES } from "../lib/channel.js"
import { paths } from "../lib/ipc.js"
import { renderReceiptNotice } from "../lib/notice.js"
import { builtProgram, copyPackage } from "../../shared/package-copy.mjs"
import { HOST_TOKEN, PEER, ROOM, SESSION, sha256, startServer, uuid } from "../../shared/scripted-server.mjs"

// Black-box conformance of a Claude Code receiver (#350): the real hook commands and a real receiver process, against a
// scripted HTTP server. e2e.test.js replaces the worker program, so it cannot test a receiver that has the worker inside; this
// suite sees only what a hook prints, what the server is asked, and which processes and files exist.
//
// Each session gets a copy of the package with one program in lib/native, as a release has it: AGENT_CHAT_TEST_SESSION=<program>
// or AGENT_CHAT_TEST_WORKER=<program>, and by default the program that this checkout has built. The hook selects the native
// receiver with TEST_SESSION, and otherwise the Node receiver with that program as its worker. RECEIVER is the only place that
// says where the receivers differ. The processes are found in /proc on Linux and with ps elsewhere, where the hook selects the
// Node receiver without a variable. A missing program or python3 is a failure, not a skip.
const LINUX = process.platform === "linux"
const PROGRAM = process.env.AGENT_CHAT_TEST_SESSION
const PACKED = PROGRAM ?? process.env.AGENT_CHAT_TEST_WORKER ?? builtProgram("claude-code")
const RECEIVER = PROGRAM
  ? { native: true, children: 0, orphanEnds: false, takesOver: true }
  : {
    native: false,
    children: 1, // the worker processes beside the receiver
    orphanEnds: true, // the worker outlives a killed receiver and ends its instance, before any other hook runs
    takesOver: false, // a kill that also takes the worker leaves the instance to its lease
  }

const PACKAGE = fileURLToPath(new URL("..", import.meta.url))
const PYTHON = execFileSync("python3", ["-c", "import sys; assert sys.version_info >= (3, 11), sys.version; print(sys.executable)"], { encoding: "utf8" }).trim()
const CONNECTION_KEY = `ack_${"k".repeat(43)}`
const LIMIT_MS = 15_000 // for anything that should happen soon
const EVENTS = { "session-start": "SessionStart", prompt: "UserPromptSubmit", tool: "PostToolUse", stop: "Stop", wait: "Stop", "session-end": "SessionEnd" }
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

// One session with its own state directory and server. `tag` is in the command line of its receiver and of its worker, so
// /proc shows exactly the processes of this session: the receiver is detached, so no handle of it exists here.
async function open(t, extra = {}) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acf-"))) // the package resolves its directory, and /tmp is a link on macOS
  const tag = basename(root)
  const session = `conformance-${tag}`
  const state = join(root, "s")
  const hooks = new Set()
  const outputs = []

  const commands = () => {
    // No path here has a space, so the words of ps are the arguments.
    if (!LINUX) return execFileSync("ps", ["-axww", "-o", "pid=,args="], { encoding: "utf8" }).trim().split("\n").map(line => line.trim().split(/\s+/))
    return readdirSync("/proc").filter(name => /^\d+$/.test(name)).flatMap(name => {
      try { return [[name, ...readFileSync(`/proc/${name}/cmdline`, "utf8").split("\0")]] } catch { return [] } // it ended meanwhile
    })
  }
  const processes = () => commands().filter(([, ...argv]) => argv.some(value => value.includes(tag)))
    .map(([pid, ...argv]) => ({ pid: Number(pid), receiver: argv.includes(session), native: argv[1] === "receiver" }))
  // No event reports the end of a process or the removal of a file here, so these two are polled.
  async function eventually(done, what, ms = LIMIT_MS) {
    for (const end = performance.now() + ms; !done(); await sleep(20)) if (performance.now() > end) assert.fail(`timed out waiting for ${what}`)
  }

  const server = await startServer("claude")
  t.after(async () => {
    for (const child of hooks) child.kill("SIGKILL")
    try {
      await eventually(() => {
        const left = processes()
        for (const { pid } of left) try { process.kill(pid, "SIGKILL") } catch (error) { if (error.code !== "ESRCH") throw error }
        return !left.length
      }, "the processes of this session to end")
    } finally {
      server.close()
      rmSync(root, { recursive: true, force: true })
    }
  })

  mkdirSync(state, { mode: 0o700 })
  const python = join(root, "python") // for the CLI only: no part of the package starts it, and it does not exist
  const own = join(root, "package") // in the directory of the session, so that `tag` is in the command line of its worker too
  const program = copyPackage("claude-code", own)
  cpSync(PACKED, program)
  const config = { chatEnabled: true, directory: state, serverOrigin: server.origin, hostToken: HOST_TOKEN, python, ...extra }
  const file = join(root, "chat.json")
  const configure = change => writeFileSync(file, JSON.stringify(Object.assign(config, change)), { mode: 0o600 })
  configure({})

  const f = {
    server, state, root, session, python, program, outputs, processes, configure, eventually,
    env: { AGENT_CHAT_CLAUDE_CONFIG: file, ...(!PROGRAM && LINUX ? { AGENT_CHAT_NATIVE_RECEIVER: "0" } : {}) },
    socket: paths(state, session).socket,
    records: () => readdirSync(state).filter(name => name.endsWith(".json")),
    // The one receiver of this session.
    receiver() {
      const found = processes().filter(({ receiver }) => receiver)
      assert.equal(found.length, 1, "one receiver runs")
      return found[0].pid
    },
    // Runs one hook command as Claude Code does. `context` and `message` are what it prints for the model and for the user.
    async hook(name, input = {}) {
      const child = spawn(process.execPath, [join(own, "scripts", "hook.js"), name], { env: f.env, stdio: ["pipe", "pipe", "pipe"] })
      hooks.add(child)
      const result = { stdout: "", stderr: "" }
      for (const stream of ["stdout", "stderr"]) child[stream].setEncoding("utf8").on("data", chunk => { result[stream] += chunk })
      child.stdin.on("error", () => {})
      child.stdin.end(JSON.stringify({ session_id: session, permission_mode: "default", hook_event_name: EVENTS[name], source: "startup", ...input }))
      const [exit] = await once(child, "close")
      hooks.delete(child)
      outputs.push(result.stdout, result.stderr)
      const output = result.stdout ? JSON.parse(result.stdout) : {}
      if (output.hookSpecificOutput) assert.equal(output.hookSpecificOutput.hookEventName, EVENTS[name])
      if (name !== "wait") assert.deepEqual([exit, result.stderr], [0, ""], `${name} never fails and never writes to stderr`)
      return { ...result, exit, context: output.hookSpecificOutput?.additionalContext, message: output.systemMessage }
    },
    async start() {
      const started = await f.hook("session-start")
      f.assertBinding(started, 0)
      return started
    },
    // The output announces the binding of the server's instance number `index`.
    assertBinding({ context }, index) {
      assert.match(context ?? "", /^Agent Chat is available to this session/)
      const { id, boot } = server.instances[index]
      assert.deepEqual(JSON.parse(context.split("\n").at(-1)), {
        python, instance_file: join(state, `${boot}.json`), room_id: ROOM, session_id: SESSION, instance_id: id,
        native_session_id: session, host: "synthetic-host", harness: "claude",
      })
    },
  }
  return f
}

const kill = (pids, signal = "SIGKILL") => { for (const pid of pids) process.kill(pid, signal) }
// The registrations and ends that the server accepted, each with the number of its instance.
const lifecycle = server => server.log.filter(({ op, code }) => ["register", "end"].includes(op) && code === null)
  .map(({ op, boot }) => `${op} ${server.instances.findIndex(instance => instance.boot === boot)}`)
const conflicts = server => server.of("register").filter(({ code }) => code === "BINDING_CONFLICT")
const notice = n => new RegExp(`"history_after":"${1000 + n}"`)

describe(`claude receiver conformance: ${PROGRAM ?? `node and ${PACKED}`}`, { concurrency: 4, skip: PROGRAM && !LINUX && "the native receiver is for Linux only" }, () => {
  // The longest case goes first, so that it does not extend the run.
  it("an operation that does not return is given up after 22 seconds", { timeout: 60_000 }, async t => {
    if (RECEIVER.native) {
      const f = await open(t)
      // A script in place of the program starts it through hold-calls.py, which can block a file system call of it.
      const now = join(f.root, "hold-now")
      const program = join(f.root, "program")
      renameSync(f.program, program)
      writeFileSync(f.program, `#!/bin/sh
[ "$1" = probe ] && exec '${program}' probe
HOLD_NOW='${now}' HOLD_ARGV="[\\"${program}\\",\\"$1\\",\\"$2\\",\\"$3\\"]" exec '${PYTHON}' -IB '${join(PACKAGE, "test", "hold-calls.py")}'
`, { mode: 0o755 })
      await f.start()
      f.receiver()
      writeFileSync(now, "")
      const began = performance.now()
      assert.equal((await f.hook("prompt")).stdout, "", "the hook leaves by its own limit")
      await f.server.until(() => f.server.of("end").length === 1, "the last end", 40_000)
      const ended = f.server.of("end")[0].at - began
      assert.ok(ended >= 22_000 && ended < 24_000, `the end comes at 22 s (${ended} ms)`)
      await f.eventually(() => !f.processes().length, "the exit")
      assert.ok(performance.now() - began < 26_000, "the exit comes 25 s after the start of the operation at the latest")
      assert.deepEqual([existsSync(f.socket), f.records().length], [true, 1], "it touched no file")
      rmSync(now)
      f.assertBinding(await f.hook("prompt"), 1)
      assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "end 0", "register 1"], "the second end is the takeover")
      return
    }
    const f = await open(t)
    await f.start()
    const receiver = f.receiver()
    kill(f.processes().filter(({ pid }) => pid !== receiver).map(({ pid }) => pid), "SIGSTOP")
    const began = performance.now()
    assert.equal((await f.hook("prompt")).stdout, "", "the hook leaves by its own limit")
    await f.server.until(() => f.server.of("register").length === 2, "the next registration", 40_000)
    const [, next] = f.server.of("register")
    assert.ok(next.at - began >= 22_000 && next.at - began < 32_000, `22 s, then the first back-off of 2.5 to 5 s (${next.at - began} ms)`)
    // Today: the receiver stays and rejoins with a new boot identifier. The stopped worker has not ended the first instance.
    assert.equal(f.receiver(), receiver)
    assert.equal(next.code, "BINDING_CONFLICT")
    assert.notEqual(next.boot, f.server.instances[0].boot)
  })

  it("a session joins, shows its binding once and ends", { timeout: 60_000 }, async t => {
    const f = await open(t)
    const started = await f.start()
    assert.equal(started.message, `Agent Chat: joined as ${SESSION} in room ${ROOM}.`)
    const [instance] = f.server.instances
    assert.equal(instance.native, f.session)
    assert.deepEqual(f.server.of("heartbeat").map(({ sent }) => sent), [{ native_state: "unknown", stopped: true, plan_mode: false }], "no turn yet")
    const record = openSync(join(f.state, `${instance.boot}.json`))
    assert.equal(fstatSync(record).mode & 0o777, 0o600)
    assert.equal(sha256(JSON.parse(readFileSync(record, "utf8")).token), instance.hash)
    closeSync(record)
    assert.equal(f.processes().length, 1 + RECEIVER.children)

    assert.equal((await f.hook("prompt")).stdout, "")
    assert.deepEqual(f.server.of("heartbeat").at(-1).sent, { native_state: "busy", stopped: false, plan_mode: false })

    assert.equal((await f.hook("session-end")).stdout, "")
    await f.server.until(() => f.server.of("end").length === 1, "the end")
    await f.eventually(() => !f.processes().length, "every process to exit")
    assert.deepEqual([f.records(), existsSync(f.socket)], [[], false])
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0"])
  })

  it("a prompt and a tool event deliver what is pending, and settle it as handed", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    for (const [n, name] of [[1, "prompt"], [2, "tool"]]) {
      f.server.queue(n)
      const { context } = await f.hook(name)
      assert.ok(context?.startsWith(CHAT_PREFIX), `${name} carries the notice alone`)
      assert.match(context, notice(n))
      assert.equal(context.includes("synthetic body"), false, "no body without noticeBodies")
      await f.server.until(() => f.server.of("settle").length === n, "the settlement")
      assert.deepEqual(f.server.of("claim").at(-1).sent, { messages: [uuid(100 + n)] })
      assert.deepEqual(f.server.of("settle").at(-1).sent, { outcome: "handed", reason: null })
    }
    assert.equal((await f.hook("tool")).stdout, "")
  })

  it("an idle session is woken with exit code 2 and the notice on stderr", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    await f.hook("prompt")
    await f.hook("stop")
    assert.deepEqual(f.server.of("heartbeat").at(-1).sent, { native_state: "idle", stopped: false, plan_mode: false })
    f.server.queue(1)
    const woken = await f.hook("wait")
    assert.deepEqual([woken.exit, woken.stdout], [2, ""])
    assert.ok(woken.stderr.startsWith(CHAT_PREFIX))
    assert.match(woken.stderr, notice(1))
    await f.server.until(() => f.server.of("heartbeat").at(-1).sent.native_state === "busy", "the report that a turn runs")
    assert.deepEqual(f.server.of("settle").map(({ sent }) => sent), [{ outcome: "handed", reason: null }])
  })

  it("a batch that is muted after its claim is not shown, and is offered again", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    f.server.queue(1)
    f.server.muteOnClaim = true
    assert.equal((await f.hook("prompt")).stdout, "")
    assert.deepEqual(f.server.of("settle").map(({ sent }) => sent), [{ outcome: "deferred", reason: "muted" }])
    f.server.muted = f.server.muteOnClaim = false
    assert.match((await f.hook("prompt")).context, notice(1))
  })

  it("nothing is asked for or claimed in Plan Mode, in a turn or while idle", { timeout: 60_000 }, async t => {
    const f = await open(t, { idleWakeHoldSeconds: 1 }) // the hold is then its 10-second minimum, and the receiver polls each 2 s
    await f.start()
    f.server.queue(1)
    assert.equal((await f.hook("prompt", { permission_mode: "plan" })).stdout, "")
    assert.equal(f.server.of("heartbeat").at(-1).sent.plan_mode, true)
    await f.hook("stop", { permission_mode: "plan" })
    const waited = await f.hook("wait", { permission_mode: "plan" })
    assert.deepEqual([waited.exit, waited.stdout, waited.stderr], [0, "", ""])
    assert.deepEqual([f.server.of("pending"), f.server.of("claim")], [[], []])
    assert.match((await f.hook("prompt")).context, notice(1), "the message waited")
    assert.equal(f.server.of("heartbeat").at(-1).sent.plan_mode, false)
  })

  it("a sender receipt is shown in a turn, and marked once the hook has written it", { timeout: 60_000 }, async t => {
    const f = await open(t)
    f.server.receipts = [{ id: uuid(301), message_id: uuid(302), state: "handed", recipient_session_id: PEER, recipient_harness: "codex", recipient_host: "synthetic-host", created_at: "2026-01-01T00:00:01+00:00" }]
    const expected = renderReceiptNotice(f.server.receipts, MAX_OUTPUT_BYTES).text
    await f.start()
    let shown = {}
    // The feed is read at most every 5 s, after a hook, and the notice goes to a later one: only more hooks bring it.
    for (const end = performance.now() + LIMIT_MS; !shown.stdout && performance.now() < end; await sleep(500)) {
      assert.deepEqual(f.server.of("receipts_delivered"), [], "no mark before the notice")
      shown = await f.hook("tool")
    }
    assert.equal(shown.context, expected)
    await f.server.until(() => f.server.of("receipts_delivered").length === 1, "the mark")
    assert.deepEqual(f.server.of("receipts_delivered")[0].sent, { receipts: [uuid(301)] })
    assert.equal((await f.hook("tool")).stdout, "")
  })

  it("a refused host token turns chat off, and the user is told once", { timeout: 60_000 }, async t => {
    const f = await open(t, { hostToken: "c".repeat(64) })
    const started = await f.hook("session-start")
    assert.equal(started.message, "Agent Chat stopped (join:CHAT_WORKER_REFUSED:UNAUTHENTICATED); the Claude Code session is unchanged.")
    assert.equal(started.context, undefined)
    assert.equal((await f.hook("prompt")).stdout, "")
    await f.eventually(() => !f.records().length, "the record of the refused join to go")
    assert.deepEqual(f.server.log.map(({ op, code }) => [op, code]), [["register", "UNAUTHENTICATED"]])
  })

  it("an instance that ended on the server is replaced under a new boot identifier", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    const receiver = f.receiver()
    f.server.expire()
    assert.equal((await f.hook("prompt")).stdout, "")
    assert.equal(f.server.of("heartbeat").at(-1).code, "STALE_INSTANCE")
    await f.server.until(() => f.server.instances.length === 2 && f.server.of("heartbeat").at(-1).code === null, "the rejoin")
    f.assertBinding(await f.hook("prompt"), 1)
    assert.equal(f.receiver(), receiver)
    assert.deepEqual(f.records(), [`${f.server.instances[1].boot}.json`])
  })

  it("a changed config ends the instance, and the same hook joins with the new one", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    const receiver = f.receiver()
    f.configure({ noticeBodies: true })
    f.assertBinding(await f.hook("prompt"), 1)
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
    assert.deepEqual(conflicts(f.server), [])
    await f.eventually(() => f.processes().length === 1 + RECEIVER.children, "the old receiver to exit")
    assert.notEqual(f.receiver(), receiver)
    f.server.queue(1)
    assert.match((await f.hook("prompt")).context, /synthetic body/, "the new config applies")
  })

  it("after a kill of the receiver, the next prompt joins in the same turn", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    kill([f.receiver()])
    await f.eventually(() => !f.processes().length, "every process to go")
    assert.deepEqual(lifecycle(f.server), RECEIVER.orphanEnds ? ["register 0", "end 0"] : ["register 0"])
    f.assertBinding(await f.hook("prompt"), 1)
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
    assert.deepEqual(conflicts(f.server), [])
    assert.deepEqual(f.records(), [`${f.server.instances[1].boot}.json`])
  })

  it("after a kill of every process, the next prompt finds the old instance", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    // The worker goes first, or it would end the instance; the receiver has no time to act on that.
    kill(f.processes().sort((a, b) => a.receiver - b.receiver).map(({ pid }) => pid))
    await f.eventually(() => !f.processes().length, "every process to go")
    const prompt = await f.hook("prompt")
    if (RECEIVER.takesOver) {
      f.assertBinding(prompt, 1)
      assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
      assert.deepEqual(conflicts(f.server), [])
      return
    }
    // Today: nobody ends the old instance, so the session has no chat until the lease is over.
    assert.equal(prompt.stdout, "")
    assert.equal(conflicts(f.server).length, 1)
    f.server.expire()
    await f.server.until(() => f.server.instances.length === 2, "the next try")
    assert.equal(f.server.instances[1].boot, conflicts(f.server)[0].boot, "a refused join keeps its boot identifier")
    assert.deepEqual(lifecycle(f.server), ["register 0", "register 1"], "no end was sent")
  })

  it("a second receiver never ends the instance of a live one whose socket path is gone", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    const first = f.receiver()
    unlinkSync(f.socket)
    assert.equal((await f.hook("prompt")).stdout, "")
    await f.server.until(() => conflicts(f.server).length === 2, "a second refused join, after the back-off")
    assert.deepEqual(lifecycle(f.server), ["register 0"])
    assert.equal(f.server.instances[0].live, true)
    const receivers = f.processes().filter(({ receiver }) => receiver).map(({ pid }) => pid)
    assert.equal(receivers.length, 2)
    assert.ok(receivers.includes(first), "the first receiver lives")
  })

  it("SIGTERM, SIGINT and SIGHUP end the instance, and the next prompt joins again", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    for (const [index, signal] of ["SIGTERM", "SIGINT", "SIGHUP"].entries()) {
      kill([f.receiver()], signal)
      await f.server.until(() => f.server.of("end").length === index + 1, `the end after ${signal}`)
      await f.eventually(() => !f.processes().length, `every process to exit after ${signal}`)
      f.assertBinding(await f.hook("prompt"), index + 1)
    }
    assert.deepEqual(conflicts(f.server), [])
  })

  it("no token or connection key is in an argument, an environment, an output or another file", { timeout: 60_000, skip: !LINUX && "only /proc shows the environment of another process" }, async t => {
    const f = await open(t, { noticeBodies: true })
    f.env.AGENT_CHAT_CONNECTION_KEY = CONNECTION_KEY
    const seen = new Map()
    const read = (path, optional) => {
      try { seen.set(path, readFileSync(path, "utf8")) } catch (error) { if (!optional || !["EACCES", "EPERM"].includes(error.code)) throw error }
    }
    const look = () => {
      const running = f.processes()
      assert.equal(running.length, 1 + RECEIVER.children)
      for (const { pid } of running) {
        read(`/proc/${pid}/cmdline`)
        read(`/proc/${pid}/environ`, true) // a program that forbids core dumps can hide it from its own user
      }
      // The config holds the host token and the record holds the instance token: those two are where they belong.
      for (const name of readdirSync(f.state)) if (!f.records().includes(name) && !statSync(join(f.state, name)).isSocket()) read(join(f.state, name))
      assert.deepEqual(readdirSync(f.root).sort(), ["chat.json", "package", "s"])
    }
    await f.start()
    look()
    f.server.queue(1, `reflected ${HOST_TOKEN} and ${f.server.instances[0].token}`)
    assert.match((await f.hook("prompt")).context, /reflected \[REDACTED\] and \[REDACTED\]/)
    kill([f.receiver()])
    await f.eventually(() => !f.processes().length, "every process to go")
    f.assertBinding(await f.hook("prompt"), 1)
    look()
    f.outputs.forEach((text, index) => seen.set(`output ${index}`, text))
    assert.ok(seen.size > 6)
    const secrets = [HOST_TOKEN, CONNECTION_KEY, ...f.server.instances.map(({ token }) => token)]
    assert.ok(secrets.length === 4 && secrets.every(Boolean))
    for (const [where, text] of seen) for (const secret of secrets) assert.equal(text.includes(secret), false, `a secret is in ${where}`)
    assert.deepEqual(f.server.instances.map(({ digest }) => digest), [sha256(CONNECTION_KEY), sha256(CONNECTION_KEY)], "the server gets the digest")
  })

  // A package that has the program can meet a receiver of the other kind: after an upgrade, or after the variable changed.
  const KINDS = { native: {}, Node: { AGENT_CHAT_NATIVE_RECEIVER: "0" } }
  const select = (f, kind) => { delete f.env.AGENT_CHAT_NATIVE_RECEIVER; Object.assign(f.env, KINDS[kind]) }
  const kind = f => (f.processes().find(({ receiver }) => receiver).native ? "native" : "Node")
  if (PROGRAM) for (const [first, second] of [["Node", "native"], ["native", "Node"]]) {
    it(`a hook that selects the ${second} receiver keeps a running ${first} one, until the setup changes`, { timeout: 60_000 }, async t => {
      const f = await open(t)
      select(f, first)
      await f.start()
      const running = f.receiver()
      assert.equal(kind(f), first)
      select(f, second)
      f.server.queue(1)
      assert.match((await f.hook("prompt")).context, notice(1))
      await f.hook("stop")
      f.server.queue(2)
      assert.match((await f.hook("wait")).stderr, notice(2))
      assert.ok((await f.hook("session-start", { source: "resume" })).context)
      assert.equal(f.receiver(), running)
      assert.deepEqual(lifecycle(f.server), ["register 0"])

      f.configure({ noticeBodies: true })
      f.assertBinding(await f.hook("prompt"), 1)
      await f.eventually(() => f.processes().length === (second === "Node" ? 2 : 1), "the old receiver to exit")
      assert.equal(kind(f), second)
      assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
      assert.deepEqual(conflicts(f.server), [])
    })
  }

  // No good probe, although the file has the right name: the Node receiver starts, and tries the same file as its worker. That
  // fails too, so chat is off for the session with one message, and the harness goes on.
  if (PROGRAM) for (const [name, install] of [
    ["gives another answer", f => writeFileSync(f.program, "#!/bin/sh\necho something-else\n")],
    ["answers and exits with an error", f => writeFileSync(f.program, "#!/bin/sh\necho agent-chat-session\nexit 1\n")],
    ["is damaged", f => truncateSync(f.program, 100_000)],
    ["is for another architecture", f => {
      const content = readFileSync(f.program)
      content.writeUInt16LE(machine() === "aarch64" ? 62 : 183, 18)
      writeFileSync(f.program, content)
    }],
    ["cannot forbid its core dumps", f => {
      const program = join(f.root, "program")
      renameSync(f.program, program)
      writeFileSync(f.program, `#!/bin/sh\nexec '${PYTHON}' -IB '${join(PACKAGE, "test", "refuse-undumpable.py")}' '${program}' "$@"\n`, { mode: 0o755 })
      const probe = spawnSync(f.program, ["probe"], { encoding: "utf8" })
      assert.deepEqual([probe.status, probe.stdout, probe.stderr], [1, "", ""], "the program itself fails its probe")
    }],
  ]) {
    it(`chat is off with one message when the program ${name}`, { timeout: 60_000 }, async t => {
      const f = await open(t)
      install(f)
      const { message, context } = await f.hook("prompt")
      assert.match(message, /^Agent Chat stopped \(join:CHAT_[A-Z_]+\); the Claude Code session is unchanged\.$/)
      assert.equal(context, undefined)
      assert.equal(kind(f), "Node")
      assert.equal(f.processes().length, 1, "one receiver, no worker and no probe")
      assert.equal((await f.hook("prompt")).stdout, "", "the message comes once")
      assert.deepEqual(f.server.log, [])
    })
  }

  // The receiver selects its worker without a probe, so a slow answer to the probe costs the native receiver only.
  if (PROGRAM) it("a prompt joins with the Node receiver when the program does not answer its probe", { timeout: 60_000 }, async t => {
    const f = await open(t)
    const program = join(f.root, "program")
    renameSync(f.program, program)
    writeFileSync(f.program, `#!/bin/sh\n[ "$1" = probe ] && exec sleep 60\nexec '${program}' "$@"\n`, { mode: 0o755 })
    f.assertBinding(await f.hook("prompt"), 0)
    assert.equal(kind(f), "Node")
    assert.equal(f.processes().length, 2, "one receiver, one worker, and no probe")
    assert.deepEqual(lifecycle(f.server), ["register 0"])
  })

  it("without a program for this system chat is off with one message that says why", { timeout: 60_000 }, async t => {
    const f = await open(t)
    rmSync(f.program)
    const { message, context } = await f.hook("session-start")
    assert.equal(message, "Agent Chat stopped (join:CHAT_WORKER_UNAVAILABLE, lib/native has no usable agent-chat-session program for this system); the Claude Code session is unchanged.")
    assert.equal(context, undefined)
    assert.equal((await f.hook("prompt")).stdout, "")
    assert.equal(f.processes().length, 1, "the receiver, and no worker")
    assert.deepEqual(f.server.log, [])
  })

  if (PROGRAM) it("the native receiver joins at once after a killed Node receiver, whose worker ends the instance", { timeout: 60_000 }, async t => {
    const f = await open(t)
    select(f, "Node")
    await f.start()
    kill([f.receiver()])
    await f.eventually(() => !f.processes().length, "every process to go")
    select(f, "native")
    f.assertBinding(await f.hook("prompt"), 1)
    assert.equal(kind(f), "native")
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
    assert.deepEqual(conflicts(f.server), [])
  })

  if (PROGRAM) it("the Node receiver waits for the lease after a killed native one, and the pointer does no harm later", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.start()
    kill([f.receiver()])
    await f.eventually(() => !f.processes().length, "the process to go")
    select(f, "Node")
    assert.equal((await f.hook("prompt")).stdout, "")
    assert.equal(kind(f), "Node")
    assert.equal(conflicts(f.server).length, 1)
    f.server.expire()
    await f.server.until(() => f.server.instances.length === 2, "the next try")
    assert.deepEqual(lifecycle(f.server), ["register 0", "register 1"])

    // The pointer of the killed process still names the first instance.
    select(f, "native")
    f.configure({ noticeBodies: true })
    f.assertBinding(await f.hook("prompt"), 2)
    await f.eventually(() => f.processes().length === 1, "the Node receiver to exit")
    assert.equal(kind(f), "native")
    assert.deepEqual(lifecycle(f.server).filter(entry => entry !== "end 0"), ["register 0", "register 1", "end 1", "register 2"])
  })
})
