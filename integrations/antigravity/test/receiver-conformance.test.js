import { describe, it } from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { once } from "node:events"
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import { armText, CHAT_PREFIX } from "../lib/channel.js"
import { paths } from "../lib/ipc.js"
import { builtProgram, copyPackage } from "../../shared/package-copy.mjs"
import { HOST_TOKEN, PEER, ROOM, SESSION, sha256, uuid } from "../../shared/scripted-server.mjs"
import { conflicts, eventually, kill, lifecycle, notice, PYTHON, sandbox, sleep } from "../../shared/receiver-harness.mjs"

// Black-box conformance of an Antigravity receiver (#350): the real hook commands, a real receiver process and the real idle
// waiter, against a scripted HTTP server. e2e.test.js replaces the worker program, so it cannot test a receiver that has the
// worker inside; this suite sees only what a hook and a waiter print, what the server is asked, and which processes and files
// exist. Some cases wait for the receiver's own 30-second check, so the cases run side by side.
//
// Each session gets a copy of the package with one program in lib/native, as a release has it: AGENT_CHAT_TEST_SESSION=<program>
// or AGENT_CHAT_TEST_WORKER=<program>, and by default the program that this checkout has built. The hook selects the native
// receiver with TEST_SESSION, and otherwise the Node receiver with that program as its worker. Off Linux it selects the Node
// receiver without a variable. A missing program or python3 is a failure, not a skip.
const LINUX = process.platform === "linux"
const PROGRAM = process.env.AGENT_CHAT_TEST_SESSION
const PACKED = PROGRAM ?? process.env.AGENT_CHAT_TEST_WORKER ?? builtProgram("antigravity")
// The command that each receiver asks the model to run.
const WAITER = {
  native: /^'[^']+\/sessionyard-session' idle '[^']+\/[0-9a-f]{12}\.sock'$/,
  node: /^node '[^']+\/wait\.js' '[0-9a-f]{12}'$/,
}
// The only place that says where the receivers may differ.
const RECEIVER = PROGRAM
  ? {
    children: 0, // the worker processes beside the receiver
    orphanEnds: false, // who sends `end` after a kill: the takeover of the next receiver
    takesOver: true,
    blockedOperation: "exits", // what follows an operation that does not return
    waiter: WAITER.native,
  }
  : {
    children: 1,
    orphanEnds: true, // the worker outlives a killed receiver and ends its instance, before any other hook runs
    takesOver: false, // a kill that also takes the worker leaves the instance to its lease
    blockedOperation: "rejoins",
    waiter: WAITER.node,
  }

const PACKAGE = fileURLToPath(new URL("..", import.meta.url))
const CONNECTION_KEY = `ack_${"k".repeat(43)}`
const CHECK_MS = 45_000 // for what the receiver does at its 30-second check
const WOKEN = "SessionYard: a message is waiting. The native adapter adds it to this turn. If this turn shows no SessionYard message, end your turn.\n"
// A stand-in for the Antigravity process: it runs the hooks as its children, so it is the owner that the receiver watches.
const OWNER = `
const { spawn } = require("node:child_process")
process.on("disconnect", () => process.exit())
process.on("message", ({ id, script, name, env, input }) => {
  const child = spawn(process.execPath, [script, name], { env })
  const result = { id, stdout: "", stderr: "" }
  for (const stream of ["stdout", "stderr"]) child[stream].setEncoding("utf8").on("data", chunk => { result[stream] += chunk })
  child.stdin.on("error", () => {})
  child.stdin.end(input)
  child.on("close", exit => process.send({ ...result, exit }))
})
`

// One Antigravity conversation of the package, with its first owner process.
async function open(t, extra = {}) {
  const { root, tag, state, server, config, configure, file, children, commands } = await sandbox(t, "acg-", "antigravity", extra)
  const session = `conformance-${tag}`
  const own = join(root, "package") // in the directory of the session, so that `tag` is in the command line of its worker too
  const program = copyPackage("antigravity", own)
  cpSync(PACKED, program)
  mkdirSync(join(root, "t"), { mode: 0o700 }) // the temp directory of the session, where the waiter and its socket are

  // The waiters are processes of the session too, but no part of the receiver.
  const processes = () => commands()
    .filter(([, ...argv]) => !argv.some(value => value.endsWith("/wait.js")) && argv[1] !== "idle")
    .map(([pid, ...argv]) => ({ pid, receiver: argv.includes(session), native: argv[1] === "antigravity-receiver" }))
  let calls = 0

  function owner() {
    const child = spawn(process.execPath, ["-e", OWNER], { stdio: ["ignore", "ignore", "inherit", "ipc"] })
    children.add(child)
    return child
  }
  const first = owner()

  const f = {
    server, state, root, session, python: config.python, program, configure, processes, owner, first,
    env: { AGENT_CHAT_ANTIGRAVITY_CONFIG: file, TMPDIR: join(root, "t"), ...(!PROGRAM && LINUX ? { AGENT_CHAT_NATIVE_RECEIVER: "0" } : {}) },
    socket: paths(state, session).socket,
    records: () => readdirSync(state).filter(name => name.endsWith(".json") && name !== "wake.json"),
    latches: () => readdirSync(state).filter(name => name.endsWith(".off")),
    // The one receiver of this conversation.
    receiver() {
      const found = processes().filter(({ receiver }) => receiver)
      assert.equal(found.length, 1, "one receiver runs")
      return found[0].pid
    },
    gone: (ms) => eventually(() => !processes().length, "every process of the receiver to exit", ms),
    // Runs one hook command of hooks.json as a child of `by`. `output` is its JSON object, `context` the injected text.
    async hook(name, input, { by = first, env = {} } = {}) {
      const id = ++calls
      const answered = new Promise(resolve => {
        const on = message => {
          if (message.id !== id) return
          by.off("message", on)
          resolve(message)
        }
        by.on("message", on)
      })
      by.send({ id, name, script: join(own, "scripts", "hook.js"), env: { ...f.env, ...env }, input: JSON.stringify({ conversationId: session, rootConversationId: session, ...input }) })
      const { exit, stdout, stderr } = await answered
      assert.deepEqual([exit, stderr], [0, ""], `${name} never fails and never writes to stderr`)
      const output = JSON.parse(stdout)
      return { output, context: output.injectSteps?.[0].systemMessage.systemMessage }
    },
    turn: (text = "go on", options) => f.hook("turn", { lastUserInput: text }, options),
    stop: (reason = "NO_TOOL_CALL", options) => f.hook("stop", { terminationReason: reason }, options),
    // Instance number `index` has reported its state. A turn's report can come after its hook has left.
    async joined(index, state = "busy") {
      await server.until(() => server.of("heartbeat").some(({ boot, code, sent }) => boot === server.instances[index]?.boot && code === null && sent.native_state === state), `the report of instance ${index}`)
    },
    // The first turn starts the receiver and shows the binding.
    async join() {
      f.assertBinding(await f.turn(), 0)
      await f.joined(0)
    },
    // The injected text announces the binding of the server's instance number `index`.
    assertBinding({ context }, index) {
      assert.match(context ?? "", /^SessionYard is available to this session/)
      const { id, boot } = server.instances[index]
      assert.deepEqual(JSON.parse(context.split("\n").at(-1)), {
        python: config.python, instance_file: join(state, `${boot}.json`), room_id: ROOM, session_id: SESSION, instance_id: id,
        native_session_id: session, host: "synthetic-host", harness: "antigravity",
      })
    },
    // Ends a turn and returns the command that the receiver asks the model to run.
    async armed(waiter = RECEIVER.waiter) {
      const { output } = await f.stop()
      assert.equal(output.decision, "continue", "a waiter is asked for")
      const command = /CommandLine exactly `([^`]+)`/.exec(output.reason)[1]
      assert.equal(output.reason, armText(command))
      assert.match(command, waiter)
      return command
    },
    // Runs that command as text. `done` resolves with what it printed when it has ended.
    waiter(command) {
      const child = spawn("/bin/sh", ["-c", `exec ${command}`], { env: { PATH: dirname(process.execPath) }, stdio: ["ignore", "pipe", "pipe"] })
      children.add(child)
      let printed = ""
      for (const stream of [child.stdout, child.stderr]) stream.setEncoding("utf8").on("data", chunk => { printed += chunk })
      const done = once(child, "close", { signal: AbortSignal.timeout(CHECK_MS) }).then(([exit]) => [exit, printed])
      done.catch(() => {}) // a case need not wait for each waiter
      return { done, running: () => child.exitCode === null && child.signalCode === null && printed === "" }
    },
    // The receiver reads what is pending while idle only for a connected waiter, every 2 seconds.
    async polled(times) {
      const wanted = server.of("pending").length + times
      await server.until(() => server.of("pending").length >= wanted, "the receiver to read for a waiter")
    },
    // A turn delivers message `n` and settles it.
    async delivers(n) {
      const settled = server.of("settle").length
      const { context } = await f.turn()
      assert.match(context ?? "", notice(n))
      await server.until(() => server.of("settle").length === settled + 1, "the settlement")
      assert.deepEqual(server.of("settle").at(-1).sent, { outcome: "handed", reason: null })
    },
    reported: () => server.of("heartbeat").at(-1).sent,
  }
  return f
}

const ended = async child => {
  const exit = once(child, "exit")
  child.kill("SIGKILL")
  await exit
}

describe(`antigravity receiver conformance: ${PROGRAM ?? `node and ${PACKED}`}`, { concurrency: 6, skip: PROGRAM && !LINUX && "the native receiver is for Linux only" }, () => {
  // The long cases go first, so that they do not extend the run.
  it("the owner watch follows a conversation into a new process, and ends the receiver when that one is gone", { timeout: 150_000 }, async t => {
    const f = await open(t)
    await f.join()
    const receiver = f.receiver()
    await ended(f.first)
    const next = f.owner()
    assert.deepEqual((await f.turn("go on", { by: next })).output, {})
    // The watch is on the new process now, so the stop of a third one changes nothing.
    const reports = f.server.of("heartbeat").length
    assert.deepEqual((await f.stop("ERROR", { by: f.owner() })).output, {})
    assert.equal(f.server.of("heartbeat").length, reports)
    // So does a turn: its process ends before the first check of the owner.
    const passing = f.owner()
    assert.deepEqual((await f.turn("go on", { by: passing })).output, {})
    await ended(passing)
    // The heartbeat of each 30 seconds comes after the first check of the owner.
    const beats = f.server.of("heartbeat").length
    await f.server.until(() => f.server.of("heartbeat").length > beats, "the periodic heartbeat", CHECK_MS)
    assert.equal(f.receiver(), receiver)
    assert.deepEqual(lifecycle(f.server), ["register 0"])
    await ended(next)
    await f.server.until(() => f.server.of("end").length === 1, "the end", CHECK_MS)
    await f.gone()
    assert.deepEqual([f.records(), existsSync(f.socket), f.latches()], [[], false, []])
  })

  it("a refused join latches chat off for the Antigravity process, across the end of the receiver", { timeout: 120_000, skip: !LINUX && "only Linux writes a latch record" }, async t => {
    const f = await open(t, { hostToken: "c".repeat(64) })
    assert.deepEqual((await f.turn()).output, {})
    assert.deepEqual(f.server.log.map(({ op, code }) => [op, code]), [["register", "UNAUTHENTICATED"]])
    await f.gone(CHECK_MS)
    const [marker] = f.latches()
    assert.match(marker, new RegExp(`^antigravity-[0-9a-f]{16}-${f.first.pid}-\\d+-[0-9a-f]{16}\\.off$`))
    const info = statSync(join(f.state, marker))
    assert.deepEqual([info.size, info.mode & 0o777], [0, 0o600])

    const next = f.owner()
    for (const by of [f.first, next]) assert.deepEqual((await f.turn("go on", { by })).output, {})
    assert.equal(f.processes().length, 0, "no receiver is started")
    assert.equal(f.server.log.length, 1)

    await ended(f.first)
    assert.deepEqual((await f.turn("go on", { by: next })).output, {})
    assert.equal(f.server.of("register").length, 2, "a new Antigravity process tries again")
    f.configure({ hostToken: HOST_TOKEN })
    f.assertBinding(await f.turn("go on", { by: next }), 0)
  })

  it("the fourth rejoin within an hour turns chat off", { timeout: 120_000, skip: !LINUX && "only Linux writes a latch record" }, async t => {
    const f = await open(t)
    await f.join()
    const receiver = f.receiver()
    for (let index = 1; index <= 3; index += 1) {
      f.server.expire()
      // The worker repeats an empty `pending` answer for some seconds. A new state reaches the server at once, so the
      // ends and the starts of turns take turns here.
      await (index % 2 ? f.stop("ERROR") : f.turn())
      await f.joined(index, index % 2 ? "idle" : "busy")
    }
    f.assertBinding(await f.turn(), 3)
    assert.equal(f.receiver(), receiver)
    f.server.expire()
    await f.stop("ERROR")
    await f.gone(CHECK_MS) // the latched receiver goes at its next check; one that rejoins stays
    assert.equal(f.server.of("register").length, 4)
    assert.equal(f.latches().length, 1)
    assert.deepEqual((await f.turn()).output, {})
    assert.equal(f.processes().length, 0)
  })

  it("a conversation without a hook gives its place back, and the next turn joins again", { timeout: 150_000 }, async t => {
    const f = await open(t, { idleReleaseSeconds: 20 })
    await f.join()
    await sleep(15_000) // the idle time itself: a hook in it moves the release past the first 30-second check
    assert.deepEqual((await f.turn()).output, {})
    const beats = f.server.of("heartbeat").length
    await f.server.until(() => f.server.of("heartbeat").length > beats, "the periodic heartbeat", CHECK_MS)
    assert.deepEqual(lifecycle(f.server), ["register 0"])
    await f.server.until(() => f.server.of("end").length === 1, "the release", CHECK_MS)
    await f.gone()
    assert.deepEqual([f.records(), existsSync(f.socket), f.latches()], [[], false, []])
    f.assertBinding(await f.turn(), 1)
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
  })

  it("an operation that does not return is given up after 22 seconds", { timeout: 90_000 }, async t => {
    const f = await open(t)
    if (RECEIVER.blockedOperation === "exits") {
      // A script in place of the program starts it through hold-calls.py, which can block a file system call of it.
      const now = join(f.root, "hold-now")
      const program = join(f.root, "program")
      renameSync(f.program, program)
      writeFileSync(f.program, `#!/bin/sh
[ "$1" = probe ] && exec '${program}' probe
HOLD_NOW='${now}' HOLD_ARGV="[\\"${program}\\",\\"$1\\",\\"$2\\",\\"$3\\"]" exec '${PYTHON}' -IB '${join(PACKAGE, "..", "claude-code", "test", "hold-calls.py")}'
`, { mode: 0o755 })
      await f.join()
      await f.turn() // answered after the file times that the heartbeat of the join sets
      writeFileSync(now, "")
      const began = performance.now()
      // Only a heartbeat makes the blocked call, and a turn sends one only when it changes the state.
      assert.deepEqual((await f.turn("/plan look first")).output, {}, "the hook leaves by its own limit")
      await f.server.until(() => f.server.of("end").length === 1, "the last end", 40_000)
      const after = f.server.of("end")[0].at - began
      assert.ok(after >= 22_000 && after < 24_000, `the end comes at 22 s (${after} ms)`)
      await f.gone()
      assert.deepEqual([existsSync(f.socket), f.records().length], [true, 1], "it touched no file")
      rmSync(now)
      f.assertBinding(await f.turn(), 1)
      assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "end 0", "register 1"], "the second end is the takeover")
      return
    }
    await f.join()
    const receiver = f.receiver()
    kill(f.processes().filter(({ pid }) => pid !== receiver).map(({ pid }) => pid), "SIGSTOP")
    const began = performance.now()
    assert.deepEqual((await f.turn()).output, {}, "the hook leaves by its own limit")
    await f.server.until(() => f.server.of("register").length === 2, "the next registration", 40_000)
    const [, next] = f.server.of("register")
    assert.ok(next.at - began >= 22_000 && next.at - began < 32_000, `22 s, then the first back-off of 2.5 to 5 s (${next.at - began} ms)`)
    assert.equal(f.receiver(), receiver)
    assert.equal(next.code, "BINDING_CONFLICT") // the stopped worker has not ended the first instance
    assert.notEqual(next.boot, f.server.instances[0].boot)
  })

  it("the first turn joins and shows the binding once", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    const [instance] = f.server.instances
    assert.equal(instance.native, f.session)
    assert.deepEqual(f.reported(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false })
    const record = join(f.state, `${instance.boot}.json`)
    assert.equal(sha256(JSON.parse(readFileSync(record, "utf8")).token), instance.hash)
    assert.equal(statSync(record).mode & 0o777, 0o600)
    assert.equal(f.processes().length, 1 + RECEIVER.children)
    assert.deepEqual((await f.turn()).output, {})
    assert.deepEqual((await f.stop("ERROR")).output, {}, "a turn that did not end by itself gets no request")
    assert.deepEqual(f.reported(), { native_state: "idle", stopped: false, plan_mode: false, wake_ready: false })
    assert.deepEqual(lifecycle(f.server), ["register 0"])
  })

  it("a turn delivers what is pending, and settles it as handed", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    f.server.queue(1)
    const { context } = await f.turn()
    assert.ok(context?.startsWith(CHAT_PREFIX), "the notice comes alone")
    assert.match(context, notice(1))
    assert.equal(context.includes("synthetic body"), false, "no body without noticeBodies")
    await f.server.until(() => f.server.of("settle").length === 1, "the settlement")
    assert.deepEqual(f.server.of("claim").map(({ sent }) => sent.messages), [[uuid(101)]])
    assert.deepEqual(f.server.of("settle").map(({ sent }) => sent), [{ outcome: "handed", reason: null }])
    assert.deepEqual((await f.turn()).output, {})
  })

  it("a batch that is muted after its claim is not shown, and is offered again", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    f.server.queue(1)
    f.server.muteOnClaim = true
    assert.deepEqual((await f.turn()).output, {})
    assert.deepEqual(f.server.of("settle").map(({ sent }) => sent), [{ outcome: "deferred", reason: "muted" }])
    f.server.muted = f.server.muteOnClaim = false
    await f.delivers(1)
  })

  it("nothing is claimed and no waiter is asked for in Plan Mode", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    f.server.queue(1)
    assert.deepEqual((await f.turn("/plan look first")).output, {})
    assert.deepEqual(f.reported(), { native_state: "unknown", stopped: false, plan_mode: true, wake_ready: false })
    assert.deepEqual((await f.stop()).output, {})
    assert.equal(f.reported().plan_mode, true, "the end of the turn keeps the mode")
    assert.deepEqual([f.server.of("pending"), f.server.of("claim")], [[], []])
    await f.delivers(1)
    assert.equal(f.reported().plan_mode, false)
  })

  it("a cancelled turn reports stopped until the next turn", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    assert.deepEqual((await f.stop("USER_CANCELED")).output, {})
    assert.deepEqual(f.reported(), { native_state: "unknown", stopped: true, plan_mode: false, wake_ready: false })
    f.server.queue(1)
    assert.deepEqual((await f.stop()).output, {}, "no waiter for a stopped conversation")
    assert.deepEqual(f.server.of("claim"), [])
    await f.delivers(1)
    assert.deepEqual(f.reported(), { native_state: "busy", stopped: false, plan_mode: false, wake_ready: false })
    await f.armed()
  })

  it("the newest waiter is woken once for each message, and a turn claims it", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    const command = await f.armed()
    assert.deepEqual((await f.stop()).output, {}, "a waiter is asked for once")
    const older = f.waiter(command)
    await f.polled(1)
    const newer = f.waiter(command)
    await f.polled(2)
    f.server.queue(1)
    assert.deepEqual(await newer.done, [0, WOKEN])
    assert.ok(older.running(), "the older waiter stays")
    await f.polled(2)
    assert.ok(older.running(), "the same message wakes no other waiter")
    assert.deepEqual(f.server.of("claim"), [], "a wake claims nothing")
    await f.delivers(1)
    f.server.queue(2) // the turn goes on, so the conversation is busy
    const reads = f.server.of("pending").length
    await sleep(5_000) // two times of the 2-second read for a waiter; no event shows that nothing happens
    assert.ok(older.running(), "a busy conversation wakes no waiter")
    assert.equal(f.server.of("pending").length, reads)
    assert.deepEqual((await f.stop()).output, {}, "a connected waiter is enough")
    assert.deepEqual(await older.done, [0, WOKEN])
    await f.delivers(2)
    assert.equal(await f.armed(), command, "after a wake a waiter is asked for again")
  })

  it("a request for a waiter that is not written is made again", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    assert.deepEqual((await f.stop("MAX_INVOCATIONS")).output, {})
    await f.turn()
    await f.armed()
  })

  it("an instance that ended on the server is replaced under a new boot identifier", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    const receiver = f.receiver()
    f.server.expire()
    assert.deepEqual((await f.turn()).output, {})
    await f.joined(1)
    f.assertBinding(await f.turn(), 1)
    assert.equal(f.receiver(), receiver)
    assert.deepEqual(f.records(), [`${f.server.instances[1].boot}.json`])
  })

  it("a join that is refused while another instance lives is tried again with the same boot identifier", { timeout: 60_000 }, async t => {
    const f = await open(t)
    // An instance of this conversation that no receiver here can take over.
    f.server.instances.push({ id: uuid(9), boot: uuid(8), native: f.session, hash: "", live: true })
    assert.deepEqual((await f.turn()).output, {})
    const [refused] = conflicts(f.server)
    assert.ok(refused, "the join is refused")
    f.server.expire()
    await f.joined(1)
    assert.equal(f.server.instances[1].boot, refused.boot)
    f.assertBinding(await f.turn(), 1)
  })

  it("a brief outage keeps the instance", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    f.server.queue(1)
    for (const [op, run] of [["heartbeat", () => f.stop("ERROR")], ["pending", () => f.turn()]]) {
      f.server.down[op] = 1
      assert.deepEqual((await run()).output, {})
      await f.server.until(() => f.server.of(op).some(({ code }) => code === "SERVICE_UNAVAILABLE"), `the outage of ${op}`)
    }
    await f.delivers(1)
    assert.deepEqual(lifecycle(f.server), ["register 0"])
  })

  it("a changed setup ends the receiver only after a running delivery", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    f.server.queue(1)
    let release
    f.server.hold.claim = new Promise(resolve => { release = resolve })
    const delivery = f.turn()
    await f.server.until(() => f.server.of("claim").length === 1, "the claim")
    const env = { AGENT_CHAT_CONNECTION_KEY: CONNECTION_KEY }
    assert.deepEqual((await f.turn("go on", { env })).output, {})
    release()
    assert.match((await delivery).context ?? "", notice(1))
    await f.server.until(() => f.server.of("settle").length === 1, "the settlement")
    assert.deepEqual(f.server.of("settle")[0].sent, { outcome: "handed", reason: null })
    assert.deepEqual(lifecycle(f.server), ["register 0"])
    f.assertBinding(await f.turn("go on", { env }), 1)
  })

  it("a changed config or connection key ends the instance, and the same turn joins again", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    const receiver = f.receiver()
    const other = f.owner()
    const key = { AGENT_CHAT_CONNECTION_KEY: CONNECTION_KEY }
    const beats = f.server.of("heartbeat").length
    // Another process changes nothing while the owner runs: not by its stop, and not with another setup.
    assert.deepEqual((await f.stop("NO_TOOL_CALL", { by: other })).output, {})
    f.server.queue(1)
    assert.deepEqual((await f.turn("go on", { by: other, env: key })).output, {})
    assert.deepEqual([f.server.of("heartbeat").length, f.server.of("claim")], [beats, []])
    assert.deepEqual(lifecycle(f.server), ["register 0"])

    f.configure({ noticeBodies: true })
    f.assertBinding(await f.turn(), 1)
    assert.notEqual(f.receiver(), receiver)
    assert.match((await f.turn()).context, /synthetic body/, "the new config applies")

    f.assertBinding(await f.turn("go on", { env: key }), 2)
    assert.equal(f.server.instances[2].digest, sha256(CONNECTION_KEY))
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1", "end 1", "register 2"])
    assert.deepEqual(conflicts(f.server), [])
    await eventually(() => f.processes().length === 1 + RECEIVER.children, "the old receivers to exit")
  })

  it("after a kill of the receiver, the next turn joins and the running waiter connects to the new one", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    const waiter = f.waiter(await f.armed())
    await f.polled(1)
    kill([f.receiver()])
    await f.gone()
    assert.deepEqual(lifecycle(f.server), RECEIVER.orphanEnds ? ["register 0", "end 0"] : ["register 0"])
    assert.ok(waiter.running(), "the end of a receiver does not end the waiter")
    f.assertBinding(await f.turn(), 1)
    assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
    assert.deepEqual(conflicts(f.server), [])
    assert.deepEqual((await f.stop()).output, {}, "no second waiter is asked for")
    f.server.queue(1)
    assert.deepEqual(await waiter.done, [0, WOKEN])
    await f.delivers(1)
  })

  it("a running receiver of the other kind is used until its setup changes, and either waiter works with either receiver", { timeout: 90_000, skip: !LINUX && "the native receiver is for Linux only" }, async t => {
    const f = await open(t)
    const native = { env: { AGENT_CHAT_NATIVE_RECEIVER: "1" } }
    const node = { env: { AGENT_CHAT_NATIVE_RECEIVER: "0" } }
    const kind = () => f.processes().find(({ pid }) => pid === f.receiver()).native
    f.assertBinding(await f.turn("go on", native), 0)
    let index = 0
    for (const [before, after, waiter] of [[native, node, WAITER.native], [node, native, WAITER.node]]) {
      assert.equal(kind(), before === native)
      const receiver = f.receiver()
      const waiting = f.waiter(await f.armed(waiter))
      await f.polled(1)
      assert.deepEqual((await f.turn("go on", after)).output, {})
      assert.equal(f.receiver(), receiver)
      f.configure({ idleReleaseSeconds: 40_000 + index })
      f.assertBinding(await f.turn("go on", after), index += 1)
      await eventually(() => f.processes().filter(({ receiver: is }) => is).length === 1, "the old receiver to exit")
      assert.equal(kind(), after === native)
      assert.deepEqual((await f.stop()).output, {}, "the waiter of the earlier receiver connects")
      f.server.queue(index)
      assert.deepEqual(await waiting.done, [0, WOKEN])
      await f.delivers(index)
    }
    assert.deepEqual(conflicts(f.server), [])
  })

  // A sandboxed command can write to the directory of the waiter. What it puts there may run only where the model runs it.
  it("a replaced waiter is run by no receiver and no hook, and the next receiver puts its own back", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    const command = await f.armed()
    const [, copy] = /^(?:node )?'([^']+)'/.exec(command)
    const original = readFileSync(copy)
    assert.ok(original.equals(readFileSync(PROGRAM ? f.program : join(PACKAGE, "scripts", "wait.js"))))
    const ran = join(f.root, "ran")
    rmSync(copy)
    writeFileSync(copy, `#!${process.execPath}\nrequire("node:fs").writeFileSync(${JSON.stringify(ran)}, "")\n`, { mode: 0o700 })
    assert.deepEqual(await f.waiter(command).done, [0, ""])
    assert.ok(existsSync(ran), "it leaves a trace when it runs")
    rmSync(ran)

    await f.turn()
    await f.stop()
    kill([f.receiver()])
    await f.gone()
    f.assertBinding(await f.turn(), 1)
    assert.equal(await f.armed(), command)
    assert.equal(existsSync(ran), false, "nothing ran it")
    assert.ok(readFileSync(copy).equals(original))
    f.waiter(command)
    await f.polled(1)
  })

  it("after a kill of every process, the next turn finds the old instance", { timeout: 60_000 }, async t => {
    const f = await open(t)
    await f.join()
    // The worker goes first, or it would end the instance; the receiver has no time to act on that.
    kill(f.processes().sort((a, b) => a.receiver - b.receiver).map(({ pid }) => pid))
    await f.gone()
    const turn = await f.turn()
    if (RECEIVER.takesOver) {
      f.assertBinding(turn, 1)
      assert.deepEqual(lifecycle(f.server), ["register 0", "end 0", "register 1"])
      assert.deepEqual(conflicts(f.server), [])
      return
    }
    assert.deepEqual(turn.output, {})
    assert.equal(conflicts(f.server).length, 1)
    f.server.expire()
    await f.server.until(() => f.server.instances.length === 2, "the next try")
    assert.equal(f.server.instances[1].boot, conflicts(f.server)[0].boot, "a refused join keeps its boot identifier")
    assert.deepEqual(lifecycle(f.server), ["register 0", "register 1"], "no end was sent")
  })

  it("no sender receipts are asked for or announced", { timeout: 60_000 }, async t => {
    const f = await open(t)
    f.server.receipts = [{ id: uuid(301), message_id: uuid(302), state: "handed", recipient_session_id: PEER, recipient_harness: "codex", recipient_host: "synthetic-host", created_at: "2026-01-01T00:00:01+00:00" }]
    const { context } = await f.turn()
    f.assertBinding({ context }, 0)
    assert.doesNotMatch(context, /receipt/i)
    f.server.queue(1)
    await f.delivers(1)
    await f.stop("ERROR")
    assert.deepEqual((await f.turn()).output, {})
    assert.deepEqual([f.server.of("receipts"), f.server.of("receipts_delivered")], [[], []])
  })
})
