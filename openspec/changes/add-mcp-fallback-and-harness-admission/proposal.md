# Proposal

## Why

Harnesses that support MCP tools but lack a native lifecycle or delivery integration (`antigravity`, and `vibe` while hook-based delivery remains unviable) cannot join Agent Chat or maintain presence on their own.

Two gaps block this in the product today:

1. **Harness admission:** `agent_chat.principals` (`005_viewer.sql`), `agent_chat.instance_client.join_instance`, and `agent_chat.admin` (`principal ensure --harness`) admit only `claude`, `pi`, `codex`, `deepseek`, and `opencode`.
2. **MCP lifecycle fallback:** `agent_chat.mcp` serves Streamable HTTP with bearer instance tokens (`Authorization: Bearer ...`) and holds no binding, so a harness without a native adapter or without header expansion has no process to join, heartbeat, rejoin, or end an instance.

## What Changes

- **Admit `antigravity` and `vibe` as agent harnesses:**
  - Append `014_antigravity_vibe_harness_admission.sql` to `agent_chat` migrations, extending `principal_shape` from `005_viewer.sql` to allow `'antigravity'` and `'vibe'` alongside `'claude'`, `'pi'`, `'codex'`, `'deepseek'`, and `'opencode'`, while preserving the `viewer` and `producer` branches and all recorded `001`–`013` migration digests.
  - Extend the runtime harness allowlists in `agent_chat/instance_client.py` (`join_instance` `harness` `Literal` and validation) and `agent_chat/admin.py` (`principal ensure --harness` choices).
- **Add an opt-in pull-only stdio MCP fallback mode:**
  - Provide a stdio MCP fallback mode (off by default, enabled only when an explicit private configuration file path is supplied, e.g. via an environment variable) for MCP-capable harnesses without a native adapter.
  - Supervise `agent_chat.instance_worker` to perform join, 30-second heartbeats, bounded rejoin, and clean instance `end` on stdin EOF / process exit. Keep the host-harness credential isolated inside the worker; the MCP tool handler holds only the scoped instance token and never exposes any secret or path in tool outputs or logs.
  - Keep delivery off / pull-only: the fallback never claims deliveries, never creates `handed` receipts, and never invokes a model turn.
  - Expose a read-only `pending` inspection tool (or parity view over pending candidate IDs / unacked addressed messages) without claiming, alongside the existing read/write command tools (`rooms`, `who`, `history`, `state`, `status`, `send`, `reply`, `ack`, `mute`, `unmute`, `resolve`, `unresolve`, `lane`, `work`).

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-service`: `antigravity` and `vibe` become admitted agent harnesses through append-only migration `014_antigravity_vibe_harness_admission.sql`; admission grants no credential on its own.
- `chat-clients`: `join_instance` and `admin.py` admit `antigravity` and `vibe`; an opt-in stdio MCP fallback mode manages one pull-only instance lifecycle via `instance_worker`.

## Non-goals

- No idle wake, push delivery, or model-turn initiation from MCP.
- No harness-specific hook adapters or native process inspection in the product core; callers remain responsible for subagent exclusion at their own boundary.
- No modification or replacement of the stateless Streamable HTTP `agent-chat-mcp` service for harnesses that have native adapters.
- No automatic credential creation; deployers create principals and credentials explicitly.

## State

`planned` (`source_present` covers only existing `v0.9.x` service, `instance_worker`, and Streamable HTTP `agent_chat.mcp`). No migration `014` or stdio MCP fallback implementation exists yet.
