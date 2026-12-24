// The boot id tests are shared: integrations/shared/boot-suite.mjs runs them against this package's receiver.
import { createBoot } from "../lib/boot.js"
import { createReceiver } from "../lib/receiver.js"
import { lookByHook, runBootSuite } from "../../shared/boot-suite.mjs"

function createLooking(config, session, { notice, ...impls }) {
  const receiver = createReceiver(config, session, impls)
  return { ...receiver, look: () => lookByHook(receiver, notice) }
}

runBootSuite("claude-code", { createBoot, createReceiver: createLooking, harness: "claude" })
