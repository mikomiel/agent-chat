// The transport tests are shared: integrations/shared/ipc-suite.mjs runs them against this package's lib/ipc.js.
import assert from "node:assert/strict"
import { chmodSync, mkdirSync, mkdtempSync, realpathSync, rmSync, symlinkSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import * as ipc from "../lib/ipc.js"
import { processStartTime } from "../lib/process.js"
import { runIpcSuite } from "../../shared/ipc-suite.mjs"

const { assertPrivateDirectory, connect, connectOrStart, paths, serve } = ipc

runIpcSuite("antigravity", ipc, { longestDirectory: 66, moduleUrl: new URL("../lib/ipc.js", import.meta.url), processStartTime })

test("assertPrivateDirectory resolves canonical paths and rejects unsafe ancestors", () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acag-")))
  try {
    const real = join(root, "real")
    mkdirSync(real)
    chmodSync(real, 0o755)
    symlinkSync(real, join(root, "via"))
    const state = join(real, "s")
    mkdirSync(state, { mode: 0o700 })
    chmodSync(state, 0o700)
    assert.equal(assertPrivateDirectory(state), state)
    assert.equal(assertPrivateDirectory(join(root, "via", "s")), state)
    chmodSync(real, 0o777)
    assert.throws(() => assertPrivateDirectory(join(root, "via", "s")), { code: "CHAT_SOCKET_DIRECTORY" })
    assert.throws(() => assertPrivateDirectory(state), { code: "CHAT_SOCKET_DIRECTORY" })
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test("connect and connectOrStart refuse sockets under untrusted ancestors", async () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acag-")))
  const parent = join(root, "open")
  const state = join(parent, "s")
  mkdirSync(parent)
  chmodSync(parent, 0o777)
  mkdirSync(state, { mode: 0o700 })
  chmodSync(state, 0o700)
  const where = paths(state, "session-1")
  let handled = 0
  let started = 0
  const listener = await serve(where.socket, async (_first, link) => { handled += 1; await link.send({ ok: true }) })
  try {
    await assert.rejects(connect(where.socket), { code: "CHAT_SOCKET_UNTRUSTED" })
    await assert.rejects(
      connectOrStart(where, { start: () => { started += 1 }, sleep: async () => {}, mono: () => Date.now(), startMs: 50 }),
      { code: "CHAT_SOCKET_UNTRUSTED" },
    )
    assert.equal(handled, 0)
    assert.equal(started, 0)
  } finally { listener.close(); rmSync(root, { recursive: true, force: true }) }
})
