// The boot id tests are shared: integrations/shared/boot-suite.mjs runs them against this package's receiver.
import { createBoot } from "../lib/boot.js"
import { createReceiver } from "../lib/receiver.js"
import { runBootSuite } from "../../shared/boot-suite.mjs"

runBootSuite("claude-code", { createBoot, createReceiver, harness: "claude" })
