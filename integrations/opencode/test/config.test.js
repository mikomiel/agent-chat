// The loader tests that every package shares are in integrations/shared/config-suite.mjs, which runs them
// against this package's lib/config.js. OpenCode takes no noticeBodies, and
// test/idle.test.js tests its delivery key.
import { loadConfig } from "../lib/config.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("opencode", {
  loadConfig,
  env: "AGENT_CHAT_OPENCODE_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["idleReleaseSeconds", "toolRoute", "delivery", "forgeHosts"],
})
