import test from "node:test"
import assert from "node:assert/strict"
import { cpSync, mkdirSync, mkdtempSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { pathToFileURL } from "node:url"
import { builtProgram, copyPackage } from "../../shared/package-copy.mjs"
import { HOST_TOKEN, startServer, uuid } from "../../shared/scripted-server.mjs"

// The extension with its real worker process, against a scripted server (#350). A copy of the package holds the program
// AGENT_CHAT_TEST_WORKER=<program>, by default the one that this checkout has built.
const WORKER = process.env.AGENT_CHAT_TEST_WORKER ?? builtProgram("pi")

test(`a session joins, gets a message and ends with ${WORKER}`, { timeout: 60_000 }, async t => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "acr-")))
  const server = await startServer("pi")
  t.after(() => { server.close(); rmSync(root, { recursive: true, force: true }) })
  const own = join(root, "package")
  cpSync(WORKER, copyPackage("pi", own))
  const state = join(root, "s")
  mkdirSync(state, { mode: 0o700 })
  const python = join(root, "python") // for the CLI only: the extension never starts it, and it does not exist
  const file = join(root, "chat.json")
  writeFileSync(file, JSON.stringify({ chatEnabled: true, directory: state, serverOrigin: server.origin, hostToken: HOST_TOKEN, python }), { mode: 0o600 })

  const handlers = new Map()
  const sent = []
  const notices = []
  const emit = (name, ...args) => (handlers.get(name) ?? []).map(handler => handler(...args))
  const pi = {
    on: (name, handler) => handlers.set(name, [...(handlers.get(name) ?? []), handler]),
    registerCommand() {},
    sendMessage(payload) {
      sent.push(payload)
      queueMicrotask(() => emit("message_start", { message: { ...payload, role: "custom" } }))
    },
  }
  const ctx = {
    mode: "tui", signal: undefined, isIdle: () => true,
    sessionManager: { getSessionId: () => "native-1", getSessionName: () => "synthetic" },
    ui: { notify: text => notices.push(text), setStatus() {} },
  }
  const { default: extension } = await import(pathToFileURL(join(own, "extensions", "sessionyard.js")).href)
  extension(pi, { env: { AGENT_CHAT_PI_CONFIG: file } })
  let ended = false
  const shutdown = () => { ended = true; return Promise.all(emit("session_shutdown", { reason: "quit" }, ctx)) }
  t.after(() => ended || shutdown()) // a failed test leaves no worker
  emit("session_start", {}, ctx)
  await server.until(() => server.of("register").length === 1, "the join")
  assert.equal(server.instances[0].native, "native-1")
  await server.until(() => server.of("heartbeat").length > 0, "the first heartbeat")
  assert.deepEqual(readdirSync(state), [`${server.instances[0].boot}.json`])

  server.queue(1)
  emit("input", { source: "interactive" }, ctx) // a person's prompt lets the package deliver
  emit("before_agent_start", { messageType: "user" }, ctx)
  emit("message_start", { message: { role: "assistant", content: [] } }, ctx)
  await server.until(() => server.of("settle").length === 1, "the settlement", 30_000)
  assert.deepEqual(server.of("claim").map(({ sent }) => sent.messages), [[uuid(101)]])
  assert.deepEqual(server.of("settle")[0].sent, { outcome: "handed", reason: null })
  assert.equal(sent.length, 1)
  assert.match(sent[0].content, /"history_after":"1001"/)

  await shutdown()
  assert.deepEqual([server.of("register").length, server.of("end").length], [1, 1])
  assert.deepEqual(readdirSync(state), [], "the record is gone")
  assert.ok(notices.every(text => !text.includes("stopped")), notices.join("\n"))
  assert.equal(server.instances[0].live, false)
})
