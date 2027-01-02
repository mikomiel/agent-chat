// The loader tests that every package shares are in integrations/shared/config-suite.mjs, which runs them
// against this package's lib/config.js. This file adds what only Codex has: the appServer and codexProgram keys and the trust
// check of the way to the record.
import test from "node:test"
import assert from "node:assert/strict"
import { chmodSync, lstatSync, mkdirSync, mkdtempSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { appServerPath, CODEX_CHAT_CONFIG_ENV, HARNESS, loadConfig } from "../lib/config.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

const ENV = "AGENT_CHAT_CODEX_CONFIG"
runConfigSuite("codex", {
  loadConfig,
  env: ENV,
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["noticeBodies", "appServer", "toolRoute", "idleReleaseSeconds", "codexProgram", "forgeHosts"],
})

const base = {
  chatEnabled: true,
  directory: "/tmp/agent-chat-state",
  serverOrigin: "https://chat.example",
  hostToken: "synthetic-host-token",
  python: "/usr/bin/python3",
}

function fixture(value, mode = 0o600, text) {
  const dir = mkdtempSync(join(tmpdir(), "sessionyard-config-"))
  const file = join(dir, "chat.json")
  writeFileSync(file, text ?? JSON.stringify(value))
  chmodSync(file, mode)
  return { dir, file }
}

function withConfig(value, mode = 0o600) {
  const { dir, file } = fixture(value, mode)
  try { return loadConfig({ [ENV]: file }) }
  finally { rmSync(dir, { recursive: true, force: true }) }
}

test("the variable name and the harness are the documented ones", () => {
  assert.equal(CODEX_CHAT_CONFIG_ENV, ENV)
  assert.equal(HARNESS, "codex")
})

test("the optional appServer is a unix:// absolute path and nothing else", () => {
  const socket = "unix:///tmp/sessionyard-app-server.sock"
  assert.equal(withConfig({ ...base, appServer: socket }).appServer, socket)
  for (const bad of ["unix://relative.sock", "unix://", "ws://127.0.0.1:1", "http://127.0.0.1:1", "/tmp/a.sock", "unix:///tmp/a\u0000b", "", 7, null]) {
    assert.equal(withConfig({ ...base, appServer: bad }), null, String(bad))
  }
})

test("the optional codexProgram is an absolute path and nothing else", () => {
  assert.equal(withConfig({ ...base, codexProgram: "/usr/local/bin/codex" }).codexProgram, "/usr/local/bin/codex")
  for (const bad of ["codex", "./codex", "~/codex", "/tmp/a\u0000b", "", 7, null, ["/usr/bin/codex"]]) {
    assert.equal(withConfig({ ...base, codexProgram: bad }), null, String(bad))
  }
})

test("appServerPath returns the socket path or null", () => {
  assert.equal(appServerPath("unix:///tmp/a.sock"), "/tmp/a.sock")
  assert.equal(appServerPath("unix://a.sock"), null)
  assert.equal(appServerPath(undefined), null)
})

// The way to the record is checked as the socket directories are (lib/trust.js): every directory on it is owned by the user or
// root, and nobody else can write to it unless it is sticky. Otherwise another user could replace an entry on the way and point
// the lookup at another private record of this user. The record's own name, and its directory's, are not followed; a link
// further up is resolved and the directories it reaches are judged.
function nested(mode = 0o700) {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "sessionyard-config-")))
  const dir = join(root, "d")
  mkdirSync(dir)
  chmodSync(dir, mode)
  const file = join(dir, "chat.json")
  writeFileSync(file, JSON.stringify(base))
  chmodSync(file, 0o600)
  return { root, dir, file }
}

test("a record in a private directory below private and sticky ones loads", () => {
  const { root, file } = nested()
  try { assert.deepEqual(loadConfig({ [ENV]: file }), base) }
  finally { rmSync(root, { recursive: true, force: true }) }
})

test("a record whose own name holds U+FFFD is refused, though its directory is private; the same record by a valid name loads", () => {
  const { root, dir, file } = nested()
  try {
    const lossy = join(dir, "\uFFFD.json")
    renameSync(file, lossy)
    assert.equal(loadConfig({ [ENV]: lossy }), null)
    renameSync(lossy, file)
    assert.deepEqual(loadConfig({ [ENV]: file }), base, "control: the same record by a valid name loads")
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test("a record below a group- or world-writable directory that is not sticky is refused", () => {
  for (const mode of [0o770, 0o707, 0o777]) {
    const { root, file } = nested(mode)
    try { assert.equal(loadConfig({ [ENV]: file }), null, mode.toString(8)) }
    finally { rmSync(root, { recursive: true, force: true }) }
  }
  const { root, file } = nested(0o1777) // sticky: others cannot rename or remove what the user owns there, as for sockets
  try { assert.deepEqual(loadConfig({ [ENV]: file }), base) }
  finally { rmSync(root, { recursive: true, force: true }) }
})

test("a record below a directory that another user owns is refused", () => {
  const { root, dir, file } = nested()
  const other = process.geteuid() + 1
  const lstat = path => { const info = lstatSync(path); return path === dir ? Object.create(info, { uid: { value: other } }) : info }
  try {
    assert.equal(loadConfig({ [ENV]: file }, ENV, { lstat }), null)
    assert.deepEqual(loadConfig({ [ENV]: file }, ENV, { lstat: lstatSync }), base, "control: the same record through the real lstat")
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test("a record whose directory is a symlink is refused; a link further up is resolved and judged", () => {
  const { root, dir, file } = nested()
  try {
    symlinkSync(dir, join(root, "via"))
    assert.equal(loadConfig({ [ENV]: join(root, "via", "chat.json") }), null, "the record's own directory is a link")
    mkdirSync(join(dir, "inner"), { mode: 0o700 })
    chmodSync(join(dir, "inner"), 0o700)
    writeFileSync(join(dir, "inner", "chat.json"), JSON.stringify(base))
    chmodSync(join(dir, "inner", "chat.json"), 0o600)
    assert.deepEqual(loadConfig({ [ENV]: join(root, "via", "inner", "chat.json") }), base, "a link above it is resolved")
    chmodSync(dir, 0o777)
    assert.equal(loadConfig({ [ENV]: join(root, "via", "inner", "chat.json") }), null, "and the directory it reaches is judged")
    assert.equal(loadConfig({ [ENV]: file }), null)
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test("a record swapped for another private record between the check and the open is refused", () => {
  const { root, dir, file } = nested()
  const decoy = join(dir, "decoy.json")
  writeFileSync(decoy, JSON.stringify({ ...base, hostToken: "decoy-token" }))
  chmodSync(decoy, 0o600)
  let swapped = false
  const lstat = path => {
    const info = lstatSync(path)
    if (path === file && !swapped) { swapped = true; renameSync(decoy, file) } // right after the record was looked at
    return info
  }
  try {
    assert.equal(loadConfig({ [ENV]: file }, ENV, { lstat }), null)
    assert.equal(swapped, true)
    assert.equal(loadConfig({ [ENV]: file }).hostToken, "decoy-token", "control: the swapped-in record itself is a valid one")
  } finally { rmSync(root, { recursive: true, force: true }) }
})

test("a directory swapped between the check of the way and the look at the record is refused", () => {
  const { root, dir, file } = nested()
  let swapped = false
  let looks = 0
  const lstat = path => {
    const info = lstatSync(path)
    // The directory is looked at twice before the record: as a name (is it a link?), then in the walk from the root. The
    // swap comes right after the walk judged it.
    if (path === dir && ++looks === 2) {
      swapped = true
      renameSync(dir, join(root, "old"))
      mkdirSync(dir, { mode: 0o700 })
      writeFileSync(file, JSON.stringify({ ...base, hostToken: "decoy-token" }))
      chmodSync(file, 0o600)
    }
    return info
  }
  try {
    assert.equal(loadConfig({ [ENV]: file }, ENV, { lstat }), null)
    assert.equal(swapped, true)
    assert.equal(loadConfig({ [ENV]: file }).hostToken, "decoy-token", "control: the swapped-in record itself is a valid one")
  } finally { rmSync(root, { recursive: true, force: true }) }
})

// An alias on the way to the record (team/profile -> real) is followed only when the directory that holds it is one that nobody
// else can change: in one that its group can write, the alias could be repointed at another private record of the user.
test("a record reached through an alias in a directory that its group can write is refused; in a private one it loads", () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "sessionyard-config-")))
  try {
    for (const name of ["team", "real", "real/cfg"]) { mkdirSync(join(root, name)); chmodSync(join(root, name), 0o700) }
    writeFileSync(join(root, "real", "cfg", "chat.json"), JSON.stringify(base))
    chmodSync(join(root, "real", "cfg", "chat.json"), 0o600)
    symlinkSync(join(root, "real"), join(root, "team", "profile"))
    const aliased = join(root, "team", "profile", "cfg", "chat.json")
    assert.deepEqual(loadConfig({ [ENV]: aliased }), base, "the alias in a private directory")
    chmodSync(join(root, "team"), 0o770)
    assert.equal(loadConfig({ [ENV]: aliased }), null, "the same alias in a directory that its group can write")
    assert.deepEqual(loadConfig({ [ENV]: join(root, "real", "cfg", "chat.json") }), base, "control: the record by its own path")
  } finally { rmSync(root, { recursive: true, force: true }) }
})
