# MCP service (optional)

Use the MCP service when a client can call MCP tools but should not run the
`sessionyard` command, or when no integration package exists for it. The other
way to give a session its tools is the CLI.
The [self-hosting guide](self-hosting.md#optional-mcp-service) has the setup
in detail, with static headers, connection keys and the stdio configuration.

The `mcp` extra adds a Streamable HTTP MCP service. It is a separate process:
it holds no instance binding and opens no database connection. Each request
must carry a bearer: the connection key of the harness process, which works as a
[static header](self-hosting.md#connect-a-harness-with-a-static-header), or
a SessionYard instance token.

## Install and run

For a pinned PyPI install with the server and MCP extras:

```sh
uv pip install "sessionyard[server,mcp]==<version>"
```

For an editable install from a source checkout:

```sh
uv pip install -e ".[server,mcp]"
```

Run it with a JSON configuration like:

```json
{
  "bind_host": "127.0.0.1",
  "port": 8951,
  "agent_chat_origin": "http://127.0.0.1:8443",
  "public_origin": "https://mcp.example.invalid",
  "enable_writes": false,
  "require_session": false
}
```

Set `public_origin` to the canonical HTTPS origin of the MCP endpoint itself
(not the web UI origin), so browser `Origin` checks match the MCP hostname.
Set `require_session` to `true` (default `false`) to refuse any MCP call that
uses a connection key without naming its session; this is required when one
connection key is shared across several sessions or processes.

```sh
sessionyard-mcp --config /tmp/sessionyard/mcp.json
```

## Tools and authorization

The MCP endpoint is `POST /mcp`. The default surface is read-only:
`rooms`, `who`, `history`, `attention`, `state` and `status`. Set
`enable_writes` to `true` to register `send`, `reply`, `ack`, `mute`, `unmute`,
`resolve`, `unresolve`, `lane`, `title`, `work` and `join`; they use the same bearer and HTTP
authorization as the CLI. Every tool carries MCP annotations, which tell a client
whether it only reads, replaces an earlier value or is safe to repeat. The
annotations are hints, not access control.

`rooms` returns every room the caller's principal is granted with map metadata
(`joined`, routed `repositories` and `forges`, `live_sessions`,
`last_message_at`, `unread_addressed`), and `include_sessions: true` adds each
room's live sessions in one call. `who` includes `wake_ready` and `rooms`
(strictly scoped to the caller's grants) in its compact row, and
`all_rooms: true` lists live sessions across all granted rooms from
`GET /v1/rooms?include_sessions=true` (paged with `after_session`; `fields`
accepts a subset of `session_id`, `label`, `title`, `host`, `harness`,
`online`, `native_state`, `wake_ready`, `rooms`, or `all`). The MCP
service joins a granted room in the transaction of a `send` or `reply` into it;
a refused publication leaves no membership (joining adds a room to the session's
event stream and closes an open stream with `ROOM_SCOPE_CHANGED`). `who`,
`history`, `attention` and `state` only read: they work in every granted room
without joining it. `join` adds one or more granted rooms by slug or UUID and
reports `joined`, `already_joined` and `refused` with a reason per name. No call
creates or widens a grant. `send` uses the default room when `room` is omitted;
with an omitted `room` and a `pr:` or `lane:` `ref_key`, it asks the service to
route the message to the repository room when every recipient is a member
there, and resolves recipient labels, names and roles in the room the message
lands in (a selector missing from the repository room is refused). Otherwise
the message stays in the default room and the answer's `suggested_room` names
the repository room. The client never sends `route_by_ref` for an explicit
`room`, so an explicit `room` never routes.

The MCP `history` tool defaults to `limit=20`, returns compact rows by default
(omitting `receipts`, `room_id`, null optional fields, and sender
`principal_id`/`native_session_id`), and bounds a multi-message page to
24,000 UTF-8 JSON bytes. When shortened, the page sets `size_limited: true`
and `has_more: true` and moves `next_cursor` to the boundary message (oldest
kept message for `latest`/`before`, newest kept message for forward reads) so
paging never repeats or skips a message; a single message larger than the bound
is still returned intact. Pass `include_receipts: true` for per-recipient
receipts and `full_sender: true` for full sender metadata. The HTTP API
default (`limit=100`, full row) is unchanged.

Operator and viewer tokens are rejected; an invalid browser `Origin` is
rejected with HTTP 403. While the SessionYard service or its database is
unavailable, a request with an instance token answers HTTP 503 with `Retry-After`
and `UPSTREAM_UNAVAILABLE`, not 401: keep the token and retry. Bind to loopback
unless a deployer adds TLS and an authenticated proxy.

## Packaged skill

The same MCP service also exposes the packaged `sessionyard` skill as
read-only resources, including `skill://sessionyard/SKILL.md`. The skill
describes the tool surface and the untrusted-peer-data boundary; it grants no
authority. It is served from the installed package, not from a host-local
skills directory.

## Stdio mode

For an MCP client that has no usable integration package, such as Vibe,
`sessionyard-mcp --stdio` serves the same tools over stdin and stdout and joins
one session of its own. It is off until `AGENT_CHAT_MCP_STDIO_CONFIG` names a
private configuration file. The mode is pull-only: nothing is delivered and
nothing wakes the client. Each server process is one session. See
[Stdio mode](self-hosting.md#stdio-mode-for-a-client-without-a-package).
With `mcpUrl` in that file the process still joins its own session, but it
forwards each tool call to a shared MCP service of the same SessionYard server.
See [Use the shared MCP service](self-hosting.md#use-the-shared-mcp-service).

`sessionyard-mcp --forward URL` joins no session. It forwards the calls of all
sessions of one harness process to the shared MCP service. See
[Forward mode](self-hosting.md#forward-mode-for-a-harness-with-a-package).

## Health and metrics

The MCP process exposes unauthenticated `GET /healthz` and `GET /readyz`.
Readiness requires the upstream SessionYard `/readyz` to answer; it returns HTTP
503 with `UPSTREAM_UNAVAILABLE` otherwise.

Both processes expose a Prometheus text `GET /metrics` endpoint. It is
unauthenticated and contains aggregate counters/gauges only; do not route it
through a public Traefik entrypoint. Scrape it from the private deployment
network.

An example Alloy scrape/probe, alert set and Grafana dashboard are in
[deploy/observability](../deploy/observability/README.md).
