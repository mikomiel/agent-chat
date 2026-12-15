// The loader tests that every package shares are in integrations/shared/config-suite.mjs, which runs them
// against this package's lib/config.js. DeepSeek takes no key of its own.
import { loadConfig } from "../lib/config.js"
import { runConfigSuite } from "../../shared/config-suite.mjs"

runConfigSuite("deepseek", {
  loadConfig,
  env: "AGENT_CHAT_DEEPSEEK_CONFIG",
  url: new URL("../lib/config.js", import.meta.url),
  optional: ["noticeBodies", "toolRoute"],
})
