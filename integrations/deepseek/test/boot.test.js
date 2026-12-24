// The boot id tests are shared: integrations/shared/boot-suite.mjs runs them against this package's lifecycle.
import { createBoot } from "../lib/boot.js"
import { createLifecycle } from "../lib/lifecycle.js"
import { runBootSuite } from "../../shared/boot-suite.mjs"

function createReceiver(config, { sessionId }, impls) {
  const handlers = new Map()
  const lifecycle = createLifecycle({ on: (name, fn) => handlers.set(name, fn) }, { state: () => "stopped" }, config, impls)
  return {
    start: () => handlers.get("session_start")({ nativeSessionId: sessionId }),
    state: lifecycle.state,
    look: async () => lifecycle.context(),
    shutdown: async () => { await lifecycle.stop(); impls.exit(0) },
  }
}

runBootSuite("deepseek", { createBoot, createReceiver, harness: "deepseek" })
