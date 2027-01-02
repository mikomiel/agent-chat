// The worker suite. Each package runs it from test/worker.test.js against its own lib/worker.js, so one set of
// pins covers every copy of the worker. A package passes its harness name and says whether its worker serves the
// receipts mark and the receipts cancel (#130, #175); nothing here is detected from the module, so a worker that
// loses an export fails instead of skipping its tests.
import test from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawn } from "node:child_process"
import { EventEmitter } from "node:events"
import { chmodSync, cpSync, mkdirSync, mkdtempSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { PassThrough } from "node:stream"
import { fileURLToPath, pathToFileURL } from "node:url"

const HARNESSES = ["antigravity", "claude", "codex", "deepseek", "opencode", "pi"]
const config = {
  python: "/usr/bin/python3",
  directory: "/tmp/agent-chat-state",
  serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token",
  enabled: true,
}
const PROGRAM = "/synthetic/sessionyard-session"
const identity = { nativeSessionId: "native-1", bootId: "boot-1" }
const BEAT = { state: { native_state: "idle", stopped: false, plan_mode: false } }
const reply = (id, result) => `${JSON.stringify({ id, result })}\n`

function fakeChild() {
  const child = new EventEmitter()
  child.stdin = new PassThrough()
  child.stdout = new PassThrough()
  child.kill = () => {}
  const frames = []
  child.stdin.on("data", chunk => {
    for (const line of chunk.toString().split("\n").filter(Boolean)) frames.push(JSON.parse(line))
  })
  return { child, frames }
}

// The node:test timer mock needs Node 20.11, and the packages support 20.0. This stub records each timer, fires one on
// demand and restores the originals when the test ends, so a failing test cannot leak it.
function stubTimeouts(t) {
  const { setTimeout: realSetTimeout, clearTimeout: realClearTimeout } = globalThis
  const timers = new Map()
  let next = 1
  globalThis.setTimeout = (fn, ms) => { timers.set(next, { fn, ms }); return next++ }
  globalThis.clearTimeout = id => { timers.delete(id) }
  t.after(() => { globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout })
  return {
    has: ms => [...timers.values()].some(timer => timer.ms === ms),
    fire(ms) {
      for (const [id, timer] of [...timers]) if (timer.ms === ms) { timers.delete(id); timer.fn() }
    },
  }
}

// The outcome of a promise that must settle before the next turn of the event loop, so that a test fails at once instead
// of hanging when it does not.
async function settledNow(promise) {
  let outcome = null
  promise.then(value => { outcome = { value } }, error => { outcome = { error } })
  await new Promise(resolve => setImmediate(resolve))
  assert.ok(outcome !== null, "the promise has not settled")
  return outcome
}

// Issue #153: a spawn that fails after it returned (EMFILE, ENFILE) makes no pipes and emits `error` on the next tick.
function pipelessChild(missing) {
  const child = new EventEmitter()
  child.stdin = missing === "stdin" ? null : new PassThrough()
  child.stdout = missing === "stdout" ? null : new PassThrough()
  child.kill = () => {}
  return child
}

// The repeat timers of a cancel, which the test fires by hand: `tick()` is one period.
function ticker({ clearKeeps = false } = {}) {
  const timers = new Map()
  let next = 1
  return {
    setIntervalImpl: (fn, ms) => { const id = next++; timers.set(id, { fn, ms }); return id },
    clearIntervalImpl: id => { if (!clearKeeps) timers.delete(id) },
    live: () => [...timers.values()],
    tick: () => { for (const timer of [...timers.values()]) timer.fn() },
  }
}

/**
 * @param {string} label the package name; it prefixes every test name
 * @param {{startWorker: Function, describeFailure: Function, connectionKey: Function, cancelsReceipts?: Function}} worker the package's lib/worker.js
 * @param {{harness: string, receipts: boolean}} options `harness` is the name the worker sends and the only one it
 *   accepts; `receipts` says that the worker serves `receipts_delivered` and ends a receipts request on a signal
 */
export function runWorkerSuite(label, worker, { harness, receipts } = {}) {
  if (!HARNESSES.includes(harness) || typeof receipts !== "boolean") {
    throw new TypeError("runWorkerSuite needs the package's harness name and an explicit receipts flag")
  }
  const { describeFailure, cancelsReceipts, connectionKey, repositoriesForRemote } = worker
  // A checkout can hold no program, so these tests name one. The tests of runNativeTests say which programs exist.
  const startWorker = (config, identity, impls) => worker.startWorker(config, identity, { program: PROGRAM, ...impls })
  const joinedRecord = { session_id: "s", instance_id: "i", room_id: "r", host: "h", harness, instance_file: "/tmp/s.json" }
  const it = (name, fn) => test(`${label}: ${name}`, fn)

  it("the join frame carries the binding on stdin, never on argv", async () => {
    const { child, frames } = fakeChild()
    const captured = {}
    const spawnImpl = (command, args, options) => { Object.assign(captured, { command, args, options }); return child }
    const started = startWorker(config, identity, { spawnImpl })
    await Promise.resolve()
    assert.equal(captured.command, PROGRAM)
    assert.deepEqual(captured.args, ["worker"])
    assert.equal(captured.options.cwd, config.directory)
    assert.deepEqual(captured.options.env, {})
    assert.deepEqual(captured.options.stdio, ["pipe", "pipe", "ignore"])
    assert.equal(frames.length, 1)
    assert.equal(frames[0].op, "join")
    assert.equal(frames[0].enabled, true)
    assert.equal(frames[0].directory, config.directory)
    assert.equal(frames[0].server_origin, config.serverOrigin)
    assert.equal(frames[0].host_token, config.hostToken)
    assert.equal(frames[0].native_session_id, "native-1")
    assert.equal(frames[0].boot_id, "boot-1")
    assert.equal(frames[0].harness, harness)
    assert.equal(captured.args.includes(config.hostToken), false)
    child.stdout.write(reply(0, joinedRecord))
    assert.deepEqual(await started.ready, joinedRecord)
  })

  it("maps supported git remotes to a forge repository map without exposing userinfo", () => {
    assert.deepEqual(repositoriesForRemote("https://github.com/acme/widgets.git"), { github: ["acme/widgets"] })
    assert.deepEqual(repositoriesForRemote("http://gitlab.com/group/sub/service"), { gitlab: ["group/sub/service"] })
    assert.deepEqual(repositoriesForRemote("ssh://git@github.com:2222/acme/widgets.git"), { github: ["acme/widgets"] })
    assert.deepEqual(repositoriesForRemote("git@github.com:acme/widgets.git"), { github: ["acme/widgets"] })
    const withInfo = repositoriesForRemote("https://user:secret@github.com/acme/widgets.git")
    assert.deepEqual(withInfo, { github: ["acme/widgets"] })
    assert.equal(JSON.stringify(withInfo).includes("secret"), false)
    assert.deepEqual(repositoriesForRemote("https://git.example.com/team/tools.git", { "git.example.com": "forgejo" }),
      { forgejo: ["team/tools"] })
    assert.deepEqual(repositoriesForRemote("https://github.com/acme/widgets.git", { "github.com": "forgejo" }),
      { forgejo: ["acme/widgets"] })
    for (const remote of ["https://unmapped.example/acme/widgets.git", "https://github.com/acme/a/b/c/d/e",
      "not a url", "", "file:///tmp/acme/widgets.git"]) {
      assert.deepEqual(repositoriesForRemote(remote), {}, remote)
    }
  })

  it("the join frame forwards repositories only when non-empty, including from a workspace cwd", async t => {
    const { child, frames } = fakeChild()
    const started = startWorker(config, { ...identity, repositories: { github: ["acme/widgets"] } }, { spawnImpl: () => child })
    child.stdout.write(reply(0, joinedRecord))
    await started.ready
    assert.deepEqual(frames[0].repositories, { github: ["acme/widgets"] })

    const { child: emptyChild, frames: emptyFrames } = fakeChild()
    const empty = startWorker(config, { ...identity, repositories: {} }, { spawnImpl: () => emptyChild })
    emptyChild.stdout.write(reply(0, joinedRecord))
    await empty.ready
    assert.equal("repositories" in emptyFrames[0], false)

    const dir = realpathSync(mkdtempSync(join(tmpdir(), "acwr-")))
    t.after(() => rmSync(dir, { recursive: true, force: true }))
    try {
      execFileSync("git", ["-C", dir, "init", "-q"], { stdio: "ignore" })
      execFileSync("git", ["-C", dir, "remote", "add", "origin", "https://github.com/acme/widgets.git"], { stdio: "ignore" })
    } catch {
      return t.skip("git is unavailable")
    }
    const { child: cwdChild, frames: cwdFrames } = fakeChild()
    const fromCwd = startWorker(config, { ...identity, cwd: dir }, { spawnImpl: () => cwdChild })
    cwdChild.stdout.write(reply(0, joinedRecord))
    await fromCwd.ready
    assert.deepEqual(cwdFrames[0].repositories, { github: ["acme/widgets"] })
  })

  it("the join frame names the config file on macOS only, where the worker checks its access list", async () => {
    const file = "/tmp/synthetic/chat.json"
    const record = Object.defineProperty({ ...config }, Symbol.for("sessionyard.configFile"), { value: file })
    const joinFrame = (platform, from) => {
      const { child, frames } = fakeChild()
      startWorker(from, identity, { spawnImpl: () => child, platform }).ready.catch(() => {})
      child.emit("close", 0, null)
      return frames[0]
    }
    const { config_file: named, ...rest } = joinFrame("darwin", record)
    assert.equal(named, file)
    assert.deepEqual(joinFrame("linux", record), rest, "the frame on Linux does not change")
    assert.equal("config_file" in joinFrame("darwin", config), false, "the worker refuses such a join")
  })

  it("the refusal of the config file is named", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(`${JSON.stringify({ id: 0, error: { code: "CONFIG_FILE_UNSAFE" } })}\n`)
    await assert.rejects(started.ready, error => describeFailure(error) === "join:CHAT_WORKER_REFUSED:CONFIG_FILE_UNSAFE")
  })

  // The digest is the one that `connection_key_digest` in agent_chat/protocol.py gives; tests/agent_chat/test_worker_e2e.py
  // has the same pair.
  it("a connection key reaches the join frame as its digest only, and a malformed one is named without its value", async () => {
    const key = `ack_${"Ab0-_".repeat(9)}`
    const hash = "69cee7ece3c44f9c429143b3413bd9b20caa7edb57d66aaaa5ae7d7153672120"
    assert.deepEqual(connectionKey({ AGENT_CHAT_CONNECTION_KEY: key }), { hash, notice: null })
    assert.deepEqual(connectionKey({}), { hash: null, notice: null })
    for (const value of ["", "${AGENT_CHAT_CONNECTION_KEY}", key.slice(4), key.slice(0, 46), `${key}\n`, `ack_${"a".repeat(129)}`]) {
      const { hash: none, notice } = connectionKey({ AGENT_CHAT_CONNECTION_KEY: value })
      assert.equal(none, null, JSON.stringify(value))
      assert.match(notice, /AGENT_CHAT_CONNECTION_KEY is malformed/)
      assert.ok(value === "" || !notice.includes(value))
    }
    for (const [given, sent] of [[{ connectionKeyHash: hash }, hash], [{ connectionKeyHash: null }, undefined], [{}, undefined]]) {
      const { child, frames } = fakeChild()
      const started = startWorker(config, { ...identity, ...given }, { spawnImpl: () => child })
      child.stdout.write(reply(0, joinedRecord))
      await started.ready
      assert.equal(frames[0].connection_key_hash, sent)
      assert.equal("connection_key_hash" in frames[0], sent !== undefined)
    }
  })

  it("a config with enabled false joins with enabled false", async () => {
    const { child, frames } = fakeChild()
    const started = startWorker({ ...config, enabled: false }, identity, { spawnImpl: () => child })
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(frames[0].enabled, false)
    child.stdout.write(reply(0, joinedRecord))
    await started.ready
  })

  it("one request is in flight and a well-formed reply resolves it", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(reply(0, joinedRecord))
    await started.ready
    const heartbeat = started.request("heartbeat", BEAT)
    await assert.rejects(started.request("status"), { code: "CHAT_WORKER_BUSY" })
    child.stdout.write(reply(1, { ok: true }))
    assert.deepEqual(await heartbeat, { ok: true })
  })

  it("a worker error frame rejects with a fixed code", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(`${JSON.stringify({ id: 0, error: { code: "BINDING_FILE_UNSAFE" } })}\n`)
    await assert.rejects(started.ready, { code: "CHAT_WORKER_REFUSED", workerCode: "BINDING_FILE_UNSAFE" })
  })

  it("an unknown error code is not passed through as a label", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(`${JSON.stringify({ id: 0, error: { code: "SYNTHETIC_LEAK" } })}\n`)
    await assert.rejects(started.ready, error => error.code === "CHAT_WORKER_REFUSED" && error.workerCode === undefined)
  })

  it("a malformed frame is refused and the worker is stopped", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(`${JSON.stringify({ id: 0 })}\n`)
    await assert.rejects(started.ready, { code: "CHAT_PROTOCOL_INVALID" })
  })

  for (const [name, result] of [["an array", []], ["a string", "joined"], ["a number", 7], ["true", true]]) {
    it(`a result that is ${name}, not an object, is refused and the worker is stopped`, async () => {
      const { child } = fakeChild()
      const started = startWorker(config, identity, { spawnImpl: () => child })
      child.stdout.write(reply(0, result))
      await assert.rejects(started.ready, { code: "CHAT_PROTOCOL_INVALID" })
      assert.equal(child.stdin.writableEnded, true)
    })
  }

  it("bytes after a frame's newline are refused: a frame is one line, and nothing follows it", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(`${reply(0, joinedRecord)}{`)
    await assert.rejects(started.ready, { code: "CHAT_PROTOCOL_INVALID" })
    assert.equal(child.stdin.writableEnded, true)
  })

  it("a frame over 128 KiB is refused before its newline arrives, and the worker is stopped", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write("x".repeat(128 * 1024 + 1))
    await assert.rejects(started.ready, { code: "CHAT_PROTOCOL_INVALID" })
    assert.equal(child.stdin.writableEnded, true)
  })

  it("a request the worker cannot take is refused and nothing is written: an unknown operation, fields that are not JSON, a frame over 128 KiB", async () => {
    const { child, frames } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(reply(0, joinedRecord))
    await started.ready
    await assert.rejects(started.request("shell", {}), { code: "CHAT_REQUEST_INVALID", operation: "shell" })
    await assert.rejects(started.request("heartbeat", { count: 1n }), { code: "CHAT_REQUEST_INVALID", operation: "heartbeat" })
    await assert.rejects(started.request("heartbeat", { pad: "x".repeat(128 * 1024) }), { code: "CHAT_REQUEST_INVALID", operation: "heartbeat" })
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(frames.length, 1, "only the join was written")
    const heartbeat = started.request("heartbeat", BEAT) // the worker goes on serving; a refused request may have used an id
    await new Promise(resolve => setImmediate(resolve))
    child.stdout.write(reply(frames.at(-1).id, {}))
    assert.deepEqual(await heartbeat, {})
  })

  if (!receipts) {
    it("a worker without the receipts mark refuses receipts_delivered and writes nothing", async () => {
      const { child, frames } = fakeChild()
      const started = startWorker(config, identity, { spawnImpl: () => child })
      child.stdout.write(reply(0, joinedRecord))
      await started.ready
      await assert.rejects(started.request("receipts_delivered", { receipts: [] }),
        { code: "CHAT_REQUEST_INVALID", operation: "receipts_delivered" })
      await new Promise(resolve => setImmediate(resolve))
      assert.equal(frames.length, 1, "only the join was written")
    })
  }

  it("a frame for another request id is refused", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(reply(7, joinedRecord))
    await assert.rejects(started.ready, { code: "CHAT_PROTOCOL_INVALID" })
  })

  it("a relative directory, an empty session or boot id, or any other harness is refused before spawn", () => {
    const { child } = fakeChild()
    let spawns = 0
    const spawnImpl = () => { spawns += 1; return child }
    assert.throws(() => startWorker({ ...config, directory: "state" }, identity, { spawnImpl }), { code: "CHAT_CONFIGURATION_INVALID" })
    assert.throws(() => startWorker(config, { ...identity, bootId: "" }, { spawnImpl }), { code: "CHAT_CONFIGURATION_INVALID" })
    assert.throws(() => startWorker(config, { ...identity, nativeSessionId: "" }, { spawnImpl }), { code: "CHAT_CONFIGURATION_INVALID" })
    const capitalized = harness[0].toUpperCase() + harness.slice(1)
    for (const other of [...HARNESSES.filter(name => name !== harness), capitalized, "", null]) {
      assert.throws(() => startWorker(config, { ...identity, harness: other }, { spawnImpl }), { code: "CHAT_CONFIGURATION_INVALID" },
        JSON.stringify(other))
    }
    assert.equal(spawns, 0)
  })

  it("closing the worker ends its stdin and settles the request in flight as uncertain", async t => {
    const clock = stubTimeouts(t)
    const { child } = fakeChild()
    const signals = []
    child.kill = sig => { signals.push(sig) }
    const started = startWorker(config, identity, { spawnImpl: () => child })
    const stopping = started.stop()
    assert.equal((await settledNow(started.ready)).error?.code, "CHAT_REQUEST_UNCERTAIN")
    assert.equal(child.stdin.writableEnded, true)
    assert.equal(clock.has(3_000), false, "SIGTERM must wait past the 3 s /v1/instance/end step")
    assert.ok(clock.has(4_000), "SIGTERM fires at 4 s")
    assert.ok(clock.has(5_000), "SIGKILL fires at CLOSE_MS (5 s)")
    clock.fire(4_000)
    assert.deepEqual(signals, ["SIGTERM"])
    clock.fire(5_000)
    assert.deepEqual(signals, ["SIGTERM", "SIGKILL"])
    child.emit("close", 0, null)
    assert.deepEqual(await stopping, { code: 0, signal: null })
  })

  // A request whose outcome is unknown is the core's REQUEST_UNCERTAIN, which the parent rejoins. The CHAT_ code is for a
  // worker that was stopped or died, which it does not.
  it("a request that outlives the parent-side deadline rejects with the core's REQUEST_UNCERTAIN and stops the worker", async t => {
    const clock = stubTimeouts(t)
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(reply(0, joinedRecord))
    await started.ready
    const heartbeat = started.request("heartbeat", BEAT)
    assert.ok(clock.has(22_000), "the request's deadline is 22 s")
    clock.fire(22_000)
    await assert.rejects(heartbeat, { code: "REQUEST_UNCERTAIN", operation: "heartbeat" })
    assert.equal(child.stdin.writableEnded, true, "the worker that missed its deadline is stopped")
  })

  it("a join that outlives the parent-side deadline is the same uncertain request", async t => {
    const clock = stubTimeouts(t)
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    assert.ok(clock.has(22_000), "the join's deadline is 22 s")
    clock.fire(22_000)
    await assert.rejects(started.ready, { code: "REQUEST_UNCERTAIN", operation: "join" })
  })

  it("a worker that exits with a request in flight settles it with the CHAT_ code, not the core's", async () => {
    const { child } = fakeChild()
    const started = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(reply(0, joinedRecord))
    await started.ready
    const heartbeat = started.request("heartbeat", BEAT)
    child.emit("close", 1, null)
    await assert.rejects(heartbeat, { code: "CHAT_REQUEST_UNCERTAIN", operation: "heartbeat" })
  })

  it("a failure description carries fixed codes only", () => {
    assert.equal(describeFailure(Object.assign(new Error("x"), { code: "CHAT_WORKER_REFUSED", operation: "join", workerCode: "STALE_INSTANCE" })),
      "join:CHAT_WORKER_REFUSED:STALE_INSTANCE")
    assert.equal(describeFailure(Object.assign(new Error("x"), { code: "CHAT_WORKER_REFUSED", workerCode: "SYNTHETIC_LEAK" })), "CHAT_WORKER_REFUSED")
    assert.equal(describeFailure(new Error("secret text")), "CHAT_LIFECYCLE_FAILED")
    assert.equal(describeFailure(Object.assign(new Error("x"), { code: "REQUEST_UNCERTAIN", operation: "heartbeat; rm -rf" })), "REQUEST_UNCERTAIN")
  })

  // The handler is installed first, so the error is never unhandled, and the missing pipes are a start failure.
  for (const missing of ["stdin", "stdout"]) {
    it(`a spawn with no ${missing} that then emits an error is a start failure, and the error is handled`, async () => {
      const child = pipelessChild(missing)
      const spawnImpl = () => {
        process.nextTick(() => child.emit("error", Object.assign(new Error("spawn EMFILE"), { code: "EMFILE" })))
        return child
      }
      const started = startWorker(config, identity, { spawnImpl }) // does not throw
      await assert.rejects(started.ready, { code: "CHAT_WORKER_UNAVAILABLE", operation: "join" })
      await new Promise(resolve => setImmediate(resolve)) // the error event is emitted, and nothing is unhandled
      assert.equal(child.listenerCount("error"), 1)
      assert.deepEqual(await started.closed, { code: null, signal: null, started: false }) // it settles: no `close` event will come
      await assert.rejects(started.request("heartbeat", {}), { code: "CHAT_WORKER_CLOSED" })
      assert.deepEqual(await started.stop(), { code: null, signal: null, started: false }) // nothing to end
    })
  }

  runNativeTests(it, label, joinedRecord)
  if (receipts) runReceiptsTests(it, startWorker, describeFailure, cancelsReceipts)
}

// Issue #350: which program is the worker. Each test copies the package's lib/, so the test alone decides what lib/native holds.
function runNativeTests(it, label, joinedRecord) {
  // As the pack step names it, from uname itself: the package asks Node.
  const uname = option => execFileSync("uname", [option], { encoding: "utf8" }).trim()
  const NAME = `sessionyard-session-${uname("-s")}-${uname("-m")}`
  const SCRIPT = "#!/nonexistent/interpreter\n" // a program that the operating system refuses to start

  // `spawnImpl` answers the start of the program.
  async function installed(t, { name = NAME, mode = 0o755, content = SCRIPT, arrange = () => {}, spawnImpl }) {
    const root = realpathSync(mkdtempSync(join(tmpdir(), "acw-")))
    t.after(() => rmSync(root, { recursive: true, force: true }))
    const native = join(root, "lib", "native")
    const program = join(native, name)
    cpSync(fileURLToPath(new URL(`../${label}/lib`, import.meta.url)), join(root, "lib"), { recursive: true })
    rmSync(native, { recursive: true, force: true })
    mkdirSync(native)
    writeFileSync(join(root, "package.json"), '{"type":"module"}')
    writeFileSync(program, content)
    chmodSync(program, mode)
    arrange(program)
    const { startWorker, describeFailure } = await import(pathToFileURL(join(root, "lib", "worker.js")).href)
    const calls = []
    const start = () => startWorker({ ...config, directory: root }, identity, {
      spawnImpl: (command, args, options) => { calls.push({ command, args, options }); return spawnImpl(command, args, options) },
    })
    return { root, program, calls, start, describeFailure }
  }
  const turn = () => new Promise(resolve => setImmediate(resolve))

  it("the program for this system and machine is the worker", async t => {
    const { child, frames } = fakeChild()
    const f = await installed(t, { spawnImpl: () => child })
    const started = f.start()
    await turn()
    assert.deepEqual(f.calls, [{ command: f.program, args: ["worker"], options: { cwd: f.root, env: {}, stdio: ["pipe", "pipe", "ignore"] } }])
    assert.deepEqual(frames.map(({ op, boot_id }) => [op, boot_id]), [["join", identity.bootId]])
    child.stdout.write(reply(0, joinedRecord))
    assert.deepEqual(await started.ready, joinedRecord)
  })

  // Nothing starts, and the code is the one that turns chat off. The description names the missing program.
  for (const [name, setup] of [
    ["the program is missing", { arrange: program => rmSync(program) }],
    ["the program is a link", { arrange: program => { renameSync(program, `${program}.real`); symlinkSync(`${program}.real`, program) } }],
    ["the program is a directory", { arrange: program => { rmSync(program); mkdirSync(program) } }],
    ["the program has no execute permission", { mode: 0o644 }],
    ["only the program of another machine exists", { name: `sessionyard-session-${uname("-s")}-other` }],
    ["only the program of another system exists", { name: `sessionyard-session-Other-${uname("-m")}` }],
  ]) {
    it(`there is no worker when ${name}`, async t => {
      const f = await installed(t, { ...setup, spawnImpl: () => assert.fail("nothing starts") })
      assert.throws(f.start, error => {
        assert.deepEqual([error.code, error.operation], ["CHAT_WORKER_UNAVAILABLE", "join"])
        assert.equal(f.describeFailure(error), "join:CHAT_WORKER_UNAVAILABLE, lib/native has no usable sessionyard-session program for this system")
        return true
      })
      assert.deepEqual(f.calls, [])
    })
  }

  it("a program that the operating system refuses to start is a start failure, and nothing else starts", async t => {
    const f = await installed(t, { spawnImpl: spawn })
    const started = f.start()
    await assert.rejects(started.ready, { code: "CHAT_WORKER_UNAVAILABLE", operation: "join" })
    await started.closed
    assert.equal(f.calls.length, 1)
  })

  it("a start that throws is the same start failure", async t => {
    const f = await installed(t, { spawnImpl: () => { throw Object.assign(new Error("spawn ENOMEM"), { code: "ENOMEM" }) } })
    assert.throws(f.start, { code: "CHAT_WORKER_UNAVAILABLE", operation: "join" })
    assert.equal(f.calls.length, 1)
  })

  for (const [name, end, code] of [
    ["exits", child => child.emit("close", 1, null), "CHAT_REQUEST_UNCERTAIN"],
    ["emits an error", child => child.emit("error", new Error("kill EPERM")), "CHAT_WORKER_UNAVAILABLE"],
  ]) {
    it(`a worker that started and then ${name} is a failed worker: nothing else starts for that join`, async t => {
      const { child } = fakeChild()
      const f = await installed(t, { spawnImpl: () => child })
      const started = f.start()
      end(child)
      await assert.rejects(started.ready, { code })
      child.emit("close", 1, null)
      await started.closed
      await turn()
      assert.equal(f.calls.length, 1)
    })
  }

  it("a real native process gets no variable of the harness", async t => {
    if (/\s/.test(process.execPath)) return t.skip("the program needs an interpreter path without whitespace")
    process.env.AGENT_CHAT_SYNTHETIC_CREDENTIAL = "synthetic"
    t.after(() => { delete process.env.AGENT_CHAT_SYNTHETIC_CREDENTIAL })
    const f = await installed(t, {
      spawnImpl: spawn,
      content: `#!${process.execPath}
import { createInterface } from "node:readline"
createInterface({ input: process.stdin }).on("line", line => {
  process.stdout.write(JSON.stringify({ id: JSON.parse(line).id, result: { env: Object.keys(process.env).filter(name => name !== "__CF_USER_TEXT_ENCODING"), argv: process.argv.slice(2) } }) + "\\n")
})
`,
    })
    const started = f.start()
    t.after(() => started.stop()) // a failed check must not leave the child, which keeps this process open
    // macOS adds a variable of its own to every process, which the program leaves out.
    assert.deepEqual(await started.ready, { env: [], argv: ["worker"] })
    assert.deepEqual(await started.stop(), { code: 0, signal: null })
    assert.deepEqual(f.calls.map(({ command }) => command), [f.program])
  })
}

// Issue #130: sender receipts are two more operations of the same worker. Issue #175: a receipts request is the only one a
// signal may end, and only a worker whose join reply lists the capability is signalled: one without the handler would die
// of SIGUSR1. A cancel signals at once and again every few milliseconds until the answer is read, and the answer comes back
// as any other frame, so a cancel changes nothing about what the module reads.
function runReceiptsTests(it, startWorker, describeFailure, cancelsReceipts) {
  const CANCEL_JOINED = { session_id: "s", instance_id: "i", room_id: "r", host: "h", harness: "synthetic", instance_file: "/tmp/s.json", capabilities: ["receipts-cancel"] }
  const CANCEL_MARK = { receipts: ["aaaaaaaa-aaaa-4aaa-8aaa-000000000001"] }

  // A joined worker whose child records the signals it is sent.
  async function signalled(joined = CANCEL_JOINED, tickerOptions = {}) {
    const { child, frames } = fakeChild()
    const kills = []
    const timers = ticker(tickerOptions)
    child.kill = signal => { kills.push(signal) }
    const started = startWorker(config, identity, {
      spawnImpl: () => child, setIntervalImpl: timers.setIntervalImpl, clearIntervalImpl: timers.clearIntervalImpl,
    })
    child.stdout.write(reply(0, joined))
    assert.deepEqual(await started.ready, joined, "the join reply is the worker's, whatever keys it carries")
    return { child, frames, kills, timers, worker: started }
  }

  // A frame carries only the fields the worker reads, an answer comes back as the worker gave it (a refusal is an answer,
  // not a failure) and the worker goes on serving.
  it("the receipts operations are sent as the worker's frames and answer as the worker did", async () => {
    const { child, frames } = fakeChild()
    const worker = startWorker(config, identity, { spawnImpl: () => child })
    child.stdout.write(reply(0, { ...CANCEL_JOINED, capabilities: undefined }))
    await worker.ready
    const ids = ["aaaaaaaa-aaaa-4aaa-8aaa-000000000001", "aaaaaaaa-aaaa-4aaa-8aaa-000000000002"]
    const feed = worker.request("receipts")
    assert.deepEqual(frames.at(-1), { op: "receipts", id: 1 })
    child.stdout.write(reply(1, { receipts: [], muted: false }))
    assert.deepEqual(await feed, { receipts: [], muted: false })
    const mark = worker.request("receipts_delivered", { receipts: ids })
    assert.deepEqual(frames.at(-1), { op: "receipts_delivered", receipts: ids, id: 2 })
    child.stdout.write(reply(2, { delivered: ids }))
    assert.deepEqual(await mark, { delivered: ids })
    const refused = worker.request("receipts")
    child.stdout.write(reply(3, { refused: "SERVICE_UNAVAILABLE" }))
    assert.deepEqual(await refused, { refused: "SERVICE_UNAVAILABLE" })
    const next = worker.request("heartbeat", { state: { native_state: "busy", stopped: false, plan_mode: false } })
    child.stdout.write(reply(4, {}))
    assert.deepEqual(await next, {})
  })

  it("a failure of a receipts operation names the operation, and no other label", () => {
    for (const operation of ["receipts", "receipts_delivered"]) {
      assert.equal(describeFailure(Object.assign(new Error("x"), { code: "REQUEST_UNCERTAIN", operation })), `${operation}:REQUEST_UNCERTAIN`)
    }
    assert.equal(describeFailure(Object.assign(new Error("x"), { code: "REQUEST_UNCERTAIN", operation: "receipts; rm -rf" })), "REQUEST_UNCERTAIN")
  })

  it("a worker is signalled only when its join reply lists the capability", () => {
    assert.equal(cancelsReceipts({ capabilities: ["receipts-cancel"] }), true)
    assert.equal(cancelsReceipts({ capabilities: ["something-else", "receipts-cancel"] }), true)
    for (const joined of [undefined, null, {}, { capabilities: null }, { capabilities: [] }, { capabilities: ["something-else"] },
      { capabilities: "receipts-cancel" }, { capabilities: { "receipts-cancel": true } }]) {
      assert.equal(cancelsReceipts(joined), false, JSON.stringify(joined))
    }
  })

  it("cancel signals at once and starts one repeat for each receipts request in flight, and the answer is read as any other", async () => {
    const { child, kills, timers, worker } = await signalled()
    const feed = worker.request("receipts")
    worker.cancel()
    worker.cancel()
    assert.deepEqual(kills, ["SIGUSR1"], "one signal at once, however often it is asked")
    assert.equal(timers.live().length, 1, "and one repeat for the request")
    child.stdout.write(reply(1, { refused: "CLI_INTERRUPTED" }))
    assert.deepEqual(await feed, { refused: "CLI_INTERRUPTED" })
    assert.equal(timers.live().length, 0, "the answer ends the repeat")
    const mark = worker.request("receipts_delivered", CANCEL_MARK)
    worker.cancel()
    assert.deepEqual(kills, ["SIGUSR1", "SIGUSR1"], "the next receipts request is signalled on its own")
    child.stdout.write(reply(2, { refused: "CLI_INTERRUPTED" }))
    assert.deepEqual(await mark, { refused: "CLI_INTERRUPTED" })
    const next = worker.request("heartbeat", BEAT)
    worker.cancel()
    timers.tick()
    child.stdout.write(reply(3, {}))
    assert.deepEqual(await next, {})
    assert.equal(kills.length, 2, "the request that is not a receipts request was not signalled")
    assert.equal(timers.live().length, 0)
  })

  // Issue #183. The worker drops a signal that lands after it answered one receipts request and before it read the next: it
  // cannot tell a late signal for the answered request from an early one for the next. So the signal is repeated every few
  // milliseconds until the answer is read: the first one the worker takes after it reads the request ends it.
  it("a cancel that the worker drops before it reads the request is repeated, and a repeat ends the request", async () => {
    const { child, kills, timers, worker } = await signalled()
    let read = false // the worker has read the retry: a signal from now on ends it
    child.kill = signal => {
      kills.push(signal)
      if (read) setImmediate(() => child.stdout.write(reply(2, { refused: "CLI_INTERRUPTED" })))
    }
    const first = worker.request("receipts_delivered", CANCEL_MARK)
    child.stdout.write(reply(1, { refused: "SERVICE_UNAVAILABLE" }))
    assert.deepEqual(await first, { refused: "SERVICE_UNAVAILABLE" })
    const retry = worker.request("receipts_delivered", CANCEL_MARK)
    worker.cancel() // before the worker reads the retry: dropped
    assert.deepEqual(kills, ["SIGUSR1"])
    assert.equal(timers.live().length, 1)
    assert.ok(timers.live()[0].ms > 0 && timers.live()[0].ms <= 10, "the repeat period is a few milliseconds")
    timers.tick() // still not read: dropped as well
    read = true
    timers.tick()
    assert.deepEqual(await retry, { refused: "CLI_INTERRUPTED" })
    assert.deepEqual(kills, ["SIGUSR1", "SIGUSR1", "SIGUSR1"])
    assert.equal(timers.live().length, 0, "the answer ends the repeat")
    const next = worker.request("receipts_delivered", CANCEL_MARK)
    timers.tick()
    assert.equal(kills.length, 3, "a request that is not cancelled is never signalled, the next mark included")
    child.stdout.write(reply(3, { delivered: CANCEL_MARK.receipts }))
    assert.deepEqual(await next, { delivered: CANCEL_MARK.receipts })
  })

  it("the repeat ends however the request ends: a protocol failure, a stop or the worker's exit", async () => {
    for (const end of ["protocol", "stop", "exit"]) {
      const { child, kills, timers, worker } = await signalled()
      const feed = worker.request("receipts")
      worker.cancel()
      assert.equal(timers.live().length, 1, end)
      if (end === "protocol") child.stdout.write(reply(7, {}))
      else if (end === "stop") void worker.stop()
      else child.emit("close", 1, null)
      assert.ok((await settledNow(feed)).error instanceof Error, end)
      assert.equal(timers.live().length, 0, end)
      timers.tick()
      assert.deepEqual(kills, ["SIGUSR1"], end)
    }
  })

  it("cancel signals nothing while no request is in flight, during the join, or for a request that is not a receipts request", async () => {
    const { child } = fakeChild()
    const kills = []
    child.kill = signal => { kills.push(signal) }
    const worker = startWorker(config, identity, { spawnImpl: () => child })
    worker.cancel() // the join is in flight, and no capability is known yet
    assert.deepEqual(kills, [])
    child.stdout.write(reply(0, CANCEL_JOINED))
    await worker.ready
    worker.cancel() // nothing in flight
    let id = 1
    for (const [op, fields] of [["heartbeat", BEAT], ["status", {}], ["pending", {}], ["claim", { messages: [] }],
      ["settle", { result: { outcome: "handed" } }], ["end", {}]]) {
      const request = worker.request(op, fields)
      worker.cancel()
      child.stdout.write(reply(id, {}))
      id += 1
      await request
    }
    assert.deepEqual(kills, [])
  })

  // A repeat names its request: one that fires after the answer was read, as a timer that was due when it was cleared can,
  // signals nothing, neither while no request is in flight nor during the next one.
  it("a repeat that fires after the answer was read signals nothing", async () => {
    const { child, kills, timers, worker } = await signalled(CANCEL_JOINED, { clearKeeps: true })
    const feed = worker.request("receipts")
    worker.cancel()
    child.stdout.write(reply(1, { refused: "CLI_INTERRUPTED" }))
    assert.deepEqual(await feed, { refused: "CLI_INTERRUPTED" })
    timers.tick()
    const next = worker.request("heartbeat", BEAT)
    timers.tick()
    assert.deepEqual(kills, ["SIGUSR1"], "only the cancel itself")
    child.stdout.write(reply(2, {}))
    assert.deepEqual(await next, {})
  })

  it("cancel signals nothing once the answer has been read", async () => {
    const { child, kills, worker } = await signalled()
    const feed = worker.request("receipts")
    child.stdout.write(reply(1, { receipts: [], muted: false }))
    await feed
    worker.cancel()
    assert.deepEqual(kills, [])
  })

  for (const [name, capabilities] of [["no capabilities", undefined], ["an empty list", []], ["another name", ["something-else"]],
    ["a string", "receipts-cancel"], ["null", null]]) {
    it(`a worker whose join reply has ${name} is never signalled: it would die of the signal`, async () => {
      const joined = { ...CANCEL_JOINED, capabilities }
      if (capabilities === undefined) delete joined.capabilities
      const { child, kills, worker } = await signalled(joined)
      const feed = worker.request("receipts")
      worker.cancel()
      assert.deepEqual(kills, [])
      child.stdout.write(reply(1, { receipts: [], muted: false }))
      assert.deepEqual(await feed, { receipts: [], muted: false })
    })
  }

  it("a cancel while the answer is read in pieces changes nothing: one frame answers the request, and the next is served", async () => {
    const { child, kills, timers, worker } = await signalled()
    const feed = worker.request("receipts")
    const frame = reply(1, { refused: "CLI_INTERRUPTED" })
    child.stdout.write(frame.slice(0, 9))
    worker.cancel()
    child.stdout.write(frame.slice(9, 24))
    worker.cancel()
    child.stdout.write(frame.slice(24))
    assert.deepEqual(await feed, { refused: "CLI_INTERRUPTED" })
    assert.deepEqual(kills, ["SIGUSR1"])
    assert.equal(timers.live().length, 0, "the whole frame ended the repeat")
    const next = worker.request("heartbeat", BEAT)
    child.stdout.write(reply(2, {}))
    assert.deepEqual(await next, {})
  })

  it("a signal that cannot be delivered is not a failure of the worker or of the request", async () => {
    const { child, worker } = await signalled()
    child.kill = () => { throw new Error("gone") }
    const feed = worker.request("receipts")
    worker.cancel()
    child.stdout.write(reply(1, { refused: "CLI_INTERRUPTED" }))
    assert.deepEqual(await feed, { refused: "CLI_INTERRUPTED" })
  })

  it("cancel signals nothing to a worker that is stopping", async () => {
    const { child, kills, worker } = await signalled()
    const feed = worker.request("receipts")
    const stopping = worker.stop()
    worker.cancel()
    assert.deepEqual(kills, [])
    assert.equal((await settledNow(feed)).error?.code, "CHAT_REQUEST_UNCERTAIN")
    child.emit("close", 0, null)
    await stopping
    worker.cancel()
    assert.deepEqual(kills, [])
  })
}
