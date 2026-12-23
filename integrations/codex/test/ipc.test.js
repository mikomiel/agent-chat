// The transport tests are shared: integrations/shared/ipc-suite.mjs runs them against this package's lib/ipc.js. The tests
// here cover what only this package has: the trust rule for the state directory and the socket (lib/trust.js).
import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, lstatSync, mkdirSync, mkdtempSync, readdirSync, realpathSync, symlinkSync } from "node:fs"
import net from "node:net"
import { tmpdir } from "node:os"
import { join } from "node:path"
import * as ipc from "../lib/ipc.js"
import { processStartTime } from "../lib/process.js"
import { trustedSocket } from "../lib/trust.js"
import { baseDirectory, cleanup, directoryFor, fastClock, privateDirectory, runIpcSuite } from "../../shared/ipc-suite.mjs"

const { assertPrivateDirectory, connect, connectOrStart, paths, serve } = ipc

runIpcSuite("codex", ipc, { longestDirectory: 75, moduleUrl: new URL("../lib/ipc.js", import.meta.url), processStartTime })

// `lstat` looks through a link when the name ends in a separator or in a `.` name, so a symlinked state directory is refused on
// the name without those endings: the config's `directory` spelled `link/` is the same link as `link`.
test("a symlinked state directory is refused however its name ends: `link/`, `link//` and `link/.` are the link too", () => {
  const dir = realpathSync(privateDirectory())
  try {
    const real = join(dir, "real")
    mkdirSync(real, { mode: 0o700 })
    chmodSync(real, 0o700)
    symlinkSync(real, join(dir, "link"))
    for (const spelled of ["real", "real/", "real//"]) assert.equal(assertPrivateDirectory(`${dir}/${spelled}`), real, `${spelled} is the directory itself`)
    for (const spelled of ["link", "link/", "link//", "link/."]) {
      assert.throws(() => assertPrivateDirectory(`${dir}/${spelled}`), { code: "CHAT_SOCKET_DIRECTORY" }, spelled)
    }
  } finally { cleanup(dir) }
})

// ---- a client trusts the path to the receiver before it connects ------------------------------------------------------

// A private state directory that sits below `parentMode`, the way an operator might have put it.
function nested(parentMode) {
  const root = mkdtempSync(join(tmpdir(), "acc-"))
  const parent = join(root, "p")
  mkdirSync(parent)
  chmodSync(parent, parentMode)
  const state = join(parent, "s")
  mkdirSync(state, { mode: 0o700 })
  chmodSync(state, 0o700)
  return { root, state }
}

test("the state directory must also sit below directories that nobody else can change", () => {
  for (const mode of [0o777, 0o775, 0o757]) {
    const { root, state } = nested(mode)
    try {
      assert.throws(() => assertPrivateDirectory(state), { code: "CHAT_SOCKET_DIRECTORY" }, mode.toString(8))
    } finally { cleanup(root) }
  }
  for (const mode of [0o700, 0o755, 0o1777]) {
    const { root, state } = nested(mode)
    try { assertPrivateDirectory(state) } finally { cleanup(root) }
  }
})

test("a client never connects to a socket below a directory that others can change, or to one that another user owns", async () => {
  const { root, state } = nested(0o777)
  const dir = privateDirectory()
  const served = []
  let handled = 0
  try {
    for (const where of [paths(state, "session-1").socket, paths(dir, "session-1").socket]) {
      served.push(await serve(where, async (_first, link) => { handled += 1; await link.send({ ok: true }) }))
    }
    await assert.rejects(connect(paths(state, "session-1").socket), { code: "CHAT_SOCKET_UNTRUSTED" }, "a directory that others can write")
    const other = path => trustedSocket(path, {
      refuse: "CHAT_SOCKET_UNTRUSTED",
      lstat: target => { const info = lstatSync(target); return target.endsWith(".sock") ? Object.create(info, { uid: { value: process.geteuid() + 1 } }) : info },
    })
    await assert.rejects(connect(paths(dir, "session-1").socket, { trust: other }), { code: "CHAT_SOCKET_UNTRUSTED" }, "a socket of another user")
    assert.equal(handled, 0, "neither receiver was ever connected to")
    const link = await connect(paths(dir, "session-1").socket) // control: the same socket, trusted, is reachable
    assert.deepEqual(await link.call({ hello: 1 }, 2000), { ok: true })
    assert.equal(handled, 1, "and it was asked")
    link.close()
  } finally { for (const listener of served) listener.close(); cleanup(root); cleanup(dir) }
})

test("an untrusted socket is not an absent one: no receiver is started on top of it", async () => {
  const { root, state } = nested(0o777)
  let started = 0
  const listener = await serve(paths(state, "session-1").socket, async (_first, link) => { await link.send({ ok: true }) })
  try {
    await assert.rejects(connectOrStart(paths(state, "session-1"), { start: () => { started += 1 }, ...fastClock() }), { code: "CHAT_SOCKET_UNTRUSTED" })
    assert.equal(started, 0)
  } finally { listener.close(); cleanup(root) }
})


// ---- the state directory is resolved once, and a socket path must fit a Unix socket -------------------------------------

test("the state directory check returns the canonical path, and a link above the directory is resolved, not kept", () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acc-")))
  try {
    const real = join(root, "real")
    mkdirSync(real)
    chmodSync(real, 0o755) // not left to the umask: 002 would make it group-writable, which the check refuses
    symlinkSync(real, join(root, "via"))
    const state = join(real, "s")
    mkdirSync(state, { mode: 0o700 })
    chmodSync(state, 0o700)
    assert.equal(assertPrivateDirectory(state), state, "a directory that is already canonical comes back as it is")
    const through = assertPrivateDirectory(join(root, "via", "s"))
    assert.equal(through, state, "spelled through a link above it, it comes back as the real path")
    assert.ok(paths(through, "session-1").socket.startsWith(`${state}/`) && paths(through, "session-1").lock.startsWith(`${state}/`))
    chmodSync(real, 0o777) // the real chain is not safe: refused, whatever the spelling
    assert.throws(() => assertPrivateDirectory(join(root, "via", "s")), { code: "CHAT_SOCKET_DIRECTORY" })
    assert.throws(() => assertPrivateDirectory(state), { code: "CHAT_SOCKET_DIRECTORY" })
  } finally { cleanup(root) }
})

test("a socket path of 103 bytes is served and connected to, and one of 104 is neither: nothing is connected to, nothing is created", async t => {
  const base = baseDirectory()
  const fits = directoryFor(base, 103, "serve-ok.sock")
  const over = directoryFor(base, 104, "serve-ok.sock")
  if (!fits || !over) return t.skip("the temporary directory leaves no room for a path of this length")
  let accepted = 0
  const raw = net.createServer(socket => { accepted += 1; socket.destroy() })
  const listening = await new Promise(resolve => { raw.once("error", () => resolve(false)); raw.listen(over.socket, () => resolve(true)) })
  const listener = await serve(fits.socket, async (_first, link) => { await link.send({ ok: true }) })
  try {
    const link = await connect(fits.socket)
    assert.deepEqual(await link.call({ hello: 1 }, 2000), { ok: true }, "103 bytes work end to end")
    link.close()
    await assert.rejects(connect(over.socket), { code: "CHAT_SOCKET_UNTRUSTED" }, "104 bytes are refused")
    await new Promise(resolve => setTimeout(resolve, 50))
    assert.equal(accepted, 0, `${listening ? "a socket that was listening there" : "nothing"} was never connected to`)
    const attempt = await serve(over.socket, async () => {}).then(late => { late.close(); return null }, error => error)
    assert.equal(attempt?.code, "CHAT_SOCKET_PATH", "and no receiver listens on it")
    assert.deepEqual(readdirSync(over.directory).filter(name => name.endsWith(".bind")), [], "its bind lock was released")
  } finally { listener.close(); raw.close(); cleanup(base) }
})
