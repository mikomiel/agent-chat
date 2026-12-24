// The boot id tests are shared: integrations/shared/boot-suite.mjs runs them against this package's lifecycle.
import test from "node:test"
import assert from "node:assert/strict"
import { createBoot } from "../lib/boot.js"
import { createLifecycle } from "../lib/lifecycle.js"
import { bootRig, runBootSuite, settle } from "../../shared/boot-suite.mjs"

function createReceiver(config, { sessionId }, { native = {}, ...impls }) {
  const handlers = new Map()
  let state = "on"
  const lifecycle = createLifecycle({ on: (name, fn) => handlers.set(name, fn) },
    { context: async () => {}, disable: () => { state = "offline" }, ...native }, config, impls)
  return {
    start: () => handlers.get("session_start")({ nativeSessionId: sessionId }),
    state: () => state,
    look: async () => lifecycle.context(),
    shutdown: async () => { await lifecycle.stop(); impls.exit(0) },
  }
}

const lifecycle = { createBoot, createReceiver, harness: "opencode" }
runBootSuite("opencode", lifecycle)

test("the host is asked after the old worker has closed, and an adopted join's first heartbeat waits for its binding", async t => {
  let probes = 0
  let publish = null
  const native = {
    probe: async () => { probes += 1 },
    context: text => (text === null ? Promise.resolve() : new Promise(resolve => { publish = resolve })),
  }
  const r = await bootRig(t, lifecycle, { answers: ["lost"], held: 0, impls: { native } })
  await r.retry()
  assert.equal(probes, 0, "the session can still be deleted while the retry waits for the process")
  await r.workers[0].exit()
  assert.equal(probes, 1)
  assert.deepEqual(r.ids(), [r.ids()[0], r.ids()[0]])
  assert.deepEqual(r.beats, [])
  publish()
  await settle()
  assert.deepEqual(r.beats, [r.ids()[0]])
})
