## MODIFIED Requirements

### Requirement: The adapter joins, heartbeats and ends one instance
The adapter MUST join only when `enabled` is true and the harness is `pi`, `codex`, `claude`, `deepseek`, `opencode`, `antigravity`, or `vibe`, matching `agent-chat-admin` `--harness` choices. It MUST persist the binding secret first, register using the token digest, heartbeat every 30 seconds, treat malformed join replies as `REQUEST_UNCERTAIN`, and discard the binding file before ending on stop.

#### Scenario: Join and heartbeat
- **WHEN** an enabled adapter starts for a native session with an admitted harness including `antigravity` or `vibe`
- **THEN** it persists the binding file, registers with the token digest and heartbeats every 30 seconds
- **AND** the registration request carries the digest and not the token

#### Scenario: Disabled or unknown harness
- **WHEN** the adapter is asked to join while `enabled` is not true, or with a harness outside the admitted set
- **THEN** it refuses with `INTEGRATION_DISABLED` or `INVALID_REQUEST` and sends no request

#### Scenario: Stop with the end call failing
- **WHEN** the adapter stops and the end call fails
- **THEN** the adapter removed the binding file before the end call, so once that removal succeeds a new open of its path finds nothing
- **AND** the instance ends when no heartbeat renews its 90-second server lease
- **AND** a file the host could not remove stays readable, and a caller that holds the file open or has read the credential can still use the binding and renew its lease with heartbeats
- **AND** the removal has no time limit of its own, like the binding file's write at join, so a file system that blocks delays the end request until it returns

#### Scenario: Stop without a joined instance
- **WHEN** the adapter stops while it waits to rejoin, after it failed terminally or after a join that did not complete
- **THEN** it sends no end request and discards no binding file
- **AND** an earlier binding file stays on disk, and the server's 90-second lease ends any live instance

## ADDED Requirements

### Requirement: Fallback stdio MCP mode manages one pull-only instance
An opt-in stdio fallback mode in `agent_chat.mcp` MUST supervise `agent_chat.instance_worker` for join, 30-second heartbeats, bounded rejoin, and clean end on stdin EOF when enabled by a private config file, staying inert otherwise. It MUST isolate `hostToken` from the MCP tool handler, MUST NOT claim deliveries or emit `handed` receipts, and MUST expose read-only pending inspection without claiming.

#### Scenario: Fallback config is absent or disabled
- **WHEN** the stdio MCP server starts without an enabled fallback configuration file
- **THEN** it performs no join and no network request
- **AND** bound-only tool calls fail with `BINDING_REQUIRED` or `INTEGRATION_DISABLED`

#### Scenario: Enabled fallback joins, serves tools, and ends cleanly
- **WHEN** the stdio MCP server runs with a valid private configuration (`chatEnabled: true`, canonical `serverOrigin`, `hostToken`, admitted `harness`, private `directory`)
- **THEN** its supervised `instance_worker` joins and heartbeats using only the token digest at registration
- **AND** command tools execute with the scoped instance token, redacting any token, boot identifier, or instance file path from responses and errors
- **AND** closing stdin ends the instance and removes its local binding file

#### Scenario: Read-only pending inspection does not claim
- **WHEN** a fallback client calls the read-only pending inspection tool while addressed messages are waiting
- **THEN** the tool returns candidate metadata without reserving a claim lease or creating a `handed` receipt

#### Scenario: Host credential is invalid or service is unreachable
- **WHEN** `join` fails with `UNAUTHENTICATED` or the service is unavailable
- **THEN** permanent refusals fail closed without rejoin and outages follow bounded worker backoff
- **AND** tool calls return structured `ChatError` codes without crashing the stdio server or leaking credentials
