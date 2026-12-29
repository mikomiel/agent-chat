import test from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { once } from "node:events"
import {
  chmodSync,
  closeSync,
  constants,
  existsSync,
  fchmodSync,
  fstatSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  openSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs"
import { tmpdir } from "node:os"
import { basename, dirname, join } from "node:path"
import { openWake, wakeDirectory } from "../lib/wake.js"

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
  const open = async () => {
    const wake = await openWake("conversation-1", onWaiter, temporary, state)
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
  assert.match(waiter.stdout, /^Agent Chat: a message is waiting\.[^\n]*\n$/)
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
  const tokenPath = join(w.state, "wake.id")
  const fd = openSync(tokenPath, constants.O_RDONLY | constants.O_NOFOLLOW)
  try {
    assert.equal(fstatSync(fd).mode & 0o777, 0o600)
    assert.match(readFileSync(fd, "utf8").trim(), /^[0-9a-f]{12}$/)
  } finally {
    closeSync(fd)
  }
  first.close()
  const second = await w.open()
  assert.equal(wakeDirectory(w.temporary, w.state), firstDir)
  second.close()

  const sym = await place(t, { withState: true })
  const symTarget = join(sym.state, "target")
  writeFileSync(symTarget, `${"a".repeat(12)}\n`, { mode: 0o600, flag: "wx" })
  symlinkSync(symTarget, join(sym.state, "wake.id"))
  await assert.rejects(sym.open(), { code: "CHAT_SOCKET_DIRECTORY" })

  const hard = await place(t, { withState: true })
  const hardTarget = join(hard.state, "target")
  writeFileSync(hardTarget, `${"a".repeat(12)}\n`, { mode: 0o600, flag: "wx" })
  linkSync(hardTarget, join(hard.state, "wake.id"))
  await assert.rejects(hard.open(), { code: "CHAT_SOCKET_DIRECTORY" })

  const loose = await place(t, { withState: true })
  const looseFd = openSync(join(loose.state, "wake.id"), constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o644)
  try {
    fchmodSync(looseFd, 0o644)
    writeFileSync(looseFd, `${"a".repeat(12)}\n`)
  } finally {
    closeSync(looseFd)
  }
  await assert.rejects(loose.open(), { code: "CHAT_SOCKET_DIRECTORY" })

  const bad = await place(t, { withState: true })
  writeFileSync(join(bad.state, "wake.id"), "not-a-token\n", { mode: 0o600, flag: "wx" })
  await assert.rejects(bad.open(), { code: "CHAT_SOCKET_DIRECTORY" })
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
  const pad = "x".repeat(57 - Buffer.byteLength(base, "utf8") - 1)
  const temp57 = join(base, pad)
  mkdirSync(temp57, { mode: 0o700 })
  assert.equal(Buffer.byteLength(temp57, "utf8"), 57)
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

test("concurrent first-time openWake calls share the created wake directory", async t => {
  const w = await place(t, { withState: true })
  const [first, second] = await Promise.all([
    openWake("conversation-a", () => {}, w.temporary, w.state),
    openWake("conversation-b", () => {}, w.temporary, w.state),
  ])
  const directory = wakeDirectory(w.temporary, w.state)
  assert.equal(readdirSync(directory).filter(name => name.endsWith(".sock")).length, 2)
  first.close()
  assert.equal(existsSync(directory), true)
  second.close()
  assert.equal(existsSync(directory), false)
})
