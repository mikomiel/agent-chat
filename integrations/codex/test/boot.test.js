// The boot id tests are shared: integrations/shared/boot-suite.mjs runs them against this package's receiver.
import test from "node:test"
import assert from "node:assert/strict"
import { createBoot } from "../lib/boot.js"
import { createReceiver } from "../lib/receiver.js"
import { bootRig, lookByHook, runBootSuite, settle } from "../../shared/boot-suite.mjs"

function createLooking(config, session, { notice, ...impls }) {
  const made = createReceiver(config, session, impls)
  return { ...made, look: () => lookByHook(made, notice) }
}

const receiver = { createBoot, createReceiver: createLooking, harness: "codex" }
runBootSuite("codex", receiver)

test("the thread is checked after the old worker has closed, and a check that finds no loaded thread keeps the boot id", async t => {
  const answers = ["bound", "unloaded", "bound"]
  let binds = 0
  const thread = { route: false, bind: async () => ({ status: answers[binds++] }), observe: async () => ({ observed: { status: "offline" }, reason: "offline" }) }
  const r = await bootRig(t, receiver, {
    answers: ["lost"], held: 0, config: { appServer: "unix:///tmp/sessionyard-app-server.sock" }, impls: { openThread: () => thread },
  })
  await r.retry()
  assert.equal(binds, 1, "the retry waits for the process first")
  await r.workers[0].exit()
  await settle()
  assert.equal(binds, 2)
  assert.equal(r.workers.length, 1, "no positive check, no join")
  await r.retry()
  assert.deepEqual(r.ids(), [r.ids()[0], r.ids()[0]])
  assert.equal(r.registered, 1)
})
