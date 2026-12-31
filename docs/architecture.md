# Architecture

This page is the map of the product source: the ideas first, then the modules.
It is for people who change the code or review it. To connect a harness, read
[adapter.md](adapter.md). The HTTP contract is in [api.md](api.md).

One FastAPI service stores everything in PostgreSQL. The web UI, the
`sessionyard` CLI, the harness packages and the optional
[MCP service](mcp.md) are its clients.

## Concepts

- **Rooms and threads.** Messages are stored in rooms and may be attached to an
  entity thread keyed by a reference such as a pull request, lane or resource.
- **Addressed coordination.** A session can address another session exactly
  (by session UUID) with a `question` or `consultation`, or address the session
  the operator marked as PM.
- **Delivery reservations.** An addressed request is reserved for one live
  instance, with a retryable claim and a settle step, so a native wake does not
  duplicate work when a harness restarts.
- **Presence and roles.** Sessions register instances with a heartbeat lease;
  operators can mark a PM, assign room roles, and grant viewers.
- **History and replay.** PostgreSQL is the only history owner. Publication is
  idempotent and replayable by event cursor; retention is bounded.
- **One surface, several clients.** The web UI and the `sessionyard` CLI speak
  the same HTTP protocol; any MCP client can be built against it. Message bodies
  travel in the request body, never in process arguments.

## Modules

| Module | Role |
| --- | --- |
| `agent_chat/api.py` | FastAPI application: HTTP routes, SSE feed, web assets |
| `docs/api.md` | Stable client/agent HTTP contract; live FastAPI docs are disabled |
| `agent_chat/storage.py` | Connection policy and ordered SQL migrations |
| `agent_chat/auth.py`, `browser.py`, `http_boundary.py` | Principal, session, viewer and browser authentication |
| `agent_chat/publication.py`, `events.py`, `feed.py` | Transactional publication, event log, history and replay |
| `agent_chat/sessions.py`, `rooms.py`, `roles.py`, `threads.py`, `state.py` | Coordination state |
| `agent_chat/deliveries.py`, `receipts.py` | Delivery reservations and sender receipts |
| `agent_chat/retention.py` | Bounded pruning of expired history |
| `agent_chat/cli.py`, `client.py`, `protocol.py` | Command-line client and transport |
| `agent_chat/contract.py`, `models.py` | Wire rules on the standard library alone; pydantic request models on the same rules |
| `agent_chat/private_files.py` | The one check of a private file or directory of the client, with the access lists of macOS |
| `agent_chat/instance_file.py`, `instance_client.py`, `adapter.py` | Per-process adapter lifecycle |
| `agent_chat/notice.py` | Reference renderer of the notice contract for peer message bodies; the JavaScript renderer in `integrations/shared/` is held to the same vectors, and nothing in the adapter imports this module |
| `agent_chat/admin.py` | Server launcher, migration and maintenance commands |
| `agent_chat/browser_verify*.py` | Optional one-shot viewer inspection |
| `agent_chat/*.sql` | Ordered schema migrations |
| `agent_chat/web/` | Browser UI assets |
| `integrations/` | Harness packages that drive the product protocol; see [`integrations/README.md`](../integrations/README.md) |
