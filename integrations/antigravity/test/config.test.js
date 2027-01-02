// The loader tests are shared: integrations/shared/config-suite.mjs runs them against this package's lib/config.js.
import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { loadConfig } from "../lib/config.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("antigravity", {
  loadConfig,
  env: "AGENT_CHAT_ANTIGRAVITY_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["idleReleaseSeconds", "noticeBodies", "toolRoute", "idleWaiterMaxDisconnectedSeconds"],
})

test("antigravity: idleWaiterMaxDisconnectedSeconds takes a non-negative integer only", () => {
  const dir = mkdtempSync(join(tmpdir(), "ac-ag-waiterttl-"))
  const file = join(dir, "chat.json")
  const base = {
    chatEnabled: true,
    directory: "/tmp/agent-chat-state",
    serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token",
    python: "/usr/bin/python3",
  }
  const load = value => {
    writeFileSync(file, JSON.stringify({ ...base, idleWaiterMaxDisconnectedSeconds: value }))
    chmodSync(file, 0o600)
    return loadConfig({ AGENT_CHAT_ANTIGRAVITY_CONFIG: file })
  }
  try {
    for (const value of [0, 1, 3600]) {
      assert.deepEqual(load(value), { ...base, idleWaiterMaxDisconnectedSeconds: value })
    }
    for (const value of [-1, 0.5, "3600", null, true, {}]) {
      assert.equal(load(value), null, JSON.stringify(value))
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test("antigravity: idleWake takes a boolean only", () => {
  const dir = mkdtempSync(join(tmpdir(), "ac-ag-idlewake-"))
  const file = join(dir, "chat.json")
  const base = {
    chatEnabled: true,
    directory: "/tmp/agent-chat-state",
    serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token",
    python: "/usr/bin/python3",
  }
  const load = record => {
    writeFileSync(file, JSON.stringify(record))
    chmodSync(file, 0o600)
    return loadConfig({ AGENT_CHAT_ANTIGRAVITY_CONFIG: file })
  }
  try {
    for (const idleWake of [true, false]) {
      assert.deepEqual(load({ ...base, idleWake }), { ...base, idleWake })
    }
    for (const idleWake of ["false", "true", 1, 0, null, {}]) {
      assert.equal(load({ ...base, idleWake }), null, JSON.stringify(idleWake))
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
