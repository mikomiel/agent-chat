// The one explicit Agent Chat opt-in for a DSH process. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_DEEPSEEK_CONFIG. There is no default path and no credential on a
// command line. lib/config-core.js, a byte-identical copy of integrations/shared/config-core.js, reads and checks it:
// every failure returns null, chat stays off and nothing is logged, so the host token never reaches a log line. A
// delegated child never joins, even when it inherits the variable.
import { readerFor } from "./config-core.js"

export const DEEPSEEK_CHAT_CONFIG_ENV = "AGENT_CHAT_DEEPSEEK_CONFIG"
const readConfig = readerFor(["idleReleaseSeconds", "noticeBodies", "toolRoute"], {
  // The endpoint of the shared MCP service, which the plugin then registers for each root agent (lib/mcp.js).
  mcpUrl: value => typeof value === "string" && /^https?:\/\//.test(value) && URL.canParse(value),
})

export function loadConfig(env = process.env, name = DEEPSEEK_CHAT_CONFIG_ENV) {
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") return null
  return readConfig(env[name])
}
