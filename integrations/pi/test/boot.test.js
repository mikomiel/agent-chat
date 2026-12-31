// The boot id tests are shared: integrations/shared/boot-suite.mjs runs them against this package's lifecycle.
import test from "node:test"
import assert from "node:assert/strict"
import { createBoot } from "../lib/boot.js"
import { LEASE_SECONDS } from "../lib/lease.js"
import { createAgentChat } from "../lib/lifecycle.js"
import { bootRig, runBootSuite } from "../../shared/boot-suite.mjs"

function createReceiver(config, { sessionId }, { notice, ...impls }) {
  delete globalThis[Symbol.for("agent-chat.pi.disabled")] // the off latch of the test before this one
  const handlers = new Map()
  let footer
  const chat = createAgentChat({ on: (name, fn) => handlers.set(name, fn), registerCommand() {} }, config, impls)
  const context = {
    mode: "tui", ui: { notify: notice, setStatus: (_key, text) => { footer = text } }, isIdle: () => true,
    sessionManager: { getSessionId: () => sessionId, getEntries: () => [] },
  }
  return {
    start: () => handlers.get("session_start")({}, context),
    state: chat.state,
    look: async () => chat.binding(),
    shutdown: async () => { await handlers.get("session_shutdown")(); impls.exit(0) },
    poll: chat.poll,
    footer: () => footer,
  }
}

const lifecycle = { createBoot, createReceiver, harness: "pi" }
runBootSuite("pi", lifecycle)

test("the footer counts the lease of an adopted registration from the first join, not from the retry", async t => {
  let clock = 0
  const lease = { clock: () => clock, wall: () => clock, setTimeoutImpl: () => 0, clearTimeoutImpl() {} }
  const r = await bootRig(t, lifecycle, { answers: ["lost"], impls: { lease } })
  r.beat = () => ({ refused: "SERVICE_UNAVAILABLE" }) // no heartbeat renews the lease, so only the join counts
  clock = 60_000
  await r.retry()
  assert.equal(r.ids()[1], r.ids()[0])
  clock = LEASE_SECONDS * 1000 - 1
  await r.receiver.poll()
  assert.equal(r.receiver.footer(), "SessionYard: stopped (type to resume)")
  clock += 1
  await r.receiver.poll()
  assert.equal(r.receiver.footer(), "SessionYard: no live instance")
})
