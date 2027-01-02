import test from "node:test"
import assert from "node:assert/strict"
import { execFileSync, spawn } from "node:child_process"
import { createHash } from "node:crypto"
import { once } from "node:events"
import { chmodSync, closeSync, constants, copyFileSync, existsSync, fchmodSync, fstatSync, linkSync, mkdirSync, mkdtempSync, openSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, symlinkSync, utimesSync, writeFileSync } from "node:fs"
import net from "node:net"
import { tmpdir } from "node:os"
import { basename, dirname, join } from "node:path"
import { processStartTime } from "../lib/process.js"
import { openWake, wakeDirectory } from "../lib/wake.js"
const WAITER_SOURCE = new URL("../scripts/wait.js", import.meta.url)
const EXPIRED = "SessionYard: idle waiter expired after continuous disconnect. Do not start the waiter again until asked.\n"

// The real waiter, started with the real command line, over a real socket. Only the receiver behind the socket is a double.
const predictable = `agent-chat-${process.geteuid()}`
const command = text => /CommandLine exactly `([^`]+)`/.exec(text)[1]

// A temp directory whose path has a space and a quote. `accept` gives the next link that a waiter opens.
async function place(t, { withState = false } = {}) {
  const temporary = mkdtempSync(join(tmpdir(), "acg w'"))
  const state = withState ? mkdtempSync(join(tmpdir(), "acg-state-")) : null
  if (state) chmodSync(state, 0o700)
  const links = []
  const takers = []
  const onWaiter = link => {
    if (takers.length) takers.shift()(link)
    else links.push(link)
    return new Promise(resolve => link.onClose(resolve))
  }
  const accept = () => (links.length ? Promise.resolve(links.shift()) : new Promise(resolve => takers.push(resolve)))
  t.after(() => {
    rmSync(temporary, { recursive: true, force: true })
    if (state) rmSync(state, { recursive: true, force: true })
  })
  const open = async (maxDisconnectedSeconds = 0) => {
    const wake = await openWake("conversation-1", onWaiter, temporary, state, maxDisconnectedSeconds)
    t.after(() => wake.close())
    return wake
  }
  return { temporary, state, accept, open }
}

function start(t, text) {
  const child = spawn("sh", ["-c", `exec ${command(text)}`], { env: { PATH: `${dirname(process.execPath)}:/usr/bin:/bin` }, stdio: ["ignore", "pipe", "pipe"] })
  const out = { stdout: "", stderr: "", ended: once(child, "close") }
  child.stdout.on("data", chunk => { out.stdout += chunk })
  child.stderr.on("data", chunk => { out.stderr += chunk })
  t.after(() => child.kill("SIGKILL"))
  return out
}

test("the command starts the waiter from its private copy, and the wake ends it with one fixed line", { timeout: 20_000 }, async t => {
  const w = await place(t)
  const wake = await w.open()
  const directory = wakeDirectory(w.temporary)
  assert.match(basename(directory), /^agent-chat-[0-9a-f]{12}$/)
  assert.notEqual(basename(directory), predictable)
  assert.equal(statSync(directory).mode & 0o777, 0o700)
  for (const name of readdirSync(directory)) assert.equal(statSync(join(directory, name)).mode & 0o777, 0o600, name)
  assert.match(wake.text, /IsDaemon true and WaitMsBeforeAsync 500/)
  const waiter = start(t, wake.text)
  const link = await w.accept()
  await link.send("wake")
  assert.deepEqual(await waiter.ended, [0, null])
  assert.match(waiter.stdout, /^SessionYard: a message is waiting\.[^\n]*\n$/)
  assert.equal(waiter.stderr, "")
})

test("a waiter whose link closes says nothing and connects to the next receiver", { timeout: 30_000 }, async t => {
  const w = await place(t)
  const first = await w.open()
  const waiter = start(t, first.text)
  const link = await w.accept()
  first.close()
  link.close()
  await new Promise(resolve => setTimeout(resolve, 1_500)) // one failed connect, with no socket there
  assert.equal(waiter.stdout, "")
  await w.open()
  await (await w.accept()).send("wake")
  assert.deepEqual(await waiter.ended, [0, null])
  assert.equal(waiter.stderr, "")
})

test("a directory that is a link or open to others gives no wake", async t => {
  const w = await place(t)
  const directory = wakeDirectory(w.temporary)
  mkdirSync(directory)
  chmodSync(directory, 0o755)
  await assert.rejects(w.open(), { code: "CHAT_SOCKET_DIRECTORY" })
  rmSync(directory, { recursive: true })
  mkdirSync(join(w.temporary, "elsewhere"), { mode: 0o700 })
  symlinkSync(join(w.temporary, "elsewhere"), directory)
  await assert.rejects(w.open(), { code: "CHAT_SOCKET_DIRECTORY" })
  assert.deepEqual(readdirSync(join(w.temporary, "elsewhere")), [])
})

test("pre-creating the predictable uid path does not block openWake", async t => {
  const w = await place(t)
  const planted = join(w.temporary, predictable)
  mkdirSync(planted, { mode: 0o755 })
  const wake = await w.open()
  const directory = wakeDirectory(w.temporary)
  assert.notEqual(directory, planted)
  assert.match(basename(directory), /^agent-chat-[0-9a-f]{12}$/)
  assert.equal(statSync(directory).mode & 0o777, 0o700)
  assert.match(wake.text, /wait\.js/)
})

test("stateDirectory persists wake.id and rejects unsafe token files", async t => {
  const w = await place(t, { withState: true })
  const first = await w.open()
  const firstDir = wakeDirectory(w.temporary, w.state)
  const fd = openSync(join(w.state, "wake.id"), constants.O_RDONLY | constants.O_NOFOLLOW)
  try {
    assert.equal(fstatSync(fd).mode & 0o777, 0o600)
    assert.match(readFileSync(fd, "utf8").trim(), /^[0-9a-f]{12}$/)
  } finally { closeSync(fd) }
  first.close()
  const second = await w.open()
  assert.equal(wakeDirectory(w.temporary, w.state), firstDir)
  second.close()

  for (const kind of ["symlink", "hardlink", "mode", "oversize"]) {
    const c = await place(t, { withState: true })
    const target = join(c.state, "target")
    const token = join(c.state, "wake.id")
    if (kind === "symlink" || kind === "hardlink") {
      writeFileSync(target, `${"a".repeat(12)}\n`, { mode: 0o600, flag: "wx" })
      if (kind === "symlink") symlinkSync(target, token)
      else linkSync(target, token)
    } else if (kind === "mode") {
      const loose = openSync(token, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o644)
      try { fchmodSync(loose, 0o644); writeFileSync(loose, `${"a".repeat(12)}\n`) } finally { closeSync(loose) }
    } else {
      writeFileSync(token, `${"a".repeat(40)}\n`, { mode: 0o600, flag: "wx" })
    }
    await assert.rejects(c.open(), { code: "CHAT_SOCKET_DIRECTORY" })
  }
  for (const bad of ["", "not-a-token\n"]) {
    const c = await place(t, { withState: true })
    writeFileSync(join(c.state, "wake.id"), bad, { mode: 0o600, flag: "wx" })
    const wake = await c.open()
    const rfd = openSync(join(c.state, "wake.id"), constants.O_RDONLY | constants.O_NOFOLLOW)
    try { assert.match(readFileSync(rfd, "utf8").trim(), /^[0-9a-f]{12}$/) } finally { closeSync(rfd) }
    wake.close()
  }
})

test("symlink temp leaf resolves safely and stale locks recover cleanly", async t => {
  const w = await place(t, { withState: true })
  const linkTemp = `${w.temporary}-link`
  symlinkSync(w.temporary, linkTemp)
  t.after(() => rmSync(linkTemp, { force: true }))
  const viaLink = await openWake("conversation-s", () => {}, linkTemp, w.state)
  assert.equal(wakeDirectory(linkTemp, w.state), join(realpathSync.native(w.temporary), basename(wakeDirectory(linkTemp, w.state))))
  viaLink.close()
  for (const staleText of ["", "garbage", "999999 - dead-nonce\n"]) {
    const c = await place(t, { withState: true })
    const lockPath = join(c.state, "wake.lock")
    writeFileSync(lockPath, staleText, { mode: 0o600, flag: "wx" })
    const old = Date.now() / 1000 - 60
    utimesSync(lockPath, old, old)
    const wake = await c.open()
    wake.close()
    assert.equal(existsSync(lockPath), false)
  }
  const race = await place(t, { withState: true })
  writeFileSync(join(race.state, "wake.lock"), "999999 - dead-nonce\n", { mode: 0o600, flag: "wx" })
  const script = `import { openWake } from ${JSON.stringify(new URL("../lib/wake.js", import.meta.url).href)}; const w = await openWake(process.argv[1], () => {}, process.argv[2], process.argv[3]); process.stdout.write("OK\\n"); setTimeout(() => { w.close(); process.exit(0) }, 100)`
  const runChild = id => new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--input-type=module", "-e", script, id, race.temporary, race.state], { stdio: ["ignore", "pipe", "pipe"] })
    let out = "", err = ""
    child.stdout.on("data", d => { out += d }); child.stderr.on("data", d => { err += d })
    child.on("close", code => (code === 0 ? resolve(out.trim()) : reject(new Error(`${code}: ${err}`))))
  })
  assert.deepEqual(await Promise.all([runChild("r-a"), runChild("r-b")]), ["OK", "OK"])
  assert.equal(existsSync(wakeDirectory(race.temporary, race.state)), false)
  assert.equal(existsSync(join(race.state, "wake.lock")), false)
})

// The native receiver uses the same directory, and puts its program there.
test("the last close removes a directory with the native program, and runs no file of it", async t => {
  const w = await place(t, { withState: true })
  const ran = join(w.temporary, "ran")
  const wake = await w.open()
  const directory = wakeDirectory(w.temporary, w.state)
  const program = join(directory, "sessionyard-session")
  writeFileSync(program, "#!/bin/sh\n: > ../ran\n", { mode: 0o700 })
  assert.match(wake.text, /`node '/, "this receiver asks for its own waiter")
  wake.close()
  assert.deepEqual([existsSync(directory), existsSync(ran)], [false, false])

  for (const name of ["sessionyard-session", "sessionyard-session.1", "other"]) {
    const next = await w.open()
    mkdirSync(join(directory, name))
    next.close()
    assert.equal(existsSync(join(directory, name)), true, "what is no waiter file stays, and close does not throw")
    rmSync(directory, { recursive: true })
  }
})

test("a non-sticky world-writable temp directory gives no wake", async t => {
  const parent = mkdtempSync(join(tmpdir(), "acg-badtmp-"))
  t.after(() => rmSync(parent, { recursive: true, force: true }))
  chmodSync(parent, 0o777)
  await assert.rejects(openWake("conversation-1", () => {}, parent), { code: "CHAT_SOCKET_DIRECTORY" })
})

test("a 57-byte temp directory keeps the wake socket within 100 bytes", async t => {
  const base = mkdtempSync(join(tmpdir(), "acg-"))
  t.after(() => rmSync(base, { recursive: true, force: true }))
  const temp57 = join(base, "x".repeat(57 - Buffer.byteLength(base, "utf8") - 1))
  mkdirSync(temp57, { mode: 0o700 })
  const wake = await openWake("conversation-1", () => {}, temp57)
  t.after(() => wake.close())
  const directory = wakeDirectory(temp57)
  const socks = readdirSync(directory).filter(name => name.endsWith(".sock"))
  assert.equal(socks.length, 1)
  assert.match(socks[0], /^[0-9a-f]{12}\.sock$/)
  assert.equal(Buffer.byteLength(join(directory, socks[0]), "utf8"), 99)
  const temp59 = join(temp57, "y")
  mkdirSync(temp59, { mode: 0o700 })
  await assert.rejects(openWake("conversation-1", () => {}, temp59), { code: "CHAT_SOCKET_PATH" })
})

// The real wait.js copy with no receiver behind its socket, for the retirement cases.
function waiterCopy(t, id = "conversation-1") {
  const directory = mkdtempSync(join(tmpdir(), "acg-wait-"))
  const script = join(directory, "wait.js")
  copyFileSync(WAITER_SOURCE, script)
  const socket = join(directory, `${id}.sock`)
  t.after(() => rmSync(directory, { recursive: true, force: true }))
  const start = (...extra) => {
    const child = spawn(process.execPath, [script, id, ...extra], {
      env: { PATH: `${dirname(process.execPath)}:/usr/bin:/bin` }, stdio: ["ignore", "pipe", "pipe"],
    })
    const out = { child, stdout: "", stderr: "", ended: once(child, "close") }
    child.stdout.setEncoding("utf8").on("data", chunk => { out.stdout += chunk })
    child.stderr.setEncoding("utf8").on("data", chunk => { out.stderr += chunk })
    t.after(() => child.kill("SIGKILL"))
    return out
  }
  return { directory, script, socket, start }
}

test("a waiter retires after max_disconnected_seconds and writes its empty private marker", { timeout: 10_000 }, async t => {
  const w = waiterCopy(t)
  const waiter = w.start("1")
  assert.deepEqual(await waiter.ended, [0, null])
  assert.equal(waiter.stdout, EXPIRED)
  assert.equal(waiter.stderr, "")
  const info = statSync(`${w.socket}.expired`)
  assert.deepEqual([info.isFile(), info.size, info.mode & 0o777], [true, 0, 0o600])
})

test("a successful connection resets the disconnect time even without a wake", { timeout: 15_000 }, async t => {
  const w = waiterCopy(t)
  const server = net.createServer()
  const connections = []
  let accepted = 0
  const firstClosed = new Promise(resolve => { server.on("connection", socket => {
    accepted += 1
    connections.push(socket)
    socket.once("data", () => setTimeout(() => {
      socket.destroy()
      if (accepted === 1) resolve()
      if (accepted === 2) server.close()
    }, 1_100))
  }) })
  await new Promise(resolve => server.listen(w.socket, resolve))
  t.after(() => server.close())
  const waiter = w.start("1")
  await firstClosed
  await new Promise(resolve => setTimeout(resolve, 150))
  assert.equal(waiter.child.exitCode, null, "it did not expire right after a successful connection closed")
  assert.equal(waiter.stdout, "")
  assert.equal(existsSync(`${w.socket}.expired`), false)
  assert.deepEqual(await waiter.ended, [0, null])
  assert.equal(waiter.stdout, EXPIRED)
  assert.ok(accepted >= 2, `connections ${accepted}`)
  assert.equal(waiter.stderr, "")
  const info = statSync(`${w.socket}.expired`)
  assert.deepEqual([info.isFile(), info.size, info.mode & 0o777], [true, 0, 0o600])
})

test("a waiter rejects an invalid max_disconnected_seconds with no output", { timeout: 5_000 }, async t => {
  for (const value of ["-1", "abc", "1.5", "+1", ""]) {
    const w = waiterCopy(t)
    const waiter = w.start(value)
    assert.deepEqual(await waiter.ended, [0, null], value)
    assert.deepEqual([waiter.stdout, waiter.stderr, existsSync(`${w.socket}.expired`)], ["", "", false], value)
  }
})

test("the waiter command carries max_disconnected_seconds only when positive", async t => {
  const w = await place(t)
  const none = await w.open()
  assert.equal(command(none.text).endsWith("'"), true, command(none.text))
  assert.doesNotMatch(command(none.text), /\s\d+$/)
  const zero = await openWake("conversation-2", () => {}, w.temporary, w.state, 0)
  t.after(() => zero.close())
  assert.doesNotMatch(command(zero.text), /\s\d+$/)
  const timed = await openWake("conversation-3", () => {}, w.temporary, w.state, 30)
  t.after(() => timed.close())
  assert.match(command(timed.text), / \d+$/) // the id is the last quoted word; the limit follows
  assert.equal(command(timed.text).split(" ").at(-1), "30")
})

test("openWake consumes a retired waiter marker, and close preserves an unconsumed marker", async t => {
  const w = await place(t, { withState: true })
  const directory = wakeDirectory(w.temporary, w.state)
  const socket = join(directory, `${createHash("sha256").update("conversation-1").digest("hex").slice(0, 12)}.sock`)
  mkdirSync(directory, { mode: 0o700 })
  writeFileSync(`${socket}.expired`, "", { mode: 0o600, flag: "wx" })
  const wake = await w.open()
  assert.equal(wake.expired, true)
  assert.equal(existsSync(`${socket}.expired`), false)
  writeFileSync(`${socket}.expired`, "", { mode: 0o600, flag: "wx" })
  wake.close()
  assert.equal(existsSync(directory), true)
  assert.equal(existsSync(`${socket}.expired`), true)
  const next = await w.open()
  assert.equal(next.expired, true)
  assert.equal(existsSync(`${socket}.expired`), false)
})

test("receiver close with a disconnected TTL waiter keeps a marker-writable directory", { timeout: 15_000 }, async t => {
  const w = await place(t, { withState: true })
  const first = await w.open(1)
  first.armed()
  const waiter = start(t, first.text)
  first.close()
  const directory = wakeDirectory(w.temporary, w.state)
  assert.equal(existsSync(directory), true)
  assert.deepEqual(await waiter.ended, [0, null])
  assert.equal(waiter.stdout, EXPIRED)
  const socket = join(directory, `${createHash("sha256").update("conversation-1").digest("hex").slice(0, 12)}.sock`)
  const info = statSync(`${socket}.expired`)
  assert.deepEqual([info.isFile(), info.size, info.mode & 0o777], [true, 0, 0o600])
  const next = await w.open(1)
  assert.equal(next.expired, true)
  assert.equal(existsSync(`${socket}.expired`), false)
  assert.equal(existsSync(socket.replace(/\.sock$/, ".ttl")), false)
  next.close()
  assert.equal(existsSync(directory), false)
})

test("receiver close keeps an unconsumed TTL expiry marker for the next receiver", async t => {
  const w = await place(t, { withState: true })
  const wake = await w.open(30)
  wake.armed()
  const directory = wakeDirectory(w.temporary, w.state)
  const socket = join(directory, `${createHash("sha256").update("conversation-1").digest("hex").slice(0, 12)}.sock`)
  writeFileSync(`${socket}.expired`, "", { mode: 0o600, flag: "wx" })
  wake.close()
  assert.equal(existsSync(directory), true)
  assert.equal(existsSync(`${socket}.expired`), true)
  const next = await w.open(30)
  assert.equal(next.expired, true)
  assert.equal(existsSync(`${socket}.expired`), false)
  assert.equal(existsSync(socket.replace(/\.sock$/, ".ttl")), false)
  next.close()
  assert.equal(existsSync(directory), false)
})

test("receiver close removes the TTL handoff once the limit is disabled", async t => {
  const w = await place(t, { withState: true })
  const timed = await w.open(30)
  timed.armed()
  const directory = wakeDirectory(w.temporary, w.state)
  const socket = join(directory, `${createHash("sha256").update("conversation-1").digest("hex").slice(0, 12)}.sock`)
  const ttl = socket.replace(/\.sock$/, ".ttl")
  timed.close()
  assert.equal(existsSync(ttl), true)
  const plain = await openWake("conversation-1", () => {}, w.temporary, w.state, 0)
  t.after(() => plain.close())
  assert.equal(existsSync(ttl), false)
  plain.close()
  assert.equal(existsSync(directory), false)
})

test("an armed waiter that never connects is cleanable after its lease expires", async t => {
  const w = await place(t, { withState: true })
  const timed = await w.open(30)
  timed.armed()
  const directory = wakeDirectory(w.temporary, w.state)
  const socket = join(directory, `${createHash("sha256").update("conversation-1").digest("hex").slice(0, 12)}.sock`)
  const ttl = socket.replace(/\.sock$/, ".ttl")
  timed.close()
  assert.equal(existsSync(ttl), true)
  writeFileSync(ttl, "0\n", { mode: 0o600 })
  const next = await w.open(30)
  assert.equal(existsSync(ttl), false)
  next.close()
  assert.equal(existsSync(directory), false)
})

test("a waiter expiry replaces a hard-linked marker without truncating the linked file", { timeout: 10_000 }, async t => {
  const w = waiterCopy(t)
  const victim = join(w.directory, "victim")
  writeFileSync(victim, "keep me")
  linkSync(victim, `${w.socket}.expired`)
  const waiter = w.start("1")
  assert.deepEqual(await waiter.ended, [0, null])
  assert.equal(readFileSync(victim, "utf8"), "keep me")
  const info = statSync(`${w.socket}.expired`)
  assert.deepEqual([info.isFile(), info.size, info.mode & 0o777, info.nlink], [true, 0, 0o600, 1])
})

test("a waiter expiry replaces a planted FIFO marker without blocking", { timeout: 10_000, skip: process.platform === "win32" }, async t => {
  const w = waiterCopy(t)
  execFileSync("mkfifo", [`${w.socket}.expired`])
  const waiter = w.start("1")
  assert.deepEqual(await waiter.ended, [0, null])
  assert.equal(waiter.stdout, EXPIRED)
  const info = statSync(`${w.socket}.expired`)
  assert.deepEqual([info.isFile(), info.size, info.mode & 0o777], [true, 0, 0o600])
})

test("concurrent opens and close share wake.id and keep active directory until last close", async t => {
  const w = await place(t, { withState: true })
  const [first, second] = await Promise.all([
    openWake("conversation-a", () => {}, w.temporary, w.state),
    openWake("conversation-b", () => {}, w.temporary, w.state),
  ])
  const directory = wakeDirectory(w.temporary, w.state)
  assert.equal(readdirSync(directory).filter(name => name.endsWith(".sock")).length, 2)
  const opening = openWake("conversation-c", () => {}, w.temporary, w.state)
  first.close()
  assert.equal(existsSync(directory), true)
  const third = await opening
  assert.equal(wakeDirectory(w.temporary, w.state), directory)
  assert.equal(existsSync(join(directory, "wait.js")), true)
  second.close()
  const lockPath = join(w.state, "wake.lock")
  writeFileSync(lockPath, `${process.pid} ${processStartTime(process.pid) ?? "-"}\n`, { mode: 0o600, flag: "wx" })
  third.close()
  assert.equal(existsSync(directory), true)
  rmSync(lockPath)
  const fourth = await openWake("conversation-d", () => {}, w.temporary, w.state)
  assert.equal(wakeDirectory(w.temporary, w.state), directory)
  fourth.close()
  assert.equal(existsSync(directory), false)
})
