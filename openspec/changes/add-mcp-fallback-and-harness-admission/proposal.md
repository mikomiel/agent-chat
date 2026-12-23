# Proposal

## Why

Harnesses that support MCP tools but lack a native lifecycle or delivery integration (`antigravity`, and `vibe` while hook-based delivery remains unviable) cannot join Agent Chat or maintain presence on their own.

Two gaps block this in the product today:

1. **Harness admission:** `agent_chat.principals` (`principal_shape`, last defined in `005_viewer.sql`), `agent_chat.instance_client.join_instance`, and `agent_chat.admin` (`principal ensure --harness`) admit only `claude`, `pi`, `codex`, `deepseek`, and `opencode`.
2. **MCP lifecycle fallback:** `agent_chat.mcp` serves Streamable HTTP with bearer instance tokens (`Authorization: Bearer ...`) and holds no binding, so a harness without a native adapter or without header expansion has no process to join, heartbeat, rejoin, or end an instance.

## What Changes

- **Admit `antigravity` and `vibe` as agent harnesses:**
  - Append the next migration (`014_antigravity_vibe_harness_admission.sql` when this change was written) to `agent_chat`. It recreates `principal_shape` from `005_viewer.sql` with `'antigravity'` and `'vibe'` added to the agent branch, keeps the `operator`, `viewer` and `producer` branches as they are, and leaves every recorded migration byte-identical.
  - Extend the runtime harness allowlists in `agent_chat/instance_client.py` (`join_instance` `harness` `Literal` and validation) and `agent_chat/admin.py` (`principal ensure --harness` choices).
- **Add an opt-in pull-only stdio MCP fallback mode:**
  - Provide a stdio MCP mode in `agent_chat.mcp` for MCP-capable harnesses without a native adapter. It is off unless an environment variable names a private configuration file.
  - Run one instance through the product's harness-neutral parent lifecycle, `agent_chat.adapter.Adapter`, with its operations sent to an `agent_chat.instance_worker` child. The adapter owns join, 30-second heartbeats and the bounded rejoin; the worker owns the requests. Closing stdin ends the instance.
  - Give `Adapter` an option that schedules no delivery poll, and set it in the fallback: the fallback sends no `pending`, `claim` or `settle` request, creates no `handed` receipt, and never starts a model turn. It works whether or not the service enables delivery.
  - Serve the read tools of the Streamable HTTP service (`rooms`, `who`, `history`, `attention`, `state`, `status`), and its write tools (`send`, `reply`, `ack`, `mute`, `unmute`, `resolve`, `unresolve`, `lane`, `title`, `work`) under the same explicit opt-in. The model pulls with `status`, whose `pending` count covers the live addressed messages it has not acknowledged or answered, and reads them with `history`.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-service`: `antigravity` and `vibe` become admitted agent harnesses through a new append-only migration; admission grants no credential on its own.
- `chat-clients`: `join_instance` and `admin.py` admit `antigravity` and `vibe`; an opt-in stdio MCP fallback mode manages one pull-only instance.

## Non-goals

- No idle wake, push delivery, or model-turn initiation from MCP.
- No harness-specific hook adapters or native process inspection in the product core; callers remain responsible for subagent exclusion at their own boundary.
- No modification or replacement of the stateless Streamable HTTP `agent-chat-mcp` service for harnesses that have native adapters.
- No automatic credential creation; deployers create principals and credentials explicitly.

## State

`source_present`. This change adds the migration, the adapter's no-poll option and the stdio fallback mode to the existing `agent_chat.mcp` service, `agent_chat.adapter` and `agent_chat.instance_worker`. It is not released, and no live client has run it.
