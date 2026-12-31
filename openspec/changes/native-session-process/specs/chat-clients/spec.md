## ADDED Requirements

### Requirement: The native worker answers as the Python worker does
`agent-chat-session worker` MUST take the frames of `agent_chat.instance_worker` on stdin, and MUST give the same answers, send the same HTTP requests, write the same binding record and keep the same time limits. It MUST end its instance when stdin closes and on SIGTERM.

#### Scenario: One conformance suite for both programs
- **WHEN** the worker conformance suite runs against the Python worker and against the native worker
- **THEN** every case passes on both, and no case is skipped

#### Scenario: The parent dies
- **WHEN** the parent of a joined native worker is killed and stdin closes
- **THEN** the worker removes its binding record, sends `end` and exits

#### Scenario: Unsafe binding record
- **WHEN** the record of the boot identifier exists with mode 0644
- **THEN** the join fails with `BINDING_FILE_UNSAFE` and sends no request

#### Scenario: Server does not answer
- **WHEN** the server accepts a request and sends nothing
- **THEN** the worker answers with the code that the Python worker gives, within 20 seconds of the frame

### Requirement: The native worker opens one connection for each request
The native worker MUST open one connection for each HTTP request and close it after the answer. Its HTTP client MUST NOT send a request again, follow a redirect or use a proxy. After a join it MUST connect only to the addresses that this join resolved.

#### Scenario: Two requests
- **WHEN** a joined worker sends two heartbeats
- **THEN** the server sees two connections, each with one request

#### Scenario: Connection closed without an answer
- **WHEN** the server reads a heartbeat and closes the connection without an answer
- **THEN** the client sends that request only once, and the worker answers `{"refused": "REQUEST_UNCERTAIN"}`

#### Scenario: Redirect
- **WHEN** the server answers with a redirect
- **THEN** no request goes to the new address

### Requirement: A package selects the native worker by its file
A package MUST start the native worker when `lib/native/` holds the program with the exact name for this system and machine, as a regular file with execute permission, and `AGENT_CHAT_NATIVE_WORKER` is not `0`. Otherwise it MUST start the Python worker while the release has one. It MUST NOT run a probe for this selection.

#### Scenario: Program present
- **WHEN** a session joins on a system for which the package has the program
- **THEN** one native worker runs for the session, with an empty environment, and no Python worker runs

#### Scenario: Program missing or not usable
- **WHEN** the program is missing, is for another machine only, is a link or has no execute permission
- **THEN** the package starts the Python worker

#### Scenario: Variable selects Python
- **WHEN** the harness runs with `AGENT_CHAT_NATIVE_WORKER=0`
- **THEN** the package starts the Python worker, also when a detached receiver starts it

#### Scenario: No program in a release without the Python worker
- **WHEN** the release has no Python worker and no usable program exists
- **THEN** the package reports `CHAT_WORKER_UNAVAILABLE` and turns chat off, and the harness goes on

### Requirement: A package starts at most one worker for a join
While the release has the Python worker, a package MUST start it once in place of the native worker, with the same boot identifier, when the operating system could not start the native program. When the native process has started, the package MUST NOT start a second worker for that join.

#### Scenario: Program cannot start
- **WHEN** the operating system refuses to start the selected program
- **THEN** the package starts the Python worker once, and the server gets one registration

#### Scenario: Program ends after its start
- **WHEN** the native process starts and ends without an answer to the join
- **THEN** no Python worker starts for that join, and the package handles it as a worker that failed

### Requirement: The package tarballs carry the native session program
Each package tarball of a release MUST carry `agent-chat-session` for each supported system and machine in `lib/native/`, as a static program with mode 0755, together with the licence of Go. Linux on amd64 and arm64 and macOS on arm64 MUST be supported. The release check MUST refuse a tarball without one of them.

#### Scenario: Program missing or with a wrong mode
- **WHEN** a tarball lacks a program, or holds one without mode 0755
- **THEN** the release check fails and names the file

#### Scenario: Two builds of one commit
- **WHEN** the release build runs twice on one commit with one Go version
- **THEN** the programs have equal digests

### Requirement: The marketplace entry installs the release archive
The Claude Code marketplace entry MUST name the zip of its own release at the URL of the tag. The zip MUST hold the files of the `claude-code` tarball with the same bytes and Unix modes, so a marketplace install has the native programs. The release check MUST refuse a zip that differs.

#### Scenario: Install from the marketplace
- **WHEN** Claude Code installs the plugin from the entry of a published release
- **THEN** each native program in `lib/native/` has mode 0755 and answers its probe

#### Scenario: Zip without the mode of a program
- **WHEN** the zip lacks a file of the tarball, or holds one without its Unix mode
- **THEN** the release check fails and names the file

### Requirement: One command builds the programs of a checkout
One command MUST build the programs of this host into the packages of a checkout. The pack step MUST build its own programs and MUST NOT take a file from `lib/native/` of the checkout.

#### Scenario: Start from a checkout
- **WHEN** a user runs the build command of a package README in a checkout and starts the package from it
- **THEN** the package selects the native worker, and git shows no new file

#### Scenario: Pack from a checkout with its own programs
- **WHEN** the release build packs a checkout in which somebody ran the build command
- **THEN** no tarball holds a file of that build

### Requirement: The stdio mode sends its requests in its own process
The stdio mode MUST send its lifecycle requests without a worker process. A heartbeat outage MUST become a failure only once the 90-second lease of the last confirmed heartbeat can have ended. After any other failure of a joined instance the mode MUST remove the binding record and send one `end` before it plans a rejoin. After a join it MUST connect only to the addresses that this join resolved.

#### Scenario: Join response lost
- **WHEN** the server commits a registration and its answer is lost
- **THEN** the mode keeps the binding record, sends no `end`, and the next try with the same boot identifier adopts the instance

#### Scenario: Short server outage
- **WHEN** the server is down for 10 seconds during a heartbeat and then answers again
- **THEN** the same instance stays and the next heartbeat runs on schedule

#### Scenario: Outage longer than the lease
- **WHEN** no heartbeat was confirmed for 90 seconds and the next one fails
- **THEN** the adapter withdraws the binding and rejoins after its back-off

#### Scenario: Client closes stdin during a stalled request
- **WHEN** the client closes stdin while the server holds a heartbeat without an answer
- **THEN** the process exits within 5 seconds, and an instance that it could not end waits for its lease

#### Scenario: Process killed
- **WHEN** the process gets SIGKILL
- **THEN** no process of the mode is left, and the 90-second lease ends the instance

### Requirement: `claude-code` selects the native receiver by a probe
When a hook of `claude-code` starts a receiver, it MUST start `agent-chat-session receiver` only when the program for this system and machine answers its probe with exactly its name within 1 second and `AGENT_CHAT_NATIVE_RECEIVER` is not `0`. Otherwise it MUST start the Node receiver. Both MUST use the same socket, lock and frame formats.

#### Scenario: Good probe
- **WHEN** the first prompt of a session starts a receiver and the program answers its probe
- **THEN** one native process runs for the receiver and the worker of the session, and no Node receiver and no Python worker runs

#### Scenario: No good probe
- **WHEN** the program is missing, does not answer within 1 second or gives another answer
- **THEN** the hook starts the Node receiver and the session joins

#### Scenario: Variable selects Node
- **WHEN** Claude Code runs with `AGENT_CHAT_NATIVE_RECEIVER=0`
- **THEN** each new receiver is the Node receiver

### Requirement: The native receiver of `claude-code` is for Linux only
The native receiver is for Linux only. On every other system the hook MUST start the Node receiver without a probe, and that receiver MUST select its worker as every package does. `agent-chat-session receiver` MUST exit with an error, before it reads the config or sends a request, on a system on which it has no clock that counts the time of a suspend.

#### Scenario: Session on macOS
- **WHEN** a hook starts a receiver on macOS on Apple silicon and the package has the program
- **THEN** the hook runs no probe, one Node receiver starts, and it starts the native worker and no Python worker

#### Scenario: Receiver without its clock
- **WHEN** `agent-chat-session receiver` starts on macOS
- **THEN** it exits with an error at once, sends no request and writes no file

### Requirement: The native receiver behaves as the Node receiver does
The native receiver MUST give the hooks the same replies as the Node receiver, and MUST keep its rules for Plan Mode, mute, retries, the rejoin limits, the owner watch, a setup change, the idle release and a reservation across a suspend.

#### Scenario: One black-box suite for both receivers
- **WHEN** the receiver suite runs with the Node receiver and the Python worker, and again with the native receiver
- **THEN** every case passes on both
- **AND** only these results differ: the number of processes, which process sends `end` after a kill, the takeover, and what follows an operation that does not return

#### Scenario: Plan Mode
- **WHEN** an addressed message waits and the session is in Plan Mode
- **THEN** the receiver claims nothing and its heartbeat reports Plan Mode

#### Scenario: Host suspended during a reservation
- **WHEN** the host is suspended after a claim until the reservation has ended
- **THEN** the receiver hands nothing over and settles the attempt as uncertain

### Requirement: The native receiver names its process and its boot identifier in a pointer file
Before each join the native receiver MUST write one pointer file for the native session into the state directory, through a temporary file and a rename, while it holds the bind lock. The file MUST have mode 0600 and MUST hold only the process identifier, the start time of the process and the boot identifier of the join.

#### Scenario: Join
- **WHEN** a native receiver sends its registration
- **THEN** the pointer already names this process and the boot identifier of that registration, and holds no token

#### Scenario: Rejoin with a new boot identifier
- **WHEN** the receiver rejoins with a new boot identifier
- **THEN** the pointer names the new one before the registration is sent

### Requirement: The native receiver ends the instance of a killed process before it joins
After it has won the session socket, a native receiver MUST read the pointer once, at its start. Before each join until its own first join succeeds, it MUST send `end` for the instance of a process that is gone, with the token and to the origin of that instance's record, for at most 3 seconds, unless an earlier `end` was confirmed. It MUST NOT read the pointer for a rejoin.

#### Scenario: Kill and next prompt
- **WHEN** the native process gets SIGKILL and the next prompt starts a new one
- **THEN** the server gets `end` for the old instance and then the new registration, and the session joins without a wait for the lease

#### Scenario: Registration that commits late
- **WHEN** the `end` is refused with `UNAUTHENTICATED`, the registration of the killed process commits after it, and the join gets `BINDING_CONFLICT`
- **THEN** the receiver still has the old token, sends `end` again before its next join, and that join succeeds

#### Scenario: Server does not answer
- **WHEN** the server does not answer the `end` within 3 seconds
- **THEN** the receiver goes on with its join and its normal back-off, and sends the `end` again before the next join

#### Scenario: Rejoin
- **WHEN** a receiver that has joined before loses its instance and rejoins, and the pointer names another process
- **THEN** it sends no `end` for the instance of that process

### Requirement: A takeover needs the socket and a process that is gone
A native receiver MUST NOT end the instance that a pointer names unless it holds the session socket and that exact process is gone: its process identifier does not run, or runs with another start time. It MUST ignore a pointer or a record that is not a regular file of the user with mode 0600 and one link, that is malformed, or whose record names another native session.

#### Scenario: Socket path missing and owner alive
- **WHEN** the socket path of a live receiver was removed and a second receiver starts
- **THEN** the second one sends no `end`, its join gets `BINDING_CONFLICT`, and the first instance stays live

#### Scenario: Owner stopped but not gone
- **WHEN** the process that the pointer names is stopped by a signal and does not answer
- **THEN** no other receiver ends its instance

#### Scenario: Process identifier used again
- **WHEN** another process runs with the process identifier of the pointer and another start time
- **THEN** the receiver counts the named process as gone and ends the old instance

#### Scenario: Unsafe pointer
- **WHEN** the pointer is a link, has another mode or names the record of another native session
- **THEN** the receiver sends no `end` and joins with its normal back-off

### Requirement: The native receiver removes only its own pointer
At a clean end the native receiver MUST remove the pointer while it holds the bind lock, only when the pointer still names its own boot identifier, and before it releases the listener. When it cannot take the bind lock it MUST leave the pointer.

#### Scenario: Clean end
- **WHEN** a session ends normally
- **THEN** the pointer and the binding record are gone, and the server got `end`

#### Scenario: Successor during a clean end
- **WHEN** a new receiver starts while the old one ends, also when it won the socket because the socket path of the old one was missing
- **THEN** the pointer that the new receiver wrote stays

### Requirement: A signal ends the instance of the native receiver
On SIGTERM, SIGINT or SIGHUP the native receiver MUST end its instance, as at a session end, and exit.

#### Scenario: Hang-up
- **WHEN** a joined native receiver gets SIGHUP
- **THEN** the server gets `end` for its instance and the process exits

### Requirement: The native receiver exits when an operation does not return
The network part of one worker operation MUST end after 20 seconds. When an operation has not returned after 22 seconds, the native receiver MUST stop accepting connections, send `end` with the token in memory for at most 3 seconds and without access to a file, and exit, also when that `end` fails.

#### Scenario: Blocked file system call
- **WHEN** a call to the state directory blocks during an operation and does not return
- **THEN** the process sends `end` at 22 seconds and starts its exit no later than 25 seconds after the start of the operation

#### Scenario: Slow server only
- **WHEN** the server does not answer an operation and nothing else blocks
- **THEN** the operation fails within 20 seconds, the process stays, and the receiver handles the failure as the Node receiver does

#### Scenario: Recovery
- **WHEN** the process has exited after a blocked call and the state directory works again
- **THEN** the next prompt starts a new process, which joins

### Requirement: The native receiver keeps its credentials in the process
The native receiver MUST NOT put the host token or an instance token into an argument, an environment variable, the pointer, its output or a log, and MUST disable its core dumps before it reads a credential.

#### Scenario: Run with a takeover
- **WHEN** a session joins, is killed, and a new process ends the old instance and joins
- **THEN** no argument, environment, pointer or output of either process holds a token

#### Scenario: Core dumps cannot be disabled
- **WHEN** the program cannot disable its core dumps
- **THEN** its probe fails, and the hook starts the Node receiver

## RENAMED Requirements

- FROM: `### Requirement: Fallback tool calls use the binding that the worker wrote`
- TO: `### Requirement: Fallback tool calls use the binding record of the instance`

## MODIFIED Requirements

### Requirement: Fallback tool calls use the binding record of the instance
When it serves the tools itself, the stdio mode MUST use for a tool call the instance token of the live binding record. In both forms its join and lifecycle requests MUST apply the client's origin rules without the internal-service HTTP allowance.

#### Scenario: Internal service origin over HTTP
- **WHEN** `serverOrigin` is an HTTP origin that is not on a loopback address
- **THEN** no request is sent, and every tool call that needs an instance fails with `INVALID_ORIGIN`

### Requirement: Fallback stdio MCP mode manages one pull-only instance
An opt-in stdio mode in `agent_chat.mcp` MUST run one instance through `agent_chat.adapter.Adapter` with its delivery poll off, and MUST start no worker process. It MUST NOT send a `pending`, `claim` or `settle` request, MUST work whether or not the service enables delivery, and MUST end the instance when stdin closes.

#### Scenario: Enabled fallback joins, serves tools, and ends cleanly
- **WHEN** the stdio MCP server runs with a valid enabled configuration and an admitted harness
- **THEN** the adapter joins from the process itself, registering with the token digest only, and heartbeats every 30 seconds with `native_state` `unknown`
- **AND** tool results and error envelopes contain no token, boot identifier or file path
- **AND** closing stdin discards the binding file and sends `end`

#### Scenario: The model pulls addressed messages
- **WHEN** addressed messages wait for the fallback session on a service with delivery disabled
- **THEN** the `status` tool reports them in its `pending` count and `history` returns them
- **AND** no `pending`, `claim` or `settle` request is sent and no `handed` receipt is created, then or later

#### Scenario: A tool call before the first join has finished
- **WHEN** a tool call that needs an instance arrives while the first join is still running
- **THEN** it fails at once with `NOT_JOINED`

#### Scenario: Outage and refusal
- **WHEN** a join or request fails with `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN`, or a join with `BINDING_CONFLICT` or `INSTANCE_LIMIT`
- **THEN** the adapter rejoins after its jittered back-off, and until a join succeeds a tool call that needs an instance fails with the code of that failure
- **AND** while the mode still ends the failed instance and its binding file is already gone, that code can be `STALE_INSTANCE`
- **AND** after `UNAUTHENTICATED` the adapter does not rejoin, and every such tool call fails with `UNAUTHENTICATED` for the life of the process
- **AND** in both cases the stdio server keeps serving and returns no credential

#### Scenario: The adapter's poll stays on by default
- **WHEN** a caller builds an `Adapter` without the new option
- **THEN** the adapter polls and claims as before

### Requirement: The instance worker loads the standard library only
While a release has the Python worker, the process `python -I -m agent_chat.instance_worker` MUST load no third-party module. The native worker MUST contain only the Go standard library and code of this repository. Each worker MUST apply the same rules to a value in a request frame as the server's request models do, except that it accepts a message or receipt ID only as a UUID with or without its hyphens. The server stays the authority for validation.

#### Scenario: Import of the worker
- **WHEN** a client install that has the Python worker imports `agent_chat.instance_worker`
- **THEN** pydantic is not loaded, and no other module from outside the standard library and `agent_chat` is

#### Scenario: Modules of the native program
- **WHEN** the build lists the modules in `agent-chat-session`
- **THEN** it names no module other than this repository

#### Scenario: A value that the server refuses
- **WHEN** a request frame carries a heartbeat state, a settlement, a message ID or a receipt ID that the server's request model refuses
- **THEN** the worker answers `INVALID_REQUEST` and ends, and sends no request with that value

## REMOVED Requirements

### Requirement: Fallback stdio MCP mode runs one worker process at a time
**Reason**: The stdio mode starts no worker process.
**Migration**: "The stdio mode sends its requests in its own process" keeps the 90-second rule for a refused heartbeat and the end of the old instance before a rejoin.
