import { after, describe, it } from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawn } from "node:child_process"
import { createHash, randomUUID } from "node:crypto"
import { EventEmitter, once } from "node:events"
import { chmodSync, closeSync, cpSync, existsSync, fstatSync, mkdirSync, mkdtempSync, openSync, readFileSync, readdirSync, rmSync, statSync, unlinkSync, writeFileSync } from "node:fs"
import { createServer } from "node:http"
import { tmpdir } from "node:os"
import { basename, join } from "node:path"
import { fileURLToPath } from "node:url"
import { CHAT_PREFIX, MAX_OUTPUT_BYTES } from "../lib/channel.js"
import { paths } from "../lib/ipc.js"
import { renderReceiptNotice } from "../lib/notice.js"

// Black-box conformance of a Claude Code receiver (#350): the real hook commands and a real receiver process, against a
// scripted HTTP server. e2e.test.js replaces the Python worker, so it cannot test a receiver that has the worker inside; this
// suite sees only what a hook prints, what the server is asked, and which processes and files exist.
//
// By default the receiver is lib/receiver.js with the Python worker of this repository. AGENT_CHAT_TEST_SESSION=<program>
// selects a native one, started as `<program> receiver <session id> <owner pid>`. RECEIVER is the only place that says where
// the two differ. Linux only: the processes are found in /proc. A missing python3 is a failure, not a skip.
const PROGRAM = process.env.AGENT_CHAT_TEST_SESSION
const RECEIVER = PROGRAM
  ? { native: true, children: 0, orphanEnds: false, takesOver: true }
  : {
    native: false,
    children: 1, // the worker processes beside the receiver
    orphanEnds: true, // the worker outlives a killed receiver and ends its instance, before any other hook runs
    takesOver: false, // a kill that also takes the worker leaves the instance to its lease
  }

const PACKAGE = fileURLToPath(new URL("..", import.meta.url))
const REPOSITORY = fileURLToPath(new URL("../../..", import.meta.url))
const PYTHON = execFileSync("python3", ["-c", "import sys; assert sys.version_info >= (3, 11), sys.version; print(sys.executable)"], { encoding: "utf8" }).trim()
const HOST_TOKEN = "a".repeat(64)
const CONNECTION_KEY = `ack_${"k".repeat(43)}`
const LIMIT_MS = 15_000 // for anything that should happen soon
const EVENTS = { "session-start": "SessionStart", prompt: "UserPromptSubmit", tool: "PostToolUse", stop: "Stop", wait: "Stop", "session-end": "SessionEnd" }
const uuid = n => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`
const [SESSION, ROOM, PEER] = [uuid(1), uuid(2), uuid(3)]
const sha256 = text => createHash("sha256").update(text).digest("hex")
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

// The hooks start scripts/receiver.js of their own package. Until they select a native receiver themselves, a native run uses a
// copy of the package in which that script starts the program, so every start still goes through a hook.
const copy = PROGRAM ? mkdtempSync(join(tmpdir(), "acp-")) : null
if (copy) {
  cpSync(PACKAGE, copy, { recursive: true })
  writeFileSync(join(copy, "scripts", "receiver.js"), `import { spawn } from "node:child_process"
spawn(${JSON.stringify(PROGRAM)}, ["receiver", ...process.argv.slice(2)], { detached: true, stdio: "ignore" }).unref()
`)
  after(() => rmSync(copy, { recursive: true, force: true }))
}
const HOOK = join(copy ?? PACKAGE, "scripts", "hook.js")

// The parts of the service that a receiver uses, with its codes. One native session has one live instance: a second boot
// identifier is refused while the first one lives, as `sessions.register` does. `log` holds each request in order.
async function startServer() {
  const events = new EventEmitter()
  const server = {
    log: [], instances: [], messages: [], receipts: [], muted: false, muteOnClaim: false,
    of: op => server.log.filter(entry => entry.op === op),
    // Resolves once `done` holds. It is asked again after each answer, so nothing here polls.
    async until(done, what, ms = LIMIT_MS) {
      const signal = AbortSignal.timeout(ms)
      while (!done()) await once(events, "answered", { signal }).catch(() => assert.fail(`timed out waiting for ${what}`))
    },
    // What the end of the lease does: the instance is over, and nobody asked for it.
    expire() { for (const instance of server.instances) instance.live = false },
    queue(n, body = "synthetic body") {
      server.messages.push({ id: uuid(100 + n), room_id: ROOM, history_after: String(1000 + n), kind: "question", body, thread_id: uuid(200 + n), sender: { session_id: PEER, principal_id: PEER }, created_at: "2026-01-01T00:00:00+00:00" })
    },
  }
  const attempts = []
  const refuse = (status, code) => ({ status, body: { error: { code } } })
  const blocked = ({ state }) => server.muted || !state || state.stopped || state.plan_mode || state.native_state === "unknown"

  function register(token, body, digest) {
    if (token !== HOST_TOKEN) return refuse(401, "UNAUTHENTICATED")
    const same = server.instances.find(({ boot }) => boot === body.boot_id)
    if (same && same.hash !== body.instance_token_hash) return refuse(409, "BINDING_CONFLICT")
    if (same && !same.live) return refuse(409, "STALE_INSTANCE")
    if (!same && server.instances.some(({ native, live }) => live && native === body.native_session_id)) return refuse(409, "BINDING_CONFLICT")
    const instance = same ?? { id: randomUUID(), boot: body.boot_id, native: body.native_session_id, hash: body.instance_token_hash, digest, live: true }
    if (!same) server.instances.push(instance)
    return { session_id: SESSION, instance_id: instance.id, room_id: ROOM, host: "synthetic-host", harness: "claude" }
  }

  const routes = {
    end(instance) { instance.live = false; return {} },
    heartbeat(instance, body) { instance.state = body; return { ...body, heartbeat_at: "2026-01-01T00:00:00+00:00" } },
    status: () => ({ muted: server.muted }),
    pending: instance => ({ messages: blocked(instance) ? [] : server.messages.map(({ id }) => id) }),
    claim(instance, body) {
      if (blocked(instance)) return refuse(409, "DELIVERY_BLOCKED")
      if (attempts.some(({ outcome }) => outcome === null)) return refuse(409, "DELIVERY_IN_FLIGHT")
      const admitted = Date.now()
      const attempt = { id: randomUUID(), instance_id: instance.id, outcome: null, admitted_at: new Date(admitted).toISOString(), expires_at: new Date(admitted + 30_000).toISOString() }
      attempts.push({ ...attempt, messages: body.messages })
      if (server.muteOnClaim) server.muted = true
      return { attempt, dispatch: true, messages: server.messages.filter(({ id }) => body.messages.includes(id)) }
    },
    settle(_instance, body, id) {
      const attempt = attempts.find(entry => entry.id === id && entry.outcome === null)
      if (!attempt) return refuse(409, "DELIVERY_CLOSED")
      Object.assign(attempt, body)
      if (["handed", "uncertain"].includes(body.outcome)) server.messages = server.messages.filter(message => !attempt.messages.includes(message.id))
      return { id, ...body }
    },
    receipts: () => ({ receipts: server.receipts, muted: server.muted }),
    receipts_delivered(_instance, body) {
      server.receipts = server.receipts.filter(({ id }) => !body.receipts.includes(id))
      return { delivered: body.receipts }
    },
  }
  const names = {
    "POST /v1/instance/end": "end", "POST /v1/instance/heartbeat": "heartbeat", "GET /v1/instance/status": "status",
    "GET /v1/instance/deliveries/pending": "pending", "POST /v1/instance/deliveries/claim": "claim",
    "GET /v1/instance/receipts/feed": "receipts", "POST /v1/instance/receipts/feed/delivered": "receipts_delivered",
  }

  function answer(name, token, body, digest) {
    if (name === "POST /v1/sessions") return { op: "register", boot: body.boot_id, ...register(token, body, digest) }
    const settled = /^POST \/v1\/instance\/deliveries\/([0-9a-f-]{36})\/result$/.exec(name)
    const op = settled ? "settle" : names[name]
    if (!op) return { op: name, ...refuse(404, "NOT_FOUND") }
    const instance = server.instances.find(({ hash }) => hash === sha256(token))
    if (!instance) return { op, ...refuse(401, "UNAUTHENTICATED") }
    instance.token = token
    if (!instance.live && op !== "end") return { op, instance, ...refuse(409, "STALE_INSTANCE") }
    return { session_id: SESSION, instance_id: instance.id, ...routes[op](instance, body, settled?.[1]), op, instance }
  }

  const http = createServer(async (request, response) => {
    let text = ""
    try {
      for await (const chunk of request) text += chunk
    } catch { return } // a client that is killed during its request has asked for nothing
    const sent = text ? JSON.parse(text) : undefined
    const token = (request.headers.authorization ?? "").replace("Bearer ", "")
    const { op, instance, boot = instance?.boot, status = 200, body, ...result } = answer(`${request.method} ${request.url}`, token, sent, request.headers["agent-chat-connection-key-digest"])
    server.log.push({ op, boot, sent, code: body?.error.code ?? null, at: performance.now() })
    response.on("close", () => events.emit("answered"))
    response.writeHead(status, { "content-type": "application/json", connection: "close" }).end(JSON.stringify(body ?? result))
  })
  events.setMaxListeners(0)
  await new Promise(resolve => http.listen(0, "127.0.0.1", resolve))
  server.origin = `http://127.0.0.1:${http.address().port}`
  server.close = () => { http.close(); http.closeAllConnections() }
  return server
}

// One session with its own state directory and server. `tag` is in the command line of its receiver and of its worker, so
// /proc shows exactly the processes of this session: the receiver is detached, so no handle of it exists here.
async function open(t, extra = {}) {
  const root = mkdtempSync(join(tmpdir(), "acf-"))
  const tag = basename(root)
  const session = `conformance-${tag}`
  const state = join(root, "s")
  const hooks = new Set()
  const outputs = []

  const processes = () => readdirSync("/proc").filter(name => /^\d+$/.test(name)).flatMap(name => {
    try {
      const argv = readFileSync(`/proc/${name}/cmdline`, "utf8").split("\0")
      return argv.some(value => value.includes(tag)) ? [{ pid: Number(name), receiver: argv.includes(session) }] : []
    } catch { return [] } // it ended meanwhile
  })
  // No event reports the end of a process or the removal of a file here, so these two are polled.
  async function eventually(done, what, ms = LIMIT_MS) {
    for (const end = performance.now() + ms; !done(); await sleep(20)) if (performance.now() > end) assert.fail(`timed out waiting for ${what}`)
  }

  const server = await startServer()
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
  // `config.python` for a checkout where agent_chat is not installed: the interpreter, with this repository on its path.
  const python = join(root, "python")
  const code = `import runpy, sys; tag = "${tag}"; assert sys.argv[1:] == ["-I", "-m", "agent_chat.instance_worker"]
sys.path.insert(0, ${JSON.stringify(REPOSITORY)}); runpy.run_module(sys.argv[3], run_name="__main__")`
  writeFileSync(python, `#!/bin/sh\nexec '${PYTHON}' -IB -c '${code}' "$@"\n`)
  chmodSync(python, 0o755)
  const config = { chatEnabled: true, directory: state, serverOrigin: server.origin, hostToken: HOST_TOKEN, python, ...extra }
  const file = join(root, "chat.json")
  const configure = change => writeFileSync(file, JSON.stringify(Object.assign(config, change)), { mode: 0o600 })
  configure({})

  const f = {
    server, state, root, session, python, outputs, processes, configure, eventually,
    env: { AGENT_CHAT_CLAUDE_CONFIG: file },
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
      const child = spawn(process.execPath, [HOOK, name], { env: f.env, stdio: ["pipe", "pipe", "pipe"] })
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

describe(`claude receiver conformance: ${PROGRAM ?? "node and python"}`, { concurrency: 4 }, () => {
  // The longest case goes first, so that it does not extend the run.
  it("an operation that does not return is given up after 22 seconds", { timeout: 60_000 }, async t => {
    if (RECEIVER.native) {
      // Expected: one `end` at 22 s, and the exit of the process no later than 25 s after the start of the operation.
      assert.fail("not written: this case needs a way to block one file system call of the native program")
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

  it("no token or connection key is in an argument, an environment, an output or another file", { timeout: 60_000 }, async t => {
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
        read(`/proc/${pid}/environ`, RECEIVER.native) // a program that forbids core dumps can hide it from its own user
      }
      // The config holds the host token and the record holds the instance token: those two are where they belong.
      for (const name of readdirSync(f.state)) if (!f.records().includes(name) && !statSync(join(f.state, name)).isSocket()) read(join(f.state, name))
      assert.deepEqual(readdirSync(f.root).sort(), ["chat.json", "python", "s"])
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
})
