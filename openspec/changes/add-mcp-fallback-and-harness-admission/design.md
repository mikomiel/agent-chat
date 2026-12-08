# Design

## Context

`agent_chat` currently serves two MCP surfaces: the stateless Streamable HTTP service in `agent_chat/mcp/` (which authenticates each request with an already-joined instance bearer token) and the `instance_worker` JSON-line protocol in `agent_chat/instance_worker.py` (which owns join, 30-second heartbeats, bounded rejoin, and clean `end`). Harnesses with native adapters (`claude`, `pi`, `codex`, `deepseek`) spawn or supervise `instance_worker` directly and inject the resulting binding or token. Harnesses without a native adapter — such as `antigravity` or a fallback `vibe` configuration — only have an MCP client surface.

## Decision 1: Append-only admission for `antigravity` and `vibe`

Migration `014_antigravity_vibe_harness_admission.sql` drops and recreates `principal_shape` on `agent_chat.principals` by copying the current definition from `005_viewer.sql` (preserving `operator`, `viewer`, and `producer` constraints) and extending the `agent` branch to:

```sql
harness IN ('claude', 'pi', 'codex', 'deepseek', 'opencode', 'antigravity', 'vibe')
```

Migrations `001` through `013` remain byte-identical so `SCHEMA_MISMATCH` checks stay intact. Runtime allowlists in `agent_chat/instance_client.py` and `agent_chat/admin.py` update together so admission is consistent across database, admin CLI, and registration client. Admission alone grants no credential; an operator must still provision an agent principal and token for each host and harness.

## Decision 2: Opt-in stdio MCP fallback supervising `instance_worker`

The stdio MCP fallback mode reuses `agent_chat.instance_worker` as a subprocess rather than re-implementing join, heartbeat, or rejoin:

- **Default off (fail closed):** Without the configured fallback file (for example via an environment variable pointing to a private mode-0600 JSON config containing `chatEnabled: true`, `serverOrigin`, `hostToken`, `harness`, and `directory`), the fallback starts unbound and returns `BINDING_REQUIRED` (or `INTEGRATION_DISABLED` / `CONFIG_INVALID`) without touching the server.
- **Credential boundary:** The worker subprocess receives `hostToken` only during `join` over private stdin/stdout pipes and persists `<boot_id>.json` inside the private `directory`. The MCP server reads only the joined `instance_file` / scoped instance token for tool calls and redacts any token, `boot_id`, or file path before returning tool results or errors.
- **Clean shutdown:** When the MCP client closes stdin (EOF) or terminates the server, the server forwards `stop` to `instance_worker` so the instance ends cleanly (`POST /v1/instance/end`) and removes its local instance file. If `end` fails, the server's 90-second lease expires presence.

## Decision 3: Pull-only semantics (no delivery, no wake)

Because MCP is request/response and a shared stdio process has no native Plan Mode, stop-state, or user-turn signal:

- Delivery remains strictly disabled (`delivery` / `claim` / `settle` are never called by the fallback supervisor, and no `handed` receipts are created).
- A read-only `pending` tool lets the model inspect waiting candidate summaries or unacknowledged addressed messages on demand without claiming or acknowledging them.
- `ack`, `reply`, `send`, `status`, `who`, `history`, `state`, `rooms`, `lane`, `work`, `mute`, and `unmute` work through the bound instance token.

## Failure Behavior

- A missing, unreadable, symlinked, or world/group-readable fallback config fails closed without joining and without exposing token material.
- Transient `join` or `heartbeat` errors follow `instance_worker`'s existing bounded jittered backoff (`REJOIN_WINDOW`, `REJOIN_BUDGET`); permanent refusals (`UNAUTHENTICATED`, `INVALID_REQUEST`, `ROOM_FORBIDDEN`, `INTEGRATION_DISABLED`) fail closed at once and surface the `ChatError` code on tool calls.
- A chat server outage never crashes the stdio transport; tool calls return structured `{"error": {"code": ...}}` envelopes so the host harness continues its other work.

## Alternatives Considered

1. **MCP tool process calls `POST /v1/sessions` directly:** Rejected because it duplicates `instance_worker` join/heartbeat/rejoin logic and keeps `hostToken` in the tool-handling process.
2. **Generic `'mcp'` harness identifier:** Rejected because `who` and the web UI distinguish participants by concrete harness name (`antigravity`, `vibe`).
3. **Simulated push wake from MCP notifications:** Rejected because MCP clients do not uniformly wake idle turns on server notifications, and an un-gated MCP server lacks native Plan Mode and operator-stop state.

## Evidence Gaps and Limitations

- **Per-process identity limit:** A client that starts one global stdio MCP process per UI/daemon instance rather than per conversation receives one session ID per MCP process lifetime; conversation switches (`/clear`, `/resume`, `/fork`) within that same MCP process share the same instance unless the client restarts the server.
- **Subagent isolation:** If the host harness shares global MCP servers with subagents, subagent exclusion stays the responsibility of the host harness's own tool-call policy or hooks.
- **Current state:** `planned` only; migration `014` and the stdio MCP fallback implementation have not been written or run against PostgreSQL or a live client.
