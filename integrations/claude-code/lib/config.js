// The one explicit SessionYard opt-in for a Claude Code session. Node builtins only.
//
// A user names a private JSON file in AGENT_CHAT_CLAUDE_CONFIG. There is no default path and no credential on a
// command line. lib/config-core.js, a byte-identical copy of integrations/shared/config-core.js, reads and checks it:
// every failure returns null, chat stays off and nothing is logged, so the host token never reaches a log line. A
// delegated child never joins, even when it inherits the variable.
import { readerFor } from "./config-core.js"

export const CLAUDE_CHAT_CONFIG_ENV = "AGENT_CHAT_CLAUDE_CONFIG"
// The digest of the harness process's connection key, never the key: what a hook gives the receiver that it starts.
export const CONNECTION_KEY_DIGEST_ENV = "AGENT_CHAT_CONNECTION_KEY_DIGEST"
// idleWakeHoldSeconds is a count of whole seconds. A value above the longest hold is clamped where it is used,
// never refused here.
const readConfig = readerFor(["idleReleaseSeconds", "noticeBodies", "toolRoute", "forgeHosts"], {
  idleWakeHoldSeconds: value => Number.isInteger(value) && value > 0,
  mcpSessionArgument: value => typeof value === "boolean",
})

export function loadConfig(env = process.env, name = CLAUDE_CHAT_CONFIG_ENV) {
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") return null
  return readConfig(env[name])
}
