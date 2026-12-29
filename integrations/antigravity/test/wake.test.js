import test from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { once } from "node:events"
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, rmSync, statSync, symlinkSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join } from "node:path"
import { openWake, wakeDirectory } from "../lib/wake.js"

// The real waiter, started with the real command line, over a real socket. Only the receiver behind the socket is a double.
const own = "wake"
const command = text => /CommandLine exactly `([^`]+)`/.exec(text)[1]

// A temp directory whose path has a space and a quote. `accept` gives the next link that a waiter opens.
async function place(t) {
  const temporary = mkdtempSync(join(tmpdir(), "acg w'"))
  const directory = join(temporary, own)
  const links = []
  const takers = []
  const onWaiter = link => {
    if (takers.length) takers.shift()(link)
    else links.push(link)
    return new Promise(resolve => link.onClose(resolve))
  }
  const accept = () => (links.length ? Promise.resolve(links.shift()) : new Promise(resolve => takers.push(resolve)))
  t.after(() => rmSync(temporary, { recursive: true, force: true }))
  const open = async () => {
    const wake = await openWake("conversation-1", onWaiter, directory)
    t.after(() => wake.close())
    return wake
  }
  return { temporary, directory, accept, open }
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
  const directory = join(w.temporary, own)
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
  const directory = join(w.temporary, own)
  mkdirSync(directory)
  chmodSync(directory, 0o755)
  await assert.rejects(w.open(), { code: "CHAT_SOCKET_DIRECTORY" })
  rmSync(directory, { recursive: true })
  mkdirSync(join(w.temporary, "elsewhere"), { mode: 0o700 })
  symlinkSync(join(w.temporary, "elsewhere"), directory)
  await assert.rejects(w.open(), { code: "CHAT_SOCKET_DIRECTORY" })
  assert.deepEqual(readdirSync(join(w.temporary, "elsewhere")), [])
})

test("wakeDirectory picks a private XDG_RUNTIME_DIR or falls back to HOME state, never /tmp", t => {
  const root = mkdtempSync(join(tmpdir(), "acg-xdg-"))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const runtime = join(root, "run")
  const home = join(root, "home")
  const link = join(root, "run-link")
  const longDir = join(root, "x".repeat(90))
  mkdirSync(runtime, { mode: 0o700 })
  chmodSync(runtime, 0o700)
  mkdirSync(home, { mode: 0o700 })
  mkdirSync(longDir, { mode: 0o700 })
  chmodSync(longDir, 0o700)
  symlinkSync(runtime, link)
  assert.equal(wakeDirectory({ XDG_RUNTIME_DIR: runtime, HOME: home }), join(runtime, "agent-chat"))
  const fallback = join(home, ".local", "state", "agent-chat", "antigravity")
  assert.equal(wakeDirectory({ HOME: home }), fallback)
  assert.equal(wakeDirectory({ XDG_RUNTIME_DIR: link, HOME: home }), fallback)
  assert.equal(wakeDirectory({ XDG_RUNTIME_DIR: longDir, HOME: home }), fallback)
  chmodSync(runtime, 0o755)
  assert.equal(wakeDirectory({ XDG_RUNTIME_DIR: runtime, HOME: home }), fallback)
})
