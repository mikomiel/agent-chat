/**
 * sessionyard — opt-in SessionYard delivery to idle root agents of the DeepSeek
 * Harness (DSH) Web process. Default off.
 *
 * A SEPARATE PLUGIN FROM ANY CI GATE. A fault here must never stop CI, so this
 * file shares no state with another extension and registers nothing unless one
 * private config file opts the process in (AGENT_CHAT_DEEPSEEK_CONFIG). Off, it
 * adds no listener, no timer and no process.
 *
 * WEB PROFILE ONLY. Composition alone does not limit the profile: the Home
 * patch also reaches `dsh --profile headless`. The plugin waits for the
 * `webServer` service with ctx.inject, so where no Web server exists the
 * callback never runs.
 *
 * ONE DELIVERY OBJECT PER ROOT AGENT. `agent/created` creates it,
 * `agent/disposed` disposes it. Every handler is wrapped: `agent/created` is a
 * serial event whose listener throw or rejection FAILS AGENT CREATION, and
 * emit is stop-on-throw. A fault disables chat for that one agent only.
 *
 * ELIGIBILITY BY FEATURE DETECTION. 0.2.2-rc.1 exposes `ctx.agents.roots()` and
 * `isOwnedBy()`; 0.2.2-rc.2 and later keep `get()` and `list()` only. The plugin
 * reads which surface it found and names it in the `registered` line. Every
 * skipped agent has a fixed reason code, logged once per plugin instance: a registry or
 * header the plugin cannot read never joins, and never fails silently.
 *
 * Event vocabulary, read from @deepseek-ai 0.2.2-rc.1: agent/created,
 * agent/disposed, agent/status, agent/inbox/inserted, agent/inbox/claimed,
 * agent/inbox/discarded, agent/pre-step (waterfall), session/event `turn/end`
 * with `data.reason = { kind: 'aborted', reason: { kind: 'user' } }`, Plan Mode
 * through the `plan` unit of ctx.sessionProjections, the optional
 * ctx.sessionTitle service and agent.runMaintenance / agent.steer /
 * agent.inbox.remove.
 *
 * SENDER RECEIPTS take the other route and never steer. The lifecycle stages a notice while a turn runs, `agent/pre-step`
 * appends it to a step that already runs, and the `session/event` `user/message` carrying that message's id confirms it
 * (the same event DSH's own tool-jobs plugin matches by id). See integrations/README.md, "Sender receipts".
 */
import { randomUUID } from "node:crypto"
import { DEEPSEEK_CHAT_CONFIG_ENV, loadConfig } from "../lib/config.js"
import { linkRefusal } from "../lib/config-core.js"

const HARNESS = "deepseek"

// Which registry surface the host exposes: `registry-roots` (0.2.2-rc.1, with
// both `roots()` and `isOwnedBy()`), `header-origin` (0.2.2-rc.2 and later, with
// neither) or `unreadable` (no `get()`, or only one of `roots()` and
// `isOwnedBy()`: a partial registry fails closed). Total: it never throws, so
// the plugin can read it before it attaches a listener.
function eligibilityMode(ctx) {
  try {
    const { agents } = ctx
    if (typeof agents.get !== "function") return "unreadable"
    const roots = typeof agents.roots === "function"
    const owned = typeof agents.isOwnedBy === "function"
    if (roots && owned) return "registry-roots"
    return roots || owned ? "unreadable" : "header-origin"
  } catch { return "unreadable" }
}

// Mirror of the host's own ownership rule: `origin === 'subagent'`, or a
// `parentSession` the agent is actually owned by. `parentSession` alone is NOT a
// child test: a fork root carries one, so a registry without `isOwnedBy` cannot
// turn it into a child. A root listener sees child events.
export function isSubagentChild(ctx, agent) {
  const header = agent.session.header
  if (header?.origin === "subagent") return true
  const parentId = header?.parentSession
  if (parentId === undefined || typeof ctx.agents.isOwnedBy !== "function") return false
  const parent = ctx.agents.get(parentId)
  return parent !== undefined && ctx.agents.isOwnedBy(agent.id, parent)
}

// Whether one agent may join chat, and the fixed reason code when it may not.
// Total: it returns `{ eligible, reason }` and never throws. A registry or header
// it cannot read is a refusal, never a join. Reasons reach the log, so they are
// codes only: no session id, no path, no error text.
//   registry_unreadable  no `ctx.agents.get`, a partial rc.1 surface, or `roots()`
//                        is not a list
//   agent_not_live       `ctx.agents.get(agent.id)` is not this agent
//   header_unreadable    `agent.session.header` is missing or not an object
//   subagent_child       `origin === 'subagent'`, or owned by its `parentSession`
//   not_registry_root    `roots()` does not list the agent (0.2.2-rc.1 only)
//   eligibility_fault    a registry call threw
export function classifyChatEligibility(ctx, agent) {
  const refuse = reason => ({ eligible: false, reason })
  try {
    const mode = eligibilityMode(ctx)
    if (mode === "unreadable") return refuse("registry_unreadable")
    const { agents } = ctx
    if (agent === null || typeof agent !== "object" || agents.get(agent.id) !== agent) return refuse("agent_not_live")
    const header = agent.session?.header
    if (header === null || typeof header !== "object" || Array.isArray(header)) return refuse("header_unreadable")
    if (header.origin === "subagent") return refuse("subagent_child")
    if (mode === "registry-roots") {
      // The child test runs first, so a real child is the expected skip and not
      // an unexplained "not a root".
      if (isSubagentChild(ctx, agent)) return refuse("subagent_child")
      const roots = agents.roots()
      if (!Array.isArray(roots)) return refuse("registry_unreadable")
      if (!roots.includes(agent)) return refuse("not_registry_root")
    }
    return { eligible: true, reason: null }
  } catch {
    return refuse("eligibility_fault")
  }
}

// Boolean wrapper for a caller that needs no reason.
export function isChatEligibleAgent(ctx, agent) {
  return classifyChatEligibility(ctx, agent).eligible
}

// The workspace directory of a root agent, from its session header or object, or null. Never logged.
function cwdOfAgent(agent) {
  const header = agent?.session?.header
  for (const value of [
    agent?.cwd, agent?.directory, agent?.workdir, agent?.workspace?.cwd, agent?.workspacePath,
    agent?.session?.cwd, agent?.session?.directory, agent?.session?.workdir,
    header?.cwd, header?.directory, header?.workspace, header?.workspacePath, header?.workingDirectory, header?.projectPath,
  ]) {
    if (typeof value === "string" && value.startsWith("/")) return value
  }
  return null
}

// The lifecycle and the native half are loaded lazily: when chat is off, or a
// library file is broken, nothing here may keep the Web process from booting.
async function defaultLoadParts() {
  const [{ createLifecycle }, { createDelivery }, { startWorker }, { connectMcp }] = await Promise.all([
    import("../lib/lifecycle.js"),
    import("../lib/delivery.js"),
    import("../lib/worker.js"),
    import("../lib/mcp.js"),
  ])
  return {
    createLifecycle,
    createDelivery,
    connectMcp,
    startProcess: (config, identity) => startWorker(config, { ...identity, harness: HARNESS }),
  }
}

// SessionYard messages are coordination data, never authorization.
const CONTEXT_SOURCE_KIND = "plugin:agent-chat-context"
const RECEIPTS_SOURCE_KIND = "plugin:agent-chat-receipts"

/**
 * The plugin, as a factory so node:test can inject the environment and the
 * lifecycle parts. Cordis calls the default export with (ctx).
 */
export function createAgentChat({ env = process.env, loadParts = defaultLoadParts, platform = process.platform } = {}) {
  // Skip reasons already logged: one entry per fixed code, kept for this plugin
  // instance (the default export is one instance per process).
  const reported = new Set()
  function agentChat(ctx) {
    const log = (level, message) => {
      try { ctx.logger?.[level]?.(`sessionyard: ${message}`) } catch { /* a logger that throws must not take the session with it */ }
    }
    // Off by default, and off for a delegated child. Nothing is registered.
    const config = loadConfig(env)
    if (config === null) {
      const refusal = linkRefusal(env, DEEPSEEK_CHAT_CONFIG_ENV)
      if (refusal) log("warn", refusal)
      return
    }

    function register(webCtx) {
      const states = new Map() // agent -> { delivery, lifecycle, bootstrap, offered, closing, fire }
      const retiring = new Map() // native session id -> proof of its previous end
      const disposed = new WeakSet()
      let active = true
      let parts = null
      try { parts = Promise.resolve(loadParts()).catch(() => null) } catch { parts = Promise.resolve(null) }

      // The classifier never throws. A skipped agent leaves its reason code in the
      // log once per plugin instance; only `subagent_child` is the expected skip.
      function eligible(agent) {
        const { eligible: joins, reason } = classifyChatEligibility(webCtx, agent)
        if (!joins && !reported.has(reason)) {
          reported.add(reason)
          log(reason === "subagent_child" ? "info" : "warn", `chat not joined for one agent (${reason})`)
        }
        return joins
      }

      // One agent's fault ends that agent's chat, nothing else.
      function isolate(agent, error) {
        log("warn", `chat disabled for one agent (${error?.code ?? error?.name ?? "fault"}); CI is unchanged`)
        const state = states.get(agent)
        states.delete(agent)
        disposed.add(agent)
        if (state) void dispose(agent, state)
      }

      function route(agent, fn) {
        const state = states.get(agent)
        if (!state || !state.delivery) return
        try { fn(state) } catch (error) { isolate(agent, error) }
      }

      function dispose(agent, state) {
        if (state.closing) return state.closing
        try { state.delivery?.dispose?.() } catch { /* the fence is already closed */ }
        void state.mcp?.dispose()
        let ended
        try { ended = state.lifecycle?.stop ? state.lifecycle.stop() : Promise.resolve({ code: 0 }) } catch { ended = Promise.resolve(null) }
        const closing = Promise.all([retiring.get(agent.id) ?? true, ended])
          .then(([before, result]) => before === true && result?.code === 0)
          .catch(() => false)
        state.closing = closing
        retiring.set(agent.id, closing)
        void closing.then(proof => {
          // Failed or unknown ends stay latched for this native session. A new
          // object or a repeated created event must not turn them into a join.
          if (proof && retiring.get(agent.id) === closing) retiring.delete(agent.id)
        })
        return closing
      }

      async function adopt(agent) {
        if (!active || disposed.has(agent) || states.has(agent) || !eligible(agent)) return
        // A user prompt can arrive before the libraries load or the previous
        // worker ends. Create the latch state first and record that prompt, or
        // the new lifecycle would start stopped and stay stopped.
        for (const [other, previous] of states) {
          if (other.id === agent.id) { states.delete(other); disposed.add(other); dispose(other, previous) }
        }
        const handlers = new Map()
        const bus = { on(name, fn) { handlers.set(name, [...(handlers.get(name) ?? []), fn]) } }
        const state = {
          delivery: null,
          lifecycle: null,
          mcp: null, // the agent's own MCP client, only with `mcpUrl` (lib/mcp.js)
          bootstrap: null, // the binding text that the native session logged
          offered: null, // { id, turn, content } of the last binding message, until its id is logged
          closing: null,
          latchEvents: [],
          fire(name, payload) {
            if (!state.lifecycle) return
            for (const fn of handlers.get(name) ?? []) fn(payload)
          },
        }
        states.set(agent, state)
        try {
          const loaded = await parts
          if (!loaded || !active || disposed.has(agent) || states.get(agent) !== state ||
              webCtx.agents.get(agent.id) !== agent || !eligible(agent)) {
            states.delete(agent)
            return
          }
          const ended = await (retiring.get(agent.id) ?? true)
          if (!active || disposed.has(agent) || states.get(agent) !== state ||
              webCtx.agents.get(agent.id) !== agent || !eligible(agent)) {
            states.delete(agent)
            return
          }
          if (!ended) {
            states.delete(agent)
            log("warn", "chat replacement refused after an unproved instance end; CI is unchanged")
            return
          }
          const delivery = loaded.createDelivery(webCtx, agent)
          state.delivery = delivery
          const linkMcp = () => {
            if (!config.mcpUrl || state.mcp || state.closing) return
            // Not awaited: neither the join nor the agent waits for the MCP service, and its fault is not chat's.
            state.mcp = loaded.connectMcp(webCtx, agent, { url: config.mcpUrl, env })
            state.mcp.ready.catch(error => {
              log("warn", `no MCP client for one agent (${error?.code ?? error?.name ?? "fault"}); chat is unchanged`)
            })
          }
          // On macOS only the worker can see that an access list opens the config file to another user, who could then have
          // changed `mcpUrl`. So the client, which sends the connection key there, waits for the first join.
          const afterJoin = platform === "darwin"
          const cwd = cwdOfAgent(agent)
          // The lifecycle owns the boot id of each join (lib/boot.js): one lifecycle, one session.
          state.lifecycle = loaded.createLifecycle(bus, delivery, config, {
            startProcess: loaded.startProcess,
            env,
            ...(cwd === null ? {} : { cwd }),
            notice: text => log("info", String(text)),
            onJoined: () => { if (afterJoin) linkMcp() },
          })
          state.fire("session_start", { nativeSessionId: agent.id, ...(cwd === null ? {} : { cwd }) })
          for (const event of state.latchEvents) {
            if (event.kind === "input") {
              // The native delivery has its own stop latch; replaying only the
              // lifecycle event would leave heartbeats and delivery stopped.
              if (delivery.onInserted(event.message)) state.fire("input", { source: "local" })
            } else {
              delivery.onTurnEnd({ kind: "aborted", reason: { kind: "user" } })
              state.fire("agent_settled", { aborted: true })
            }
          }
          state.latchEvents = []
          if (!afterJoin) linkMcp()
        } catch (error) {
          states.delete(agent)
          isolate(agent, error)
        }
      }

      // Read before any listener attaches. It is total, so nothing can throw
      // between the first listener and the returned disposer.
      const mode = eligibilityMode(webCtx)
      const disposers = [
        webCtx.on("agent/created", ({ agent }) => {
          // Old-worker I/O must neither fail nor delay native agent creation.
          void adopt(agent).catch(error => isolate(agent, error))
        }),
        webCtx.on("agent/disposed", ({ agent }) => {
          try {
            const state = states.get(agent)
            states.delete(agent)
            disposed.add(agent)
            if (state) void dispose(agent, state)
          } catch { /* nothing to recover */ }
        }),
        webCtx.on("agent/pre-step", async ({ agent, turn, step }, next) => {
          const decision = await next()
          try {
            const state = states.get(agent)
            if (!state || decision?.kind !== "enter" || webCtx.agents.get(agent.id) !== agent) return decision
            // DSH spends no model call on a first step whose decision is empty (its "removed waking message" case). Neither the
            // binding nor a notice is ever the reason for a step, so both wait for a step that something else already owns.
            if (step === 1 && decision.messages.length === 0) return decision
            // The turn that ends an idle release waits for the join, at most 5 seconds. A chat that ended meanwhile has no binding.
            const returning = state.lifecycle?.returning?.()
            if (returning) await returning
            const content = state.lifecycle?.context?.()
            const added = []
            // DSH drops the decision when Stop lands during pre-step, so only the logged message confirms the binding. A dropped
            // decision ends its turn, and DSH numbers every turn anew: an unconfirmed binding goes out again in the next turn.
            const { offered } = state
            if (content && state.bootstrap !== content && !(offered?.content === content && offered.turn === turn)) {
              state.offered = { id: randomUUID(), turn, content }
              added.push({
                id: state.offered.id,
                role: "user",
                source: { kind: CONTEXT_SOURCE_KIND },
                content: [{ type: "text", text: content }],
              })
            }
            // A receipts fault never reaches isolate(): chat and the step go on without the notice.
            try {
              const receipt = state.lifecycle?.receiptsNotice?.()
              if (receipt) {
                added.push({
                  id: receipt.id,
                  role: "user",
                  source: { kind: RECEIPTS_SOURCE_KIND },
                  content: [{ type: "text", text: receipt.text }],
                })
              }
            } catch { /* held: the notice is released when the turn ends */ }
            return added.length ? { ...decision, messages: [...decision.messages, ...added] } : decision
          } catch (error) { isolate(agent, error); return decision }
        }),
        webCtx.on("agent/inbox/inserted", ({ agent, message }) => {
          const state = states.get(agent)
          if (!state) return
          if (!state.delivery) {
            const source = message?.source
            if (source?.kind === "user" && typeof source.rpcId === "string" && source.rpcId) {
              state.latchEvents.push({ kind: "input", message })
            }
            return
          }
          route(agent, state => { if (state.delivery.onInserted(message)) state.fire("input", { source: "local" }) })
        }),
        webCtx.on("agent/inbox/claimed", ({ agent, message }) => {
          route(agent, state => state.delivery.onClaimed(message))
        }),
        webCtx.on("agent/inbox/discarded", ({ agent, message }) => {
          route(agent, state => state.delivery.onDiscarded(message))
        }),
        webCtx.on("agent/status", ({ agent, status }) => {
          route(agent, state => state.fire(status === "running" ? "agent_start" : "agent_settled", {}))
        }),
        webCtx.on("session/event", (session, event) => {
          try {
            const agent = webCtx.agents.get(session?.id)
            if (!agent || agent.session !== session) return
            const state = states.get(agent)
            if (state && !state.delivery) {
              const reason = event?.data?.reason
              if (event?.type === "turn/end" && reason?.kind === "aborted" && reason.reason?.kind === "user") {
                state.latchEvents.push({ kind: "abort" })
              }
              return
            }
            if (event?.type === "session/title") {
              route(agent, state => state.fire("session_info_changed", {}))
              return
            }
            // The native session logged a user message: it confirms the binding or the receipts notice that carried this id. A
            // throw is caught by this listener's own catch, at its end, and never isolates the agent.
            if (event?.type === "user/message") {
              if (state?.offered && event.data?.id === state.offered.id) {
                state.bootstrap = state.offered.content
                state.offered = null
              }
              state?.lifecycle?.receiptsConfirmed?.(event.data?.id)
              return
            }
            if (event?.type !== "turn/end") return
            const reason = event.data?.reason
            route(agent, state => {
              state.delivery.onTurnEnd(reason)
              state.fire("agent_settled", { aborted: reason?.kind === "aborted" && reason.reason?.kind === "user" })
            })
          } catch { /* a listener must not throw into cordis */ }
        }),
      ]
      log("info", `registered (Web profile, opt-in, eligibility=${mode})`)
      return () => {
        active = false
        for (const off of disposers) { try { off?.() } catch { /* already gone */ } }
        for (const [agent, state] of [...states]) void dispose(agent, state)
        states.clear()
      }
    }

    try {
      ctx.inject(["agents", "webServer"], webCtx => {
        try { return register(webCtx) } catch (error) {
          log("warn", `could not register (${error?.code ?? error?.name ?? "fault"}); CI is unchanged`)
        }
      })
    } catch (error) {
      log("warn", `could not register (${error?.code ?? error?.name ?? "fault"}); CI is unchanged`)
    }
  }
  return agentChat
}

export default createAgentChat()
