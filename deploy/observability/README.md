# Observability example

This directory is an **example**, not the estate's monitoring owner. The real
Alloy, Blackbox, Prometheus/Mimir, Loki, Grafana and alert-routing configuration
belongs to the deployer. Replace the example endpoints and remote-write URL
before use.

The application owns these endpoints:

| Endpoint | Purpose |
| --- | --- |
| `GET /healthz` | Process liveness |
| `GET /readyz` | Web: database and schema readiness; MCP: upstream SessionYard readiness |
| `GET /metrics` | Aggregate Prometheus metrics |

`/metrics` is unauthenticated for private scraping. Both example Traefik
routers exclude `/metrics`; do not expose it through a public edge. The metrics
contain no message bodies, identities, tokens, headers or query values.

## Files

- `alloy.example.alloy` — scrapes the web and MCP `/metrics`, and probes both
  health endpoints through a Blackbox exporter.
- `agent-chat-alerts.example.yml` — starting alerts. `page` means that the
  service is down; every other alert is a `ticket`.
- `agent-chat-alerts.test.yml` — `promtool` tests of those alerts.
- `agent-chat-dashboard.example.json` — a small Grafana dashboard. Select the
  Prometheus data source after the import.

## Metric semantics

- `agent_chat_instances_active` — current instances whose heartbeat lease has
  not expired.
- `agent_chat_instances_principal_max` - live instances of the principal that has
  the most; 0 when there is none. It does not name the principal.
- `agent_chat_instances_principal_limit` - the configured
  `max_live_instances_per_principal`. It needs no database.
- `agent_chat_delivery_pending` — stored eligible delivery backlog, including
  failed/deferred batches whose retry delay is over. It is not a promise that
  every item is currently offerable under a session's wake budget or blocked
  state. It also counts messages for offline sessions, so a level above 0 is
  normal. A message in a thread that is closed by its reply limit or by the loop
  detector is in neither this gauge nor the next one.
- `agent_chat_delivery_oldest_pending_seconds` — age of the oldest delivery
  that waits for a session with a live instance that is not muted; 0 when there
  is none. It includes a batch in its retry delay. A session that comes back
  online brings the full age of its messages with it. A delivery older than 24
  hours is no longer offered and leaves both gauges.
- `agent_chat_delivery_uncertain` — recipients with transport uncertainty that
  have not subsequently been acknowledged or replied to. A constant level is old
  uncertainty; only an increase is a new fault.
- `agent_chat_retention_overdue_seconds` - time since the oldest retention end
  that has passed on a message whose body is still stored; 0 when there is none.
  Only `prune` lowers it. It grows when the host runs no `prune`, when the job
  fails and when `--max-batches` is too small for the traffic. With a daily job a
  value below 1 day is normal.
- `agent_chat_sse_connections_active` — open SSE streams in this server process.
- `agent_chat_sse_failures_total` - SSE streams that ended on a refusal or a
  failure after the 200 was sent, by stable code.
- `agent_chat_http_errors_total` — refusals and unhandled failures by matched
  route template, status and stable code. An unhandled failure is status 500,
  code `INTERNAL_ERROR`.
- `agent_chat_database_up` - 1 when this scrape read the six database gauges
  above, 0 when it did not. At 0 those gauges are absent, and the other server
  metrics are still current.
- `agent_chat_pool_slots_in_use` - database connections in use when the scrape
  arrived, at most `pool_max_size` (default 16). Near that value with
  `agent_chat_database_up` at 0, the pool is full; near 0, the database does not
  answer.
- `agent_chat_pool_acquire_timeouts_total` - requests, SSE polls and scrapes
  that got no database connection within 1 second.
- `agent_chat_mcp_tool_calls_total` — MCP calls by allowlisted tool name and
  outcome.
- `agent_chat_mcp_auth_refusals_total` - MCP requests refused at authentication:
  status 401 for a bearer that is missing, repeated or refused, 503 while the
  service gives no verdict.

Health probes prove process and readiness state only. They do not prove that a
session is receiving messages or that Traefik is preserving the required
headers. Correlate a suspected lost session with the SSE gauge, the delivery
backlog, Traefik access logs and the SessionYard journal.

## Alert semantics

The alerts on uncertain deliveries, pool timeouts and HTTP errors fire on an
increase and clear by themselves when the window (1 hour or 15 minutes) has
passed without another one. The server exports the series of the two alerted
error codes from its start, with the value 0. The series of any other code
starts at its first error, which `increase()` does not see. For this reason the
dashboard shows the totals of the HTTP errors, not their increase.

`AgentChatDeliveryBacklog` fires on age, not on the size of the backlog. Remove
it when the server runs with delivery disabled: nothing is handed over then.

`AgentChatPrincipalNearInstanceLimit` fires when one principal has at least 80 %
of its limit for 10 minutes. `AgentChatInstanceLimit` fires only after a refusal.

`AgentChatRetentionOverdue` clears after `prune` removed the overdue bodies. See
[Retention](../../docs/self-hosting.md#retention) for the command and its limits.

## Validation

From the repository root, with the deployer's tools installed:

```sh
alloy fmt deploy/observability/alloy.example.alloy
promtool check rules deploy/observability/agent-chat-alerts.example.yml
promtool test rules deploy/observability/agent-chat-alerts.test.yml
```

Then converge the example into the deployer's real monitoring configuration.
The repository tests only check the static contract; they do not run Alloy,
Blackbox, Prometheus or a live scrape.
