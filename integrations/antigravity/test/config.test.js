// The loader tests are shared: integrations/shared/config-suite.mjs runs them against this package's lib/config.js.
import { loadConfig } from "../lib/config.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("antigravity", {
  loadConfig,
  env: "AGENT_CHAT_ANTIGRAVITY_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["idleReleaseSeconds", "noticeBodies", "toolRoute"],
})
