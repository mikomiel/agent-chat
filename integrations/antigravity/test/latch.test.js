import test from "node:test"
import assert from "node:assert/strict"
import { spawnSync } from "node:child_process"
import { existsSync, lstatSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { basename, join } from "node:path"
import { configIdentity, isLatched, latchName, writeLatch } from "../lib/latch.js"
import { paths } from "../lib/ipc.js"

const A = "a".repeat(16)
const B = "b".repeat(16)

// A state directory and doubles for the processes: `running` maps each live pid to its start time.
function world(t, running = { 4242: "1000" }) {
  const root = mkdtempSync(join(tmpdir(), "acg-"))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const socketOf = id => paths(root, id).socket
  return {
    root, running, socketOf, socket: socketOf("conversation-1"),
    names: () => readdirSync(root),
    deps: { alive: pid => pid in running, startTime: pid => running[pid] ?? null },
  }
}

// Another implementation of the receiver must give the same values.
test("the marker name and the config identity match their fixed vector", () => {
  const stat = (path, options) => {
    assert.deepEqual([path, options], ["/synthetic/chat.json", { bigint: true }])
    return { dev: 66306n, ino: 131073n, size: 245n, ctimeNs: 1767225600123456789n }
  }
  const identity = configIdentity("/synthetic/chat.json", stat)
  assert.equal(identity, "e629ca428340214c")
  assert.equal(
    latchName(paths("/synthetic/state", "conversation-1").socket, 4242, "987654", identity),
    "antigravity-413055e0cb3a7c6d-4242-987654-e629ca428340214c.off",
  )
})

test("the config identity changes when the file is written again with the same content, and is null without a file", async t => {
  const { root } = world(t)
  const file = join(root, "chat.json")
  assert.equal(configIdentity(file), null)
  assert.equal(configIdentity(undefined), null)
  writeFileSync(file, "{}")
  const first = configIdentity(file)
  assert.match(first, /^[0-9a-f]{16}$/)
  assert.equal(configIdentity(file), first)
  await new Promise(resolve => setTimeout(resolve, 50))
  writeFileSync(file, "{}")
  assert.notEqual(configIdentity(file), first)
})

test("a marker is one empty private file, and writing it again succeeds", t => {
  const w = world(t)
  assert.equal(writeLatch(w.socket, 4242, "1000", A), true)
  assert.equal(writeLatch(w.socket, 4242, "1000", A), true)
  assert.deepEqual(w.names(), [`${basename(w.socket, ".sock")}-4242-1000-${A}.off`])
  const info = lstatSync(join(w.root, w.names()[0]))
  assert.deepEqual([info.mode & 0o777, info.size], [0o600, 0])
})

test("no marker is written without a start time, a config identity or a directory", t => {
  const w = world(t)
  assert.equal(writeLatch(w.socket, 4242, null, A), false)
  assert.equal(writeLatch(w.socket, 4242, "1000", null), false)
  assert.equal(writeLatch(join(w.root, "absent", basename(w.socket)), 4242, "1000", A), false)
  assert.deepEqual(w.names(), [])
})

test("a marker holds for its own process and config, and for another process while its own runs", t => {
  const w = world(t, { 4242: "1000", 5151: "2000" })
  assert.equal(isLatched(w.socket, 4242, A, w.deps), false, "no marker")
  writeLatch(w.socket, 4242, "1000", A)
  assert.equal(isLatched(w.socket, 4242, A, w.deps), true)
  assert.equal(isLatched(w.socket, 5151, B, w.deps), true)
  assert.equal(isLatched(w.socketOf("conversation-2"), 4242, A, w.deps), false, "another conversation")
  assert.equal(w.names().length, 1)
})

test("a config that was written again ends the latch, and removes the marker", t => {
  const w = world(t)
  writeLatch(w.socket, 4242, "1000", A)
  assert.equal(isLatched(w.socket, 4242, B, w.deps), false)
  assert.deepEqual(w.names(), [])
})

test("a marker of a process that is gone holds nothing and is removed, for every conversation", t => {
  const w = world(t, { 4242: "1000", 5151: "2000" })
  writeLatch(w.socket, 4243, "1000", A)
  writeLatch(w.socket, 5151, "1999", A)
  writeLatch(w.socketOf("conversation-2"), 4243, "1000", A)
  writeLatch(w.socketOf("conversation-2"), 4242, "1000", A)
  assert.equal(isLatched(w.socket, 5151, A, w.deps), false)
  assert.deepEqual(w.names(), [`${basename(w.socketOf("conversation-2"), ".sock")}-4242-1000-${A}.off`])
})

test("the real owner checks hold a marker of this process and drop one of an ended process", { skip: !existsSync("/proc/self/stat") }, async t => {
  const { processStartTime } = await import("../lib/process.js")
  const w = world(t)
  writeLatch(w.socket, process.pid, processStartTime(process.pid), A)
  assert.equal(isLatched(w.socket, process.pid, A), true)
  writeLatch(w.socketOf("conversation-2"), spawnSync(process.execPath, ["-e", ""]).pid, "1", A)
  assert.equal(isLatched(w.socketOf("conversation-2"), process.pid, A), false)
  assert.equal(w.names().length, 1)
})

test("any error while the markers are read holds nothing", t => {
  const w = world(t)
  const held = (socket, identity, deps) => {
    writeLatch(w.socket, 4242, "1000", A)
    return isLatched(socket, 4242, identity, { ...w.deps, ...deps })
  }
  assert.equal(held(w.socket, A, {}), true, "the control")
  assert.equal(held(join(w.root, "absent", basename(w.socket)), A, {}), false, "no directory")
  assert.equal(held(w.socket, null, {}), false, "no config identity")
  assert.equal(held(w.socket, A, { startTime: () => null }), false, "no start time")
  assert.equal(held(w.socket, A, { alive: () => { throw new Error("synthetic") } }), false, "a check that throws")
  // The receiver that starts now must not leave the old marker for the time after it.
  held(w.socket, A, { startTime: () => null })
  assert.deepEqual(w.names(), [])
})

test("a name that only resembles a marker holds nothing and stays", t => {
  const w = world(t)
  const base = basename(w.socket, ".sock")
  const names = [
    `${base}-4242-1000-${A}`, `${base}-4242-1000-${A}.off.bak`, `x${base}-4242-1000-${A}.off`, `${base}-4242-1000-${A.slice(1)}.off`,
    `${base}-4242-1000-${"A".repeat(16)}.off`, `${base}-4242--${A}.off`, `${base}-04242-1000-${A}.off`, `${base}.lock`,
  ].sort()
  for (const name of names) writeFileSync(join(w.root, name), "")
  assert.equal(isLatched(w.socket, 4242, A, w.deps), false)
  assert.deepEqual(w.names().sort(), names)
})
