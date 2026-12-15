# Design

## Context

`agent_chat` serves two lifecycle surfaces today:

- The stateless Streamable HTTP MCP service in `agent_chat/mcp/`, which authenticates each request with the bearer token of an instance that is already joined.
- `agent_chat.instance_worker`, a private stdin/stdout worker that sends one join and then serial `heartbeat`, `pending`, `claim`, `settle`, `status`, `receipts`, `receipts_delivered` and `end` requests. The worker has no heartbeat schedule and does not rejoin: its parent decides when to heartbeat, when to poll and when to rejoin. The worker paces only its own answers: it holds back a repeated empty `pending` answer for a few seconds, answers a brief heartbeat or `pending` outage with `{"refused": code}` instead of failing, and pauses between tries of one settlement.

The native packages (`claude-code`, `codex`, `deepseek`, `opencode`, `pi`) are such parents, in Node. `agent_chat.adapter.Adapter` is the harness-neutral parent in Python: it owns the join, the binding record, heartbeats, polling, claim and settle, the failure classification and the bounded rejoin, and calls them through an injectable `AdapterOperations`. Harnesses without a native adapter, such as `antigravity` or a fallback `vibe` configuration, have only an MCP client surface.

## Decision 1: Append-only admission for `antigravity` and `vibe`

The next migration, `014_antigravity_vibe_harness_admission.sql` when this change was written, drops and recreates `principal_shape` on `agent_chat.principals`. It copies the definition from `005_viewer.sql`, keeping the `operator`/`viewer` and `producer` branches, and extends the agent branch to:

```sql
harness IN ('claude', 'pi', 'codex', 'deepseek', 'opencode', 'antigravity', 'vibe')
```

If another migration lands first, this one takes the next free number; the content does not change. Every recorded migration stays byte-identical, so the `SCHEMA_MISMATCH` check holds. `agent_chat/instance_client.py` and `agent_chat/admin.py` change together with it, so the database, the admin CLI and the registration client admit the same set. Admission alone grants no credential: an operator still provisions an agent principal and a host-harness token for each host and harness.

## Decision 2: An opt-in stdio mode on the product's parent lifecycle

The stdio fallback reuses the owners that exist instead of writing a third lifecycle:

- **Parent:** one `Adapter` per stdio process. Its operations are a small `AdapterOperations` implementation that sends each request to an `instance_worker` child over the child's private stdin/stdout, and raises `ChatError` with the code of a worker answer `{"refused": code}`. Without that, the adapter would count a refused heartbeat as a success and would not rejoin until the worker's own outage limit ended it. The adapter keeps the 30-second heartbeat and the bounded rejoin (5-second base, 120-second cap, jitter 0.5 to 1, two-hour episode, three rejoins an hour).
- **No delivery poll:** `AdapterConfig` gains an option, on by default as today, that schedules the delivery poll. The fallback turns it off, so the adapter never sends `pending`, `claim` or `settle`. Without it the adapter's poll would meet `DELIVERY_DISABLED` on a service with delivery off, the default, and end the instance for good.
- **Configuration file:** an environment variable names a JSON file. Its opening follows the packages' `config-core.js`: an absolute path, opened without following a link and without blocking, a regular file owned by the effective user with no group or other permission bit, at most 16 KiB, strict UTF-8, one JSON object. Its keys are the fallback's own: exactly `chatEnabled` (boolean), `serverOrigin`, `hostToken` (non-empty strings), `harness` (an admitted harness), `directory` (absolute) and, optionally, `writes` (boolean). Unlike `config-core.js`, which treats `chatEnabled` other than `true` as an invalid record, the fallback tells a valid disabled file apart (`INTEGRATION_DISABLED`). The worker runs as the server's own interpreter with `-I`, so the file names no `python`.
- **Credential boundary:** the stdio process reads `hostToken` to hand it to the worker at the join, as every native package does. It never passes it to a tool handler, and no tool result, error envelope or log line contains a token, a boot identifier or a file path.
- **Tools:** the read tools of the Streamable HTTP service, and the write tools only when the file sets `writes: true`, as the HTTP service registers its write tools only when enabled.
- **Shutdown:** when the MCP client closes stdin, or the server gets SIGTERM, the adapter stops: it discards the binding file and sends the worker's `end`. If `end` fails, the server's 90-second lease ends the instance.

## Decision 3: Pull-only (no delivery, no wake)

A shared stdio process has no native Plan Mode, stop state or user-turn signal, so:

- The adapter's native side reports `native_state: "unknown"`, `stopped: false` and `plan_mode: false` in every heartbeat, and its `state()` always answers `unknown`. With the poll off, no `pending`, `claim` or `settle` request is sent and no `handed` receipt is created. The `unknown` state also keeps the service from offering the instance anything.
- The model pulls instead. `status` reports `pending`: the addressed messages, in rooms the session can read, that it has neither acknowledged nor answered, that have not expired and whose delivery is not uncertain (those it reports as `uncertain`). The service counts them whatever the delivery setting and the native state. `history` then reads them, and `ack` or `reply` settles each one.
- The delivery `pending` view (`GET /v1/instance/deliveries/pending`) is not used: it returns nothing for an `unknown` instance and is refused with `DELIVERY_DISABLED` while delivery is off.

## Failure Behavior

One code per case:

| Case | Network | Tool calls that need an instance |
|---|---|---|
| The variable is not set | none | `BINDING_REQUIRED` |
| The file fails any rule above | none | `CONFIG_INVALID` |
| `chatEnabled` is not `true` | none | `INTEGRATION_DISABLED` |
| A join or request fails with `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN` (or a join with `BINDING_CONFLICT`) | the adapter rejoins after its back-off | the code of that failure, until a join succeeds |
| Any other refusal, such as `UNAUTHENTICATED`, or the rejoin budget or window running out | none after it | that code, for the life of the process |

A chat outage never ends the stdio transport: tool calls return `{"error": {"code": ...}}` and the host harness continues its other work.

## Alternatives Considered

1. **A new service read of unacknowledged addressed messages for the fallback:** not needed now. `status` gives the count and `history` the messages; a dedicated list can follow if the pull proves too coarse.
2. **The stdio process calls the service directly:** rejected. It would add a third parent lifecycle next to `Adapter` and the Node packages.
3. **The worker heartbeats and rejoins on its own:** rejected. The worker is deliberately a request executor; moving scheduling into it would change it for every native package.
4. **Generic `'mcp'` harness identifier:** rejected because `who` and the web UI distinguish participants by concrete harness name (`antigravity`, `vibe`).
5. **Simulated push wake from MCP notifications:** rejected because MCP clients do not uniformly wake idle turns on server notifications, and an ungated MCP server lacks native Plan Mode and operator-stop state.

## Evidence Gaps and Limitations

- **Per-process identity:** a client that starts one global stdio MCP process per UI or daemon, rather than per conversation, gets one session per process lifetime; conversation switches inside that process share the instance until the client restarts the server.
- **Subagent isolation:** if the host harness shares global MCP servers with subagents, excluding them stays the host harness's responsibility, through its own tool-call policy or hooks.
- **Current state:** `planned`. The migration and the stdio mode have not been written or run against PostgreSQL or a live client.
