// The loader tests that every package shares are in integrations/shared/config-suite.mjs, which runs them
// against this package's lib/config.js. DeepSeek's own key is `mcpUrl`, tested below.
import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, fstatSync, mkdtempSync, openSync, closeSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { loadConfig } from "../lib/config.js"
import { readerFor } from "../lib/config-core.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("deepseek", {
  loadConfig,
  env: "AGENT_CHAT_DEEPSEEK_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["idleReleaseSeconds", "noticeBodies", "toolRoute"],
})

test("deepseek: mcpUrl is optional and takes an http or https URL", () => {
  const record = {
    chatEnabled: true, directory: "/tmp/agent-chat-state", serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token", python: "/usr/bin/python3",
  }
  const dir = mkdtempSync(join(tmpdir(), "agent-chat-config-"))
  const file = join(dir, "chat.json")
  const load = mcpUrl => {
    writeFileSync(file, JSON.stringify({ ...record, mcpUrl }), { mode: 0o600 })
    return loadConfig({ AGENT_CHAT_DEEPSEEK_CONFIG: file })
  }
  try {
    for (const url of ["https://mcp.example.invalid/mcp", "http://127.0.0.1:8080/mcp"]) assert.equal(load(url)?.mcpUrl, url)
    assert.deepEqual(load(undefined), record, "absent")
    for (const url of ["", "mcp.example.invalid/mcp", "file:///tmp/mcp", "https://", true, null, {}]) {
      assert.equal(load(url), null, JSON.stringify(url))
    }
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

// The core is byte-identical in every package that ships it, so its own contract is tested once, here.
test("deepseek: readerFor takes only the shared optional keys and lets no own key replace a required or shared one", () => {
  assert.equal(typeof readerFor(["noticeBodies", "toolRoute"]), "function")
  assert.equal(typeof readerFor([], { delivery: value => typeof value === "boolean" }), "function")
  for (const shared of [["delivery"], ["toolroute"], ["chatEnabled"], ["noticeBodies", "appServer"]]) {
    assert.throws(() => readerFor(shared), TypeError, JSON.stringify(shared))
  }
  for (const key of ["chatEnabled", "directory", "serverOrigin", "hostToken", "python", "noticeBodies", "toolRoute"]) {
    assert.throws(() => readerFor([], { [key]: () => true }), TypeError, key)
  }
  assert.throws(() => readerFor([], { delivery: true }), TypeError)
})

test("deepseek: a reader's locate hook must return the file to open; anything else, or a throw, keeps chat off", () => {
  const record = {
    chatEnabled: true,
    directory: "/tmp/agent-chat-state",
    serverOrigin: "https://chat.example",
    hostToken: "synthetic-host-token",
    python: "/usr/bin/python3",
  }
  const dir = mkdtempSync(join(tmpdir(), "agent-chat-config-"))
  const file = join(dir, "chat.json")
  try {
    writeFileSync(file, JSON.stringify(record))
    chmodSync(file, 0o600)
    const descriptor = openSync(file, "r")
    const { dev, ino } = fstatSync(descriptor)
    closeSync(descriptor)
    const read = readerFor([])
    assert.deepEqual(read(file), record, "control: no hook")
    assert.deepEqual(read(file, () => ({ path: file, dev, ino })), record, "control: the hook names the file")
    assert.deepEqual(read(join(dir, "named.json"), () => ({ path: file, dev, ino })), record, "the hook's path")
    assert.equal(read(file, () => ({ path: file, dev, ino: ino + 1 })), null, "another identity")
    for (const located of [null, undefined, false, 0, "", file, {}, { path: 1, dev, ino }, { dev, ino }]) {
      assert.equal(read(file, () => located), null, JSON.stringify(located) ?? String(located))
    }
    assert.equal(read(file, () => { throw new Error("untrusted") }), null, "a throw")
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
