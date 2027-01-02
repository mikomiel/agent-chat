// The loader tests that every package shares are in integrations/shared/config-suite.mjs, which runs them
// against this package's lib/config.js. This file adds the keys only Pi takes, harness
// and planEntries.
import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { loadConfig } from "../lib/config.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("pi", {
  loadConfig,
  env: "AGENT_CHAT_PI_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["idleReleaseSeconds", "noticeBodies", "harness", "toolRoute", "planEntries", "forgeHosts"],
})

const base = {
  chatEnabled: true,
  directory: "/tmp/agent-chat-state",
  serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token",
  python: "/usr/bin/python3",
}

function withConfig(value, mode = 0o600) {
  const dir = mkdtempSync(join(tmpdir(), "sessionyard-config-"))
  const file = join(dir, "chat.json")
  try {
    writeFileSync(file, JSON.stringify(value))
    chmodSync(file, mode)
    return loadConfig({ AGENT_CHAT_PI_CONFIG: file })
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

// The harness key may only name this package (#250 decision 4 asks whether to keep it).
test("harness is optional and takes exactly pi", () => {
  assert.deepEqual(withConfig({ ...base, harness: "pi" }), { ...base, harness: "pi" })
  for (const harness of ["claude", "Pi", "", null, true, ["pi"]]) {
    assert.equal(withConfig({ ...base, harness }), null, JSON.stringify(harness))
  }
})

// Issue #163: `planEntries` is one optional key. Every malformed shape keeps chat off, as every other config error does.
const item = { customType: "example-orchestrator", field: "phase", values: ["planning", "planned"] }

test("planEntries is optional and a valid list is returned as written", () => {
  assert.equal(withConfig(base).planEntries, undefined)
  const one = [item]
  assert.deepEqual(withConfig({ ...base, planEntries: one }), { ...base, planEntries: one })
  const many = Array.from({ length: 8 }, (_, index) => ({ customType: `example-${index}`, field: "on", values: [true, "yes"] }))
  assert.deepEqual(withConfig({ ...base, planEntries: many }), { ...base, planEntries: many })
  const edge = [{ customType: "t".repeat(128), field: "f", values: Array.from({ length: 16 }, (_, index) => `v${index}`) }]
  assert.deepEqual(withConfig({ ...base, planEntries: edge }), { ...base, planEntries: edge })
  // 128 characters outside the Basic Multilingual Plane are 256 UTF-16 code units: the limit counts characters.
  const wide = [{ customType: "\u{1F600}".repeat(128), field: "f", values: ["on"] }]
  assert.deepEqual(withConfig({ ...base, planEntries: wide }), { ...base, planEntries: wide })
})

test("any malformed planEntries keeps chat off", () => {
  const bad = {
    "not an array": item,
    "a string": "example-orchestrator",
    null: null,
    "an empty array": [],
    "nine items": Array.from({ length: 9 }, () => item),
    "an item that is not an object": ["example-orchestrator"],
    "a null item": [null],
    "an array item": [[item]],
    "a missing customType": [{ field: "phase", values: ["planning"] }],
    "a missing field": [{ customType: "example-orchestrator", values: ["planning"] }],
    "a missing values": [{ customType: "example-orchestrator", field: "phase" }],
    "an extra key": [{ ...item, extra: true }],
    "an empty customType": [{ ...item, customType: "" }],
    "a customType over 128 characters": [{ ...item, customType: "t".repeat(129) }],
    "a customType over 128 wide characters": [{ ...item, customType: "\u{1F600}".repeat(129) }],
    "a customType that is not a string": [{ ...item, customType: 1 }],
    "an empty field": [{ ...item, field: "" }],
    "a field that is not a string": [{ ...item, field: ["phase"] }],
    "empty values": [{ ...item, values: [] }],
    "values that are not an array": [{ ...item, values: "planning" }],
    "seventeen values": [{ ...item, values: Array.from({ length: 17 }, (_, index) => `v${index}`) }],
    "a number value": [{ ...item, values: ["planning", 1] }],
    "a null value": [{ ...item, values: [null] }],
    "an object value": [{ ...item, values: [{}] }],
    "an array value": [{ ...item, values: [["planning"]] }],
    "one bad item among good ones": [item, { ...item, values: [] }],
  }
  for (const [name, planEntries] of Object.entries(bad)) assert.equal(withConfig({ ...base, planEntries }), null, name)
})

test("a valid planEntries does not open the key set", () => {
  assert.equal(withConfig({ ...base, planEntries: [item], planFlag: true }), null)
})
