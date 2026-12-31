import assert from "node:assert/strict"
import { createHash, randomUUID } from "node:crypto"
import { EventEmitter, once } from "node:events"
import { createServer } from "node:http"

// A scripted HTTP server for tests that run the real worker of a package (#350). It is a test double, not the service.
export const HOST_TOKEN = "a".repeat(64)
export const uuid = n => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`
export const [SESSION, ROOM, PEER] = [uuid(1), uuid(2), uuid(3)]
export const sha256 = text => createHash("sha256").update(text).digest("hex")
const LIMIT_MS = 15_000 // for anything that should happen soon

// The parts of the service that a package uses, with its codes. One native session has one live instance: a second boot
// identifier is refused while the first one lives, as `sessions.register` does. `log` holds each request in order.
export async function startServer(harness) {
  const events = new EventEmitter()
  const server = {
    log: [], instances: [], messages: [], receipts: [], muted: false, muteOnClaim: false,
    down: {}, // how many of the next requests of an operation meet a brief outage
    hold: {}, // a promise that the answer of an operation waits for; the request is in the log before that
    of: op => server.log.filter(entry => entry.op === op),
    // Resolves once `done` holds. It is asked again after each answer, so nothing here polls.
    async until(done, what, ms = LIMIT_MS) {
      const signal = AbortSignal.timeout(ms)
      while (!done()) await once(events, "answered", { signal }).catch(() => assert.fail(`timed out waiting for ${what}`))
    },
    // What the end of the lease does: the instance is over, and nobody asked for it.
    expire() { for (const instance of server.instances) instance.live = false },
    queue(n, body = "synthetic body") {
      server.messages.push({ id: uuid(100 + n), room_id: ROOM, history_after: String(1000 + n), kind: "question", body, thread_id: uuid(200 + n), sender: { session_id: PEER, principal_id: PEER }, created_at: "2026-01-01T00:00:00+00:00" })
    },
  }
  const attempts = []
  const refuse = (status, code) => ({ status, body: { error: { code } } })
  const blocked = ({ state }) => server.muted || !state || state.stopped || state.plan_mode || state.native_state === "unknown"

  function register(token, body, digest) {
    if (token !== HOST_TOKEN) return refuse(401, "UNAUTHENTICATED")
    const same = server.instances.find(({ boot }) => boot === body.boot_id)
    if (same && same.hash !== body.instance_token_hash) return refuse(409, "BINDING_CONFLICT")
    if (same && !same.live) return refuse(409, "STALE_INSTANCE")
    if (!same && server.instances.some(({ native, live }) => live && native === body.native_session_id)) return refuse(409, "BINDING_CONFLICT")
    const instance = same ?? { id: randomUUID(), boot: body.boot_id, native: body.native_session_id, hash: body.instance_token_hash, digest, live: true }
    if (!same) server.instances.push(instance)
    return { session_id: SESSION, instance_id: instance.id, room_id: ROOM, host: "synthetic-host", harness }
  }

  const routes = {
    end(instance) { instance.live = false; return {} },
    heartbeat(instance, body) { instance.state = body; return { ...body, heartbeat_at: "2026-01-01T00:00:00+00:00" } },
    status: () => ({ muted: server.muted }),
    pending: instance => ({ messages: blocked(instance) ? [] : server.messages.map(({ id }) => id) }),
    claim(instance, body) {
      if (blocked(instance)) return refuse(409, "DELIVERY_BLOCKED")
      if (attempts.some(({ outcome }) => outcome === null)) return refuse(409, "DELIVERY_IN_FLIGHT")
      const admitted = Date.now()
      const attempt = { id: randomUUID(), instance_id: instance.id, outcome: null, admitted_at: new Date(admitted).toISOString(), expires_at: new Date(admitted + 30_000).toISOString() }
      attempts.push({ ...attempt, messages: body.messages })
      if (server.muteOnClaim) server.muted = true
      return { attempt, dispatch: true, messages: server.messages.filter(({ id }) => body.messages.includes(id)) }
    },
    settle(_instance, body, id) {
      const attempt = attempts.find(entry => entry.id === id && entry.outcome === null)
      if (!attempt) return refuse(409, "DELIVERY_CLOSED")
      Object.assign(attempt, body)
      if (["handed", "uncertain"].includes(body.outcome)) server.messages = server.messages.filter(message => !attempt.messages.includes(message.id))
      return { id, ...body }
    },
    receipts: () => ({ receipts: server.receipts, muted: server.muted }),
    receipts_delivered(_instance, body) {
      server.receipts = server.receipts.filter(({ id }) => !body.receipts.includes(id))
      return { delivered: body.receipts }
    },
  }
  const names = {
    "POST /v1/instance/end": "end", "POST /v1/instance/heartbeat": "heartbeat", "GET /v1/instance/status": "status",
    "GET /v1/instance/deliveries/pending": "pending", "POST /v1/instance/deliveries/claim": "claim",
    "GET /v1/instance/receipts/feed": "receipts", "POST /v1/instance/receipts/feed/delivered": "receipts_delivered",
  }

  function answer(name, token, body, digest) {
    if (name === "POST /v1/sessions") return { op: "register", boot: body.boot_id, ...register(token, body, digest) }
    const settled = /^POST \/v1\/instance\/deliveries\/([0-9a-f-]{36})\/result$/.exec(name)
    const op = settled ? "settle" : names[name]
    if (!op) return { op: name, ...refuse(404, "NOT_FOUND") }
    const instance = server.instances.find(({ hash }) => hash === sha256(token))
    if (!instance) return { op, ...refuse(401, "UNAUTHENTICATED") }
    instance.token = token
    if (!instance.live && op !== "end") return { op, instance, ...refuse(409, "STALE_INSTANCE") }
    if (server.down[op] > 0) {
      server.down[op] -= 1
      return { op, instance, ...refuse(503, "SERVICE_UNAVAILABLE") }
    }
    return { session_id: SESSION, instance_id: instance.id, ...routes[op](instance, body, settled?.[1]), op, instance }
  }

  const http = createServer(async (request, response) => {
    let text = ""
    try {
      for await (const chunk of request) text += chunk
    } catch { return } // a client that is killed during its request has asked for nothing
    const sent = text ? JSON.parse(text) : undefined
    const token = (request.headers.authorization ?? "").replace("Bearer ", "")
    const { op, instance, boot = instance?.boot, status = 200, body, ...result } = answer(`${request.method} ${request.url}`, token, sent, request.headers["agent-chat-connection-key-digest"])
    server.log.push({ op, boot, sent, code: body?.error.code ?? null, at: performance.now() })
    response.on("close", () => events.emit("answered"))
    if (server.hold[op]) {
      events.emit("answered") // the log has the request, whose answer comes later
      await server.hold[op]
    }
    response.writeHead(status, { "content-type": "application/json", connection: "close" }).end(JSON.stringify(body ?? result))
  })
  events.setMaxListeners(0)
  await new Promise(resolve => http.listen(0, "127.0.0.1", resolve))
  server.origin = `http://127.0.0.1:${http.address().port}`
  server.close = () => { http.close(); http.closeAllConnections() }
  return server
}
