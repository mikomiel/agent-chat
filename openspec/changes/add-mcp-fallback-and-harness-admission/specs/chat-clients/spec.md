## MODIFIED Requirements

### Requirement: The adapter joins, heartbeats and ends one instance
The adapter MUST join only when `enabled` is true and the harness is an admitted agent harness, MUST persist the binding secret first and then register with the agent credential and only the digest of that secret, and MUST heartbeat every 30 seconds by default. It MUST treat a join response that does not name exactly the session, instance, room, host and harness as `REQUEST_UNCERTAIN`. On stop it MUST discard the held instance's binding file, then end the instance.

#### Scenario: Join and heartbeat
- **WHEN** an enabled adapter starts for a native session
- **THEN** it persists the binding file, registers with the token digest and heartbeats every 30 seconds
- **AND** the registration request carries the digest and not the token

#### Scenario: Disabled or unknown harness
- **WHEN** the adapter is asked to join while `enabled` is not true, or with another harness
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
An opt-in stdio mode in `agent_chat.mcp` MUST run one instance through `agent_chat.adapter.Adapter` with its delivery poll off, sending each request to an `agent_chat.instance_worker` child. It MUST NOT send a `pending`, `claim` or `settle` request, MUST work whether or not the service enables delivery, and MUST end the instance when stdin closes.

#### Scenario: Enabled fallback joins, serves tools, and ends cleanly
- **WHEN** the stdio MCP server runs with a valid enabled configuration and an admitted harness
- **THEN** the adapter joins through the worker, registering with the token digest only, and heartbeats every 30 seconds with `native_state` `unknown`
- **AND** tool results and error envelopes contain no token, boot identifier or file path
- **AND** closing stdin discards the binding file and sends the worker's `end`

#### Scenario: The model pulls addressed messages
- **WHEN** addressed messages wait for the fallback session on a service with delivery disabled
- **THEN** the `status` tool reports them in its `pending` count and `history` returns them
- **AND** no `pending`, `claim` or `settle` request is sent and no `handed` receipt is created, then or later

#### Scenario: Outage and refusal
- **WHEN** a join or request fails with `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN`
- **THEN** the adapter rejoins after its jittered back-off, and until a join succeeds a tool call that needs an instance fails with the code of that failure
- **AND** after `UNAUTHENTICATED` the adapter does not rejoin, and every such tool call fails with `UNAUTHENTICATED` for the life of the process
- **AND** in both cases the stdio server keeps serving and returns no credential

### Requirement: Fallback configuration fails closed
The stdio mode MUST start an instance only when an environment variable names a private configuration file that sets `chatEnabled: true`, and MUST send no request otherwise. It MUST open that file with the rules of the integration packages' `config-core.js`, MUST accept only the fallback's own keys, and MUST NOT pass `hostToken` to a tool handler.

#### Scenario: Fallback variable is not set
- **WHEN** the stdio MCP server starts without the configuration variable
- **THEN** it sends no request
- **AND** every tool call that needs an instance fails with `BINDING_REQUIRED`

#### Scenario: Fallback file is unsafe or invalid
- **WHEN** the named file is a link, not a regular file, owned by another user, with any group or other permission bit, larger than 16 KiB, not strict UTF-8 JSON, or holds a missing, extra or invalid key
- **THEN** the server sends no request
- **AND** every tool call that needs an instance fails with `CONFIG_INVALID` and names no path

#### Scenario: Fallback is disabled
- **WHEN** the named file is valid and `chatEnabled` is not `true`
- **THEN** the server sends no request
- **AND** every tool call that needs an instance fails with `INTEGRATION_DISABLED`

#### Scenario: The adapter's poll stays on by default
- **WHEN** a native package or other caller builds an `Adapter` without the new option
- **THEN** the adapter polls and claims as before
