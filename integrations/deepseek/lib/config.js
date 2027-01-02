// The one explicit SessionYard opt-in for a DSH process. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_DEEPSEEK_CONFIG. There is no default path and no credential on a
// command line. lib/config-core.js, a byte-identical copy of integrations/shared/config-core.js, reads and checks it:
// every failure returns null, chat stays off and nothing is logged, so the host token never reaches a log line. A
// delegated child never joins, even when it inherits the variable.
import { readerFor } from "./config-core.js"

export const DEEPSEEK_CHAT_CONFIG_ENV = "AGENT_CHAT_DEEPSEEK_CONFIG"
// Tested on the text as written: `new URL()` also turns forms such as `127.1` into a loopback address.
const LOOPBACK_HTTP = /^http:\/\/(127\.0\.0\.1|\[::1\])(:\d*)?(\/|$)/

// HTTPS, or HTTP on a loopback address, without user info, a query or a fragment.
function serviceUrl(value) {
  if (typeof value !== "string" || /[?#]/.test(value) || !URL.canParse(value)) return false
  const { username, password } = new URL(value)
  if (username || password) return false
  return value.startsWith("https://") || LOOPBACK_HTTP.test(value)
}

const readConfig = readerFor(["idleReleaseSeconds", "noticeBodies", "toolRoute", "forgeHosts"], {
  // The endpoint of the shared MCP service, which the plugin then registers for each root agent (lib/mcp.js).
  mcpUrl: serviceUrl,
})

export function loadConfig(env = process.env, name = DEEPSEEK_CHAT_CONFIG_ENV) {
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") return null
  return readConfig(env[name])
}
