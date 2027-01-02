// The one explicit SessionYard opt-in for the OpenCode plugin. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_OPENCODE_CONFIG. There is no default path and no credential on a
// command line. lib/config-core.js, a byte-identical copy of integrations/shared/config-core.js, reads and checks it:
// every failure returns null, chat stays off and nothing is logged, so the host token never reaches a log line. A
// delegated child never joins, even when it inherits the variable.
//
// `delivery` is the one switch for notice delivery: a boolean, absent or false by default. Off, the plugin joins and
// delivers nothing, and no hook is registered (see lib/owner.js). OpenCode takes no noticeBodies.
import { readerFor } from "./config-core.js"

export const OPENCODE_CHAT_CONFIG_ENV = "AGENT_CHAT_OPENCODE_CONFIG"
const readConfig = readerFor(["idleReleaseSeconds", "toolRoute", "forgeHosts"], { delivery: value => typeof value === "boolean" })

export function loadConfig(env = process.env, name = OPENCODE_CHAT_CONFIG_ENV) {
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") return null
  return readConfig(env[name])
}
