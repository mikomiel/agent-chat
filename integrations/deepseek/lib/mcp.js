// The shared MCP service for one root agent: an MCP client of DSH in that agent's own scope, with a header that names the
// agent's session. In DSH no hook can rewrite the arguments of a tool call, so one client for all agents cannot name the
// caller. The name proves nothing (docs/api.md, "Name the session of an MCP call").
//
// `agent.ctx` is DSH's public scope of one agent: only this agent sees the tools, and they end with it. The loader imports
// the client, because this file lives outside the profile and Node resolves no DSH package from here.
import { connectionKey } from "./worker.js"

const MCP_CLIENT = "@deepseek-ai/dsh-mcp-client"

// `ready` rejects when the client cannot be registered. A server that does not answer is no such error: the client logs it
// and connects again by itself. `dispose` never rejects.
export function connectMcp(webCtx, agent, { url, env }) {
  let fiber = null
  let ended = false
  async function register() {
    if (connectionKey(env).hash === null) throw Object.assign(new Error("CONNECTION_KEY_MISSING"), { code: "CONNECTION_KEY_MISSING" })
    const client = await webCtx.get("loader").import(MCP_CLIENT)
    if (ended) return
    fiber = agent.ctx.plugin(client, {
      serverName: "sessionyard",
      transport: "streamable-http",
      url,
      headers: {
        Authorization: `Bearer ${env.AGENT_CHAT_CONNECTION_KEY}`,
        "Agent-Chat-Native-Session": encodeURIComponent(agent.id),
      },
    })
    await fiber
  }
  return {
    ready: register(),
    async dispose() {
      ended = true
      try { await fiber?.dispose() } catch { /* the client logs its own cleanup */ }
    },
  }
}
