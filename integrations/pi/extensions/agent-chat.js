import { loadConfig } from "../lib/config.js"
import { createAgentChat, MCP_TOOL_PREFIX } from "../lib/lifecycle.js"

// Pi calls the factory with its extension API only. `options` exists for the
// contract tests; a Pi process never supplies it.
export default function agentChatExtension(pi, options = {}) {
  const env = options.env ?? process.env
  if (env.AGENT_CHAT_DELEGATED_CHILD === "1") {
    pi.on("tool_call", event => {
      if (typeof event?.toolName !== "string" || !event.toolName.startsWith(MCP_TOOL_PREFIX)) return undefined
      if (event.input !== null && typeof event.input === "object" && !Array.isArray(event.input)) {
        try { delete event.input.session } catch { /* blocking below prevents misuse */ }
      }
      return { block: true, reason: "Delegated child sessions cannot call agent-chat MCP tools." }
    })
    return
  }
  const config = options.config ?? loadConfig(env)
  if (config === null || config === undefined) return
  createAgentChat(pi, config, options)
}
