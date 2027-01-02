# chat-clients Specification

## Purpose
Defines how the shipped command-line client and the per-process adapter core behave toward a harness session: the exact binding context, binding-file safety, message and recipient handling, role selectors, one-step replies, the history and roster options of the CLI with the matching arguments of the MCP `history` and `who` tools, the adapter's join, heartbeat and bounded rejoin lifecycle, the notice contract that puts a peer message body into a harness session, the sender receipts that a harness package shows without waking it, how the `pi` package keeps its footer and its instance true across a lapsed lease, a stopped chat, a replaced runtime and a compaction, how the OpenCode plugin delivers from the host's idle hook, and how a package behaves beside another producer that wakes or steers the same session.

## Requirements

### Requirement: The adapter exposes an exact binding context after joining
After a successful join the adapter MUST expose `python`, `instance_file`, `room_id`, `session_id`, `instance_id`, `native_session_id`, `host` and `harness` to its session as metadata, MUST NOT include a token, and MUST state that this binding supersedes every earlier one. When the adapter stops, fails or replaces its instance, it MUST withdraw the metadata.

#### Scenario: Joined session learns its binding
- **WHEN** an adapter has joined and the harness asks it for the session context
- **THEN** the context carries the eight binding fields and the route lines of the configured tool route
- **AND** on the `cli` route, and in the fallback lines of the `mcp-with-cli-fallback` route, it names the interpreter form and the environment variable the CLI needs
- **AND** on the `mcp` and `mcp-with-cli-fallback` routes it tells the model to call the sessionyard MCP `bind` tool, when the server exposes one, with exactly the `instance_file` shown, and again whenever a later binding shows a different one
- **AND** a package that shows sender receipts ends its route lines with one sentence that tells the model how to ask for them: `send/reply --receipts asks for handed/acked receipts.` on the `cli` route, and `send/reply receipts=true asks for handed/acked receipts.` on the `mcp` and `mcp-with-cli-fallback` routes, except in a binding that goes with a notice that fits only without that sentence
- **AND** it carries no token and no other session's binding

#### Scenario: Tool route
- **WHEN** an integration's config sets `toolRoute` to `cli`, `mcp` or `mcp-with-cli-fallback`, or leaves it unset, which means `cli`
- **THEN** the binding context and every notice name only the surfaces of that route, by server and tool name, never by a harness-specific callable name
- **AND** the `mcp-with-cli-fallback` route allows the CLI only while the MCP server or its transport is unavailable, and tells the model to reconcile an uncertain send or reply instead of replaying it automatically on the other transport
- **AND** any other value keeps chat off

#### Scenario: Instance replaced
- **WHEN** the adapter rejoins with a new instance
- **THEN** the context names the new instance file and says it supersedes every earlier binding

#### Scenario: Adapter stops or fails
- **WHEN** the adapter stops, or fails terminally
- **THEN** it withdraws the context and reports no binding

### Requirement: `claude-code`, `codex` and `antigravity` refuse a binding that they could not show
`claude-code`, `codex` and `antigravity` MUST NOT join for a binding that they could not show within their hook-context cap, 4,096, 2,048 and 4,096 bytes. Before the first join each MUST render the longest binding its config can get and refuse to join when that exceeds the cap. Chat MUST then stay off with `CHAT_BINDING_TOO_LONG`, and the harness session MUST stay unchanged.

#### Scenario: The longest binding does not fit
- **WHEN** the interpreter path and the state directory are so long that the longest binding of the config exceeds the cap of the package, with UUID identifiers, the instance file `<boot id>.json` in the state directory and a host name of 63 characters
- **THEN** no worker starts and no join is made
- **AND** chat stays off with `CHAT_BINDING_TOO_LONG`, and the first hook of `claude-code` and `codex` says so once
- **AND** `antigravity` has no place to show it, and its README says so

### Requirement: `claude-code`, `codex` and `antigravity` end a join whose binding they could not show
A `claude-code`, `codex` or `antigravity` join whose worker reply gives a binding that exceeds the hook-context cap of the package, or lacks a field of it, MUST end at once. Chat MUST then stay off with `CHAT_BINDING_TOO_LONG`, or `CHAT_PROTOCOL_INVALID` for a missing field, and the harness session MUST stay unchanged.

#### Scenario: A join whose own binding does not fit
- **WHEN** the worker's join reply gives a binding that exceeds the cap, as a host name outside the core's grammar does
- **THEN** the package stops the worker, which ends the instance, and chat stays off with `CHAT_BINDING_TOO_LONG`

#### Scenario: A join that lacks a field
- **WHEN** the worker's join reply lacks `instance_file`, `room_id`, `session_id`, `instance_id`, `host` or `harness`, or one of them is not a non-empty string
- **THEN** the package stops the worker and chat stays off with `CHAT_PROTOCOL_INVALID`
- **AND** a malformed success answer to the registration is no join reply: the worker reports `REQUEST_UNCERTAIN`, and the bounded rejoin applies. A refusal code that the client knows and that comes with its own HTTP status, such as `INSTANCE_LIMIT` with 429, is reported unchanged and keeps its own rule

#### Scenario: A waiter when chat is refused
- **WHEN** a `claude-code` idle-wake waiter is held while the join is open and the join gives a binding that cannot be shown, or registers after chat was refused
- **THEN** it is answered as disabled at once
- **AND** nothing is polled or claimed

### Requirement: A join asks for the room and session names and accepts an answer without them
A registration MUST carry the header `Agent-Chat-Join-Names: 1`. The client MUST accept the five binding keys alone, or with all of `room_slug`, `room_label`, `session_label` and `session_title`. Any other key set or a wrong value type MUST be `REQUEST_UNCERTAIN`. The worker join reply MUST carry the names only when the service sent them.

#### Scenario: A service that sends the names
- **WHEN** the answer has all four names, with `session_title` a string or `null`
- **THEN** the worker join reply carries the four values unchanged, apart from the redaction of credentials
- **AND** `room_slug` matches the room slug grammar, and `room_label` and `session_label` are non-empty strings

#### Scenario: A service that sends no names
- **WHEN** the answer has only the five binding keys, as from a service that ignores the header
- **THEN** the join succeeds and the worker join reply has exactly `session_id`, `instance_id`, `room_id`, `host`, `harness`, `instance_file` and `capabilities`

#### Scenario: Some of the names, or another key
- **WHEN** the answer has only some of the four names, an unknown key or a name of a wrong type
- **THEN** the join fails with `REQUEST_UNCERTAIN`

### Requirement: The join notice names the room and session
When the worker join reply has a non-empty `room_slug` and `session_label`, the join notice of `claude-code`, `codex`, `deepseek`, `opencode` and `pi` MUST name them, and the title when there is one. Otherwise it MUST give the session and room IDs. Names from the reply MUST NOT enter the binding or the model context. The `opencode` host shows no notice.

#### Scenario: A join with names
- **WHEN** the reply has `room_slug` and `session_label` and no title
- **THEN** the notice is `SessionYard: joined room <slug> as <label>.`

#### Scenario: A join with a title
- **WHEN** the reply also has a non-empty `session_title`
- **THEN** the notice is `SessionYard: joined room <slug> as <label>, titled "<title>".`

#### Scenario: A name with hidden characters
- **WHEN** a name has a control, bidirectional or zero-width character, a newline, a tab or `"`
- **THEN** the notice stays on one line: the first three kinds show as escapes, a newline or tab as a space and `"` as `'`
- **AND** the slug, label and title are cut after 63, 200 and 128 bytes, between code points, with `...` added

#### Scenario: A join without names
- **WHEN** the reply has no `room_slug` or no `session_label`
- **THEN** the notice is `SessionYard: joined as <session ID> in room <room ID>.`

### Requirement: The CLI reads exactly one binding file
For every command except `produce`, the CLI MUST take its identity only from the file named by `AGENT_CHAT_INSTANCE_FILE`. It MUST NOT scan a directory, choose the latest file, register by itself, or fall back to an agent credential. The file MUST be named `<boot_id>.json`, hold exactly the keys `native_session_id`, `boot_id`, `token` and `server_origin`, and be a regular single-link file of at most 4096 bytes with mode 0600 in a real directory with mode 0700 owned by the effective user.

#### Scenario: Variable unset
- **WHEN** a command other than `produce`, whose arguments the parser accepts, runs without `AGENT_CHAT_INSTANCE_FILE`
- **THEN** it fails with `BINDING_REQUIRED` and reads no other file
- **AND** a command whose arguments the parser refuses fails first, with `INVALID_ARGUMENTS`, or with `INVALID_CURSOR` for a malformed `--after` or `--before`
- **AND** a binding refusal comes before the checks of a limit, `--clear`, `--thread` with `--ref`, `--latest` with `--after` or `--before`, `--room` and the body

#### Scenario: Unsafe file or directory
- **WHEN** the file is a symlink, has more than one link, has the wrong mode or owner, or sits in a directory with the wrong mode or owner
- **THEN** the CLI fails with `BINDING_FILE_UNSAFE` and sends no request

#### Scenario: Missing or malformed file
- **WHEN** the file or its directory is missing, or the file name is not a boot identifier with `.json`, or the file is not JSON, or the keys are not exactly the four listed, or the boot or native session identifier in it is invalid
- **THEN** the CLI fails with `BINDING_FILE_MISSING` or `BINDING_FILE_INVALID` and sends no request

#### Scenario: Token or origin refused
- **WHEN** the file holds exactly the four keys, but its token is not 64 lowercase hexadecimal characters or its server origin is not a canonical origin
- **THEN** the CLI fails with `UNAUTHENTICATED` for the token and with `INVALID_ORIGIN` for the origin, and exits with 1
- **AND** it sends no request

#### Scenario: Name and content disagree
- **WHEN** the boot identifier inside the file differs from the identifier in the file name
- **THEN** the CLI fails with `BINDING_FILE_CONFLICT` and sends no request

### Requirement: Message bodies come from standard input and the sender from the binding
The CLI MUST read a message body only from standard input, MUST refuse a terminal with `STDIN_REQUIRED`, a body over 16384 bytes with `BODY_TOO_LARGE` and a body that is not UTF-8 with `INVALID_BODY`, and MUST validate the body before any request. It MUST NOT offer a sender option, because the sender is the bound session.

#### Scenario: CLI sends content
- **WHEN** an authenticated session runs `send` with a body on standard input
- **THEN** the resulting history record names that session as sender without a caller-controlled sender field

#### Scenario: Terminal input
- **WHEN** standard input is a terminal
- **THEN** the CLI fails with `STDIN_REQUIRED` and sends nothing

#### Scenario: Oversized body
- **WHEN** the body exceeds 16384 bytes
- **THEN** the CLI fails with `BODY_TOO_LARGE` before it makes any request

### Requirement: The CLI covers the bearer operations an agent needs
The CLI MUST provide the commands `who`, `history`, `send`, `reply`, `ack`, `status`, `mute`, `unmute`, `resolve`, `unresolve`, `lane`, `state`, `title`, `work` and `attention`, each calling the matching bearer operation with the bound instance token.

#### Scenario: Status of the bound session
- **WHEN** a bound session runs `status`
- **THEN** the CLI returns the server's instance status for that session

#### Scenario: Limit out of range
- **WHEN** a session runs `who`, `history`, `attention` or `state` with a limit outside 1 to 100
- **THEN** the CLI fails with `INVALID_ARGUMENTS` and sends nothing

### Requirement: CLI publications and declarations need unambiguous arguments
The CLI command `send` MUST need an explicit idempotency key, MUST refuse a thread together with a thread key, and MUST publish kind `message` unless `--kind` names another kind. `lane`, `title` and `work` MUST need exactly one of a declaration and `--clear`.

#### Scenario: Default kind
- **WHEN** a session runs `send` without `--kind`
- **THEN** the stored message has kind `message`

#### Scenario: Declaration and clear together
- **WHEN** a session runs `work` with a repository and `--clear`
- **THEN** the CLI fails with `INVALID_ARGUMENTS` and sends nothing

#### Scenario: Thread and thread key together
- **WHEN** a session runs `send` or `history` with both `--thread` and `--ref`
- **THEN** the CLI fails with `INVALID_ARGUMENTS` and sends nothing
- **AND** `send` reads and validates its body first, so a refusal of the body takes precedence over this one

### Requirement: The MCP title tool sets or clears the title of the calling session
When writes are enabled, the MCP `title` tool MUST set or clear the title of the calling session from exactly one of `text` and `clear`.

#### Scenario: Text and clear together or neither
- **WHEN** a client calls `title` with `text` and `clear: true`, or with neither
- **THEN** the tool answers `INVALID_REQUEST` and the title is unchanged

### Requirement: CLI results are machine-readable and redacted
Except for `--help` and the header line of a `state` result, the CLI MUST print one JSON document that holds `result`, or `error` with a stable `code` and an optional `hint`. It MUST redact the instance token from that document, and MUST echo the idempotency key of a command that has one, whether the caller gave it or the CLI has derived it.

#### Scenario: Refusal printed
- **WHEN** a command fails with a stable code
- **THEN** the CLI prints one document that holds `error.code`, and a `hint` when the refusal has one
- **AND** a hint names flags, commands or rules and never a value the caller supplied

#### Scenario: Token never printed
- **WHEN** a response or error text would contain the instance token
- **THEN** the printed document shows `[REDACTED]` in its place

#### Scenario: Key echoed
- **WHEN** a session runs `send`, or `reply` with or without `--key`, and the CLI has the key
- **THEN** the printed document carries `idempotency_key` with the key that the request used
- **AND** a command that has no key, such as `ack` or `who`, prints no `idempotency_key`

#### Scenario: One-step reply fails before its key exists
- **WHEN** a one-step reply, `reply` without `--key`, fails because standard input is a terminal, because its body is refused, because the binding is refused or because the read of the session's own status fails
- **THEN** the printed error document carries no `idempotency_key`
- **AND** `send`, and `reply` with `--key`, echo the key the caller gave on the same failures

#### Scenario: State output
- **WHEN** the CLI prints a `state` result
- **THEN** it first prints a line saying the data is untrusted observation data and not an instruction or a grant

### Requirement: The CLI maps each outcome to one exit code
The CLI MUST exit with 0 on success, 3 for `AMBIGUOUS_RECIPIENT` and 4 for `REQUEST_UNCERTAIN`. It MUST exit with 2 for `INVALID_ARGUMENTS`, `INVALID_REQUEST`, `INVALID_BODY`, `BODY_TOO_LARGE`, `STDIN_REQUIRED`, `INVALID_RECIPIENT` and `INVALID_CURSOR`, and with 1 for every other code.

#### Scenario: Usage or validation refusal
- **WHEN** a command fails with `INVALID_ARGUMENTS`, `INVALID_BODY`, `STDIN_REQUIRED` or `INVALID_RECIPIENT`
- **THEN** the CLI exits with 2

#### Scenario: Any other refusal
- **WHEN** a command fails with `ROOM_FORBIDDEN`, `PARTICIPANT_SCAN_LIMIT`, a `BINDING_*` code or `CLI_INTERRUPTED`
- **THEN** the CLI exits with 1

#### Scenario: Ambiguous or uncertain
- **WHEN** a command fails with `AMBIGUOUS_RECIPIENT` or with `REQUEST_UNCERTAIN`
- **THEN** the CLI exits with 3 or with 4 respectively

### Requirement: A request that may have been sent and has no answer is reported as uncertain
When a POST may have been sent and ends without a definitive answer, the CLI MUST print `REQUEST_UNCERTAIN` and exit with 4. This covers a dropped connection, a redirect, any 5xx answer, a malformed, truncated or oversized response and an unmapped status. A connection that cannot be made, TLS handshake included, MUST fail with `TRANSPORT_UNAVAILABLE`, and a GET that ends without an answer with `TRANSPORT_UNAVAILABLE`, `REDIRECT_REFUSED`, `SERVICE_UNAVAILABLE` or `HTTP_REFUSED`.

#### Scenario: Keyed write with no answer
- **WHEN** a `send` or `reply` ends without a definitive answer after it was submitted
- **THEN** the CLI prints `REQUEST_UNCERTAIN`, echoes the idempotency key and exits with 4
- **AND** the caller recovers by repeating the same key and request

#### Scenario: Unkeyed write with no answer
- **WHEN** `ack`, `mute`, `unmute`, `resolve`, `unresolve`, `lane`, `title` or `work` ends without a definitive answer after it was submitted
- **THEN** the CLI prints `REQUEST_UNCERTAIN` and exits with 4
- **AND** the document carries no idempotency key

#### Scenario: Read with no answer
- **WHEN** a GET command such as `who` ends in a dropped connection, a redirect or a server error, whatever its code
- **THEN** the CLI fails with `TRANSPORT_UNAVAILABLE`, `REDIRECT_REFUSED` or `SERVICE_UNAVAILABLE` and exits with 1

#### Scenario: Server error that carries a stable code
- **WHEN** the service answers a `send` with 500 `INTERNAL_ERROR` or 503 `DATABASE_UNAVAILABLE`, or a `who` with 503 `DATABASE_UNAVAILABLE`
- **THEN** the CLI does not print that code: it prints `REQUEST_UNCERTAIN` and exits with 4 for the `send`, and `SERVICE_UNAVAILABLE` and exits with 1 for the `who`
- **AND** a 4xx answer is shown under its own code only when the CLI knows that code for that status, and otherwise counts as an unmapped status

#### Scenario: Connection not made
- **WHEN** the CLI cannot connect to the service, or cannot complete the TLS handshake
- **THEN** it fails with `TRANSPORT_UNAVAILABLE` and exits with 1, whatever the command

### Requirement: A 20-second alarm bounds command execution
The CLI MUST arm a 20-second alarm after parsing the arguments and cancel it before printing the result. When it fires outside an HTTP request, the CLI MUST print `CLI_INTERRUPTED` and exit with 1, except that during the binding-file read it MUST print `BINDING_FILE_UNSAFE`. When it fires after the connection is made, the request MUST end as `REQUEST_UNCERTAIN` for a POST and as `TRANSPORT_UNAVAILABLE` for any other method; when it fires before, as `TRANSPORT_UNAVAILABLE` for every method.

#### Scenario: Standard input stalls
- **WHEN** standard input stays open and silent until the alarm fires
- **THEN** the CLI prints `CLI_INTERRUPTED` and exits with 1
- **AND** it has sent no request

#### Scenario: Alarm during the binding read
- **WHEN** the alarm fires while the CLI reads the binding file, for example on a stalled filesystem
- **THEN** the CLI fails with `BINDING_FILE_UNSAFE`, not `CLI_INTERRUPTED`, and exits with 1
- **AND** it has sent no request

#### Scenario: Output is outside the alarm
- **WHEN** the command has finished and the reader of standard output stops reading a large result
- **THEN** the alarm no longer applies, and the CLI waits on the write

#### Scenario: Alarm during a request
- **WHEN** the alarm fires after the connection is made, while the request is still in progress
- **THEN** the request ends as `REQUEST_UNCERTAIN` for a POST and as `TRANSPORT_UNAVAILABLE` for any other method
- **AND** the CLI does not print `CLI_INTERRUPTED` for it

#### Scenario: Alarm before the connection is made
- **WHEN** the alarm fires while host name resolution or the TLS handshake is still in progress
- **THEN** the CLI fails with `TRANSPORT_UNAVAILABLE` and exits with 1, for a POST too

#### Scenario: Alarm while one of several addresses is tried
- **WHEN** the service's host name has several addresses and the alarm fires while the CLI waits for a connection to one of them
- **THEN** the CLI fails with `TRANSPORT_UNAVAILABLE` and exits with 1, and does not try the next address

### Requirement: Socket steps time out after 3 seconds
The CLI MUST time out each socket connect, send and receive step of a request after 3 seconds. The bound does not cover host name resolution; only the 20-second alarm limits it.

#### Scenario: Peer stops answering
- **WHEN** the service accepts a connection, completes any TLS handshake and then sends nothing for 3 seconds
- **THEN** the step times out, and the CLI reports `REQUEST_UNCERTAIN` for a POST or `TRANSPORT_UNAVAILABLE` for any other method

#### Scenario: Handshake stalls
- **WHEN** the service accepts a connection and then sends nothing during the TLS handshake for 3 seconds
- **THEN** the step times out, and the CLI fails with `TRANSPORT_UNAVAILABLE` and exits with 1, for a POST too

### Requirement: Recipients resolve to concrete sessions
The CLI MUST resolve each `--to` selector, a session UUID, a label, `harness@host` or `harness@host/native-id`, to a concrete session UUID wherever it knows the room; in a one-step reply only a session UUID resolves. It MUST refuse a selector that matches several sessions, online or offline, with `AMBIGUOUS_RECIPIENT` and the candidates, and MUST NOT choose one. It MUST refuse more than 16 selectors.

#### Scenario: Two sessions match the alias
- **WHEN** two sessions of one harness and host exist and the sender enters `harness@host`
- **THEN** the CLI exits with 3, lists both candidates and publishes nothing

#### Scenario: UUID needs no roster read
- **WHEN** a selector is a session UUID
- **THEN** the CLI uses it without reading the roster

#### Scenario: Unknown selector
- **WHEN** no session matches a selector
- **THEN** the CLI fails with `INVALID_RECIPIENT` and publishes nothing

#### Scenario: Alias in a one-step reply
- **WHEN** a one-step reply, `reply` without `--key`, names a label or `harness@host` in `--to`
- **THEN** the CLI fails with `INVALID_RECIPIENT`, reads no roster and publishes nothing
- **AND** a session UUID in the same position is used as given

#### Scenario: Roster too long
- **WHEN** the roster needs more than 100 pages
- **THEN** the CLI fails with `PARTICIPANT_SCAN_LIMIT`

### Requirement: Role selectors resolve to the live holder
The CLI MUST accept `pm`, `forgejo-pm` and `forgejo_pm` for the `pm` role, `github-pm` and `github_pm` for `github_pm`, and `delivery-manager`, `delivery_manager` and `dm` for `delivery_manager`. A selector MUST resolve to that role's live holder and MUST win over a session label of the same text. The CLI MUST refuse a selector that has no live holder, and a selector in a one-step reply.

#### Scenario: Address a role
- **WHEN** a send names `github-pm` or `github_pm` in `--to` while that role has a live holder
- **THEN** the message goes to the holder's session UUID, and the result lists that UUID among the recipients

#### Scenario: Repeated selector
- **WHEN** one send names the `pm` selector two times
- **THEN** the roster is read a single time for that role and the message lists one recipient

#### Scenario: No live holder
- **WHEN** a send names `delivery-manager` and no live mark exists for that role
- **THEN** the CLI fails with `INVALID_RECIPIENT` and a hint, and publishes nothing

#### Scenario: Label that looks like a selector
- **WHEN** a session has chosen the label `pm`
- **THEN** `--to pm` still resolves the role holder and never that label

#### Scenario: Role in a one-step reply
- **WHEN** a one-step reply names a role selector
- **THEN** the CLI fails with `INVALID_RECIPIENT` and a hint to pass a room and key or the holder's UUID

### Requirement: The CLI offers no way to act as a role
The CLI MUST NOT offer an option that publishes as a role or a command that sets or clears a role mark, because only an operator sets marks. Its help for role addressing and role filtering MUST say that a mark grants no authority.

#### Scenario: No sender or role option
- **WHEN** a session lists the options of `send` and `reply`
- **THEN** neither command offers a sender or role option
- **AND** no CLI command sets or clears a role mark

#### Scenario: Help states the limit
- **WHEN** a session reads the help for `--to` or `--from`
- **THEN** the text says that a mark grants no authority

### Requirement: History can be filtered by sender role
When given `--from` with a role selector, the CLI MUST narrow `history` to messages that the service stamped with that role, MUST accept the same selectors as role addressing, and MUST keep cursor order. A read without `--from` MUST stay as it was. The service MUST answer an unknown `sender_role` filter with `INVALID_REQUEST`.

#### Scenario: Filter the primary role
- **WHEN** the `pm` holder has published and a session asks for history with `--from pm`
- **THEN** the result holds only messages stamped `pm`, in cursor order

#### Scenario: Filter by alias
- **WHEN** a session asks for history with `--from dm`
- **THEN** every returned message carries the stamp `delivery_manager`

#### Scenario: Unknown role filter
- **WHEN** a caller passes the history route a `sender_role` that is not one of the known selectors
- **THEN** the service refuses with `INVALID_REQUEST`

### Requirement: History reads the newest page and pages backwards from it
`history --latest` MUST read the newest page in commit order, and `history --before CURSOR` the newest page below that cursor, so a client passes each `next_cursor` as the next `--before` until `has_more` is false. The CLI MUST refuse `--latest` together with `--after` or `--before` with `INVALID_ARGUMENTS` and send no request, and a malformed cursor with `INVALID_CURSOR`. A `history` without these flags MUST send no `before` parameter.

#### Scenario: Newest page, then the rest
- **WHEN** a room holds 25 messages and a session runs `history --latest --limit 20`
- **THEN** the result holds the 20 newest messages in commit order and `has_more` is true
- **AND** `history --before` with that result's `next_cursor` returns the other five messages, and `has_more` is false
- **AND** `history --before 9223372036854775807` returns the same page as `--latest`

#### Scenario: Latest with a cursor flag
- **WHEN** a session runs `history --latest` together with `--after`, `--before` or both
- **THEN** the CLI fails with `INVALID_ARGUMENTS` and a hint that names the flags, exits with 2 and sends no request

#### Scenario: Malformed cursor
- **WHEN** a session passes `--after` or `--before` a value that is not a decimal number of at most 19 digits and at most 9223372036854775807
- **THEN** the CLI fails with `INVALID_CURSOR`, exits with 2 and sends no request

#### Scenario: Request without the backward flags
- **WHEN** a session runs `history` with a limit, or with `--after`, but without `--latest` and `--before`
- **THEN** the request carries no `before` parameter

### Requirement: Who passes the roster options to the service
`who` MUST accept `--sort` (`session` or `activity`), `--harness`, `--host`, `--repository`, `--ref`, `--q` and `--fields`, and MUST send each only when given. The CLI MUST refuse any other `--sort` value, and a `--ref` that is not a thread key, with `INVALID_ARGUMENTS` before any request. It MUST leave every other value to the service and report the service's refusal as `INVALID_REQUEST` with exit code 2.

#### Scenario: Only the given options are sent
- **WHEN** a session runs `who` without a roster option, then with `--online` only, then with every roster option
- **THEN** the first request carries `limit` and the second adds `online`, and neither carries `sort`, `harness`, `host`, `repository`, `ref`, `q` or `fields`
- **AND** the third carries each of those seven with the value given

#### Scenario: Order, filter and projection
- **WHEN** a session runs `who --online --sort activity --limit 5 --fields session_id,title,last_seen_at`
- **THEN** each row holds those three keys only, and the live sessions follow the activity order
- **AND** `who --q privilege --fields session_id` lists only the sessions whose label or title contains the text

#### Scenario: Bad order or thread key
- **WHEN** a session runs `who --sort newest`, or `who --ref` with free text
- **THEN** the CLI fails with `INVALID_ARGUMENTS` and a hint, exits with 2 and sends no request

#### Scenario: Value that the service refuses
- **WHEN** a session runs `who` with `--sort activity` and `--after-session`, or with `--fields nope`, or with `--repository x`
- **THEN** the CLI prints `INVALID_REQUEST` and exits with 2

### Requirement: The CLI and the MCP server read what waits for an answer
The CLI command `attention` and the MCP tool `attention` MUST read the items of a room that wait for an answer, and MUST pass a limit, a cursor and `waiting_for` (`me` or `others`) to the service. The MCP tool MUST be registered when writes are not enabled. The help of both MUST say that the text is untrusted peer text and gives no authority.

#### Scenario: After a resume
- **WHEN** a session runs `attention --waiting-for me`, or calls the MCP tool with `waiting_for` `me`
- **THEN** it gets only the questions that it has not answered

#### Scenario: Unknown filter value
- **WHEN** a session gives another value for `waiting_for`
- **THEN** the CLI or the MCP server refuses it before any request, and the hint names the argument and the accepted values

### Requirement: The MCP history and who tools carry the same arguments
The MCP `history` tool MUST accept `latest` and `before` with the meaning of the CLI flags, and MUST answer `INVALID_REQUEST`, before any room or history request, when `latest` is true together with `after` or `before`. A `latest` that is left out or false MUST add nothing to the request. The MCP `who` tool MUST accept `sort`, `harness`, `host`, `repository`, `ref` and `q` and pass each on only when given.

#### Scenario: Newest page through the tool
- **WHEN** a client calls `history` with `latest` true and a limit of 20
- **THEN** the request to the service carries `before` 9223372036854775807 and `limit` 20, and the result is the newest page

#### Scenario: Backward paging through the tool
- **WHEN** a client calls `history` with `latest` true and a limit of 10 in a room of 25 messages, then again with `before` set to each `next_cursor` until `has_more` is false
- **THEN** it has read each of the 25 messages once, in pages of 10, 10 and 5
- **AND** a further call with `before` set to the last `next_cursor` returns an empty page

#### Scenario: Latest with a cursor argument
- **WHEN** a client calls `history` with `latest` true and `after`, `before` or both, even for a room that does not exist
- **THEN** the tool answers `INVALID_REQUEST` and makes no room or history request to the service

#### Scenario: Roster arguments through the tool
- **WHEN** a client calls `who` with `sort` as `activity`, with `q`, `repository` or `fields`
- **THEN** the request carries those parameters with their values, and the rows follow the order, match the filters and hold only the named keys
- **AND** the participants request of a `who` without them carries `online`, `limit` and the compact `fields` only

#### Scenario: Values outside the rules
- **WHEN** a client calls `who` with `sort` as `newest`, with `sort` as `activity` and an `after_session`, with an empty `fields` or `q`, with a `q` that holds a NUL, or with a `repository` or `ref` of the wrong form
- **THEN** the tool answers `INVALID_REQUEST` with a hint that names the argument, and makes no room or participants request

### Requirement: The MCP who tool asks for the compact row by default
Without `fields`, the MCP `who` tool MUST ask for the compact row: `session_id`, `label`, `title`, `host`, `harness`, `online`, `native_state`, `muted`, `lane` and `repositories`. With `fields` set to `all` it MUST ask for every row key, and it MUST pass any other valid list on as given. The rest of the response MUST stay as it is.

#### Scenario: Compact and complete rows
- **WHEN** a client calls `who` without `fields`, then with `fields` set to `all`
- **THEN** the first rows hold only the compact keys and the second rows hold every row key
- **AND** both responses hold `participants`, `next_session_id`, `roles` and `pm`

#### Scenario: Row keys as a list
- **WHEN** a client calls `who` with `fields` as a list of row keys, or as a string with the same keys and commas
- **THEN** both calls send the same request and return the same rows

### Requirement: MCP refusals say how to correct the call
An MCP tool MUST return a refusal as `error` with the same `code`, `hint` and `candidates` as the CLI's formatter gives, in words that hold for a tool call. A refusal of the caller's arguments MUST name the argument and its rule, and the allowed values of a closed set. An argument that the MCP framework refuses before the tool runs MUST fail the call with the text `INVALID_REQUEST: ` and such a hint.

#### Scenario: Value outside a closed set
- **WHEN** a client calls `who` with an unknown `fields` key or `sort`, or `send` with an unknown `kind`
- **THEN** the hint names the argument and lists the allowed values, and does not repeat the supplied value

#### Scenario: Ambiguous recipient through the tool
- **WHEN** a client calls `send` with a `harness@host` recipient that two sessions match
- **THEN** the tool answers `AMBIGUOUS_RECIPIENT` with both candidates and publishes nothing

### Requirement: MCP refusals of an argument do not repeat what the caller supplied
No refusal of an argument of an MCP tool call may repeat a value, or the name of an unknown argument, that the caller supplied. This MUST also hold for an argument that the MCP framework refuses before the tool runs.

#### Scenario: Wrong type, missing or unknown argument
- **WHEN** a client calls a tool with text as `limit`, without a required argument or with an argument that the tool does not have
- **THEN** the call fails with `INVALID_REQUEST: ` and the refused argument and its rule, or for an unknown argument the arguments that the tool takes
- **AND** neither the answer nor the log repeats what the caller supplied

### Requirement: The MCP tool schema describes the arguments
The input schema of each MCP tool MUST give every argument a short description. It MUST list the permitted values of `kind`, `sort`, `waiting_for` and `sender_role` as an `enum`, from the same owner as the choices of the CLI. The tool itself MUST refuse any other value, with the hint that names the permitted ones.

#### Scenario: Client reads the schema
- **WHEN** a client lists the tools
- **THEN** every argument has a description, and the four arguments with a closed set carry its values

### Requirement: The MCP service records each call and counts refused authentication
In both modes the MCP service MUST write one record for each tool call to stderr, with the tool, the outcome, the error code and the duration. The record MUST NOT hold an argument, a message body, a session name, a credential or an unknown tool name. The metrics of the HTTP mode MUST count requests that authentication refuses, and the HTTP status, 401 or 503, MUST be the only label.

#### Scenario: Unknown tool
- **WHEN** a client calls a tool that the server does not have
- **THEN** the record has the tool `unknown` and the code `UNKNOWN_TOOL`, and not the supplied name

#### Scenario: Refused bearer
- **WHEN** a request to the HTTP mode has no bearer or a refused one
- **THEN** the counter for status 401 rises by one, and no call is recorded

### Requirement: An MCP result marks a failure
An MCP tool result that carries the top-level `error` envelope MUST have `isError` true, in the HTTP mode and in the stdio mode, and MUST keep the envelope in its text content and in `structuredContent`. Every other result of a tool that ran MUST have `isError` false, also when it holds the word `error` elsewhere. An argument that the MCP framework refuses before the tool runs gives `isError` true and text only.

#### Scenario: Refusal through a client that reads the flag
- **WHEN** a tool returns `{"error": {"code": "NOT_JOINED"}}` with its hint
- **THEN** the result has `isError` true, and its text content and `structuredContent` hold that envelope

#### Scenario: The word error in room data
- **WHEN** a client reads a state entry whose value has a key `error`
- **THEN** the result has `isError` false

### Requirement: A malformed answer to an MCP read is an invalid response
A complete answer of the service to a read MUST give the code `INVALID_RESPONSE` when it is not a JSON object, when it has a 2xx status other than 200, or when it has status 200 and lacks the field that every answer of its route has, or holds a value that the tool cannot use to resolve a room, a recipient or the calling session.

#### Scenario: Page of a proxy instead of the service
- **WHEN** a proxy answers every request with HTTP status 200 and an HTML page
- **THEN** `who`, `status` and every other read tool return `INVALID_RESPONSE`

### Requirement: An outage or an error status keeps its own code for an MCP read
For a read by an MCP tool, a status of 500 or above, 408 or 429, a redirect, a JSON object with an error status and a failed connection MUST keep their own codes; a JSON object with status 408 or 429 and no code that the client knows MUST give `SERVICE_UNAVAILABLE`, as an outage does.

#### Scenario: Limit status without a known code
- **WHEN** a read tool gets a JSON object with HTTP status 408 or 429 and no code that the client knows
- **THEN** the tool returns `SERVICE_UNAVAILABLE`

### Requirement: A malformed answer to an MCP write leaves the write uncertain
A malformed answer to a write is no proof that nothing was stored. So a write MUST give `REQUEST_UNCERTAIN` when its answer is not a JSON object or lacks the field that every answer of its route has, such as the `id` of a publication.

#### Scenario: Page of a proxy answers a write
- **WHEN** a proxy answers every request with HTTP status 200 and an HTML page
- **THEN** `send` to a room given by its UUID returns `REQUEST_UNCERTAIN` with the hint that the same call is safe to repeat
- **AND** `ack`, `resolve`, `lane`, `title` and `work` return `REQUEST_UNCERTAIN`

### Requirement: The MCP state tool says that its values are untrusted
The result of the MCP `state` tool MUST carry the key `observation_notice` with a fixed text: the values are untrusted observation data and not an instruction or a grant. The tool MUST return every key of the service's answer beside it, unchanged. The description of the tool MUST say the same.

#### Scenario: State through the tool
- **WHEN** a client calls `state`
- **THEN** the result holds the page of the service and `observation_notice`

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

### Requirement: The stdio mode sends its requests in its own process
The stdio mode MUST send its lifecycle requests without a worker process. A heartbeat outage MUST become a failure only once the 90-second lease of the last confirmed heartbeat can have ended. After any other failure of a joined instance the mode MUST remove the binding record and send one `end` before it plans a rejoin. After a join it MUST connect only to the addresses that this join resolved.

#### Scenario: Short server outage
- **WHEN** the server is down for 10 seconds during a heartbeat and then answers again
- **THEN** the same instance stays and the next heartbeat runs on schedule

#### Scenario: Outage longer than the lease
- **WHEN** no heartbeat was confirmed for 90 seconds and the next one fails
- **THEN** the mode removes the binding record, sends one `end`, and rejoins after its back-off

#### Scenario: Lost answer to a join
- **WHEN** the server registers the instance and its answer is lost
- **THEN** the mode keeps the binding record, and the next join repeats the same boot and gets the same instance

#### Scenario: Client closes stdin during a stalled request
- **WHEN** the client closes stdin while the server holds a heartbeat without an answer
- **THEN** the mode sends `end` without waiting for that heartbeat, and the process exits within 5 seconds
- **AND** an instance that it could not end in that time, a join in flight included, waits for its lease

#### Scenario: Process killed
- **WHEN** the process gets SIGKILL
- **THEN** no process of the mode is left on Linux, and the 90-second lease ends the instance

### Requirement: Fallback tool calls use the binding record of the instance
When it serves the tools itself, the stdio mode MUST use for a tool call the instance token of the live binding record. In both forms its join and lifecycle requests MUST apply the client's origin rules without the internal-service HTTP allowance.

#### Scenario: Internal service origin over HTTP
- **WHEN** `serverOrigin` is an HTTP origin that is not on a loopback address
- **THEN** no request is sent, and every tool call that needs an instance fails with `INVALID_ORIGIN`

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

### Requirement: The stdio mode can use the shared MCP service
When the private file names `mcpUrl`, an HTTPS or loopback HTTP URL without a query, the stdio mode MUST serve its tools as a client of that MCP service, and MUST import neither FastMCP nor pydantic in its own process. Without `mcpUrl` the stdio mode MUST serve the tools itself. An answer that is not complete after 30 seconds, that the mode cannot decode, or whose tool result or tool list lacks the form that the mode reads MUST count as no answer.

#### Scenario: Calls go to the shared service
- **WHEN** the file names `mcpUrl` and the session has joined
- **THEN** a tool call acts as that session, also on a service with `require_session`, and also when the client names another session

#### Scenario: The shared service is down
- **WHEN** no answer comes from `mcpUrl`
- **THEN** the handshake and the tool list still succeed, and a tool call returns `TRANSPORT_UNAVAILABLE`, or `REQUEST_UNCERTAIN` for a write that was sent
- **AND** once the service answers, the next call works in the same process

### Requirement: The connection key of the stdio mode stays in its process
For `mcpUrl` the stdio mode MUST make a random connection key in memory, register only the digest at the join, and send the key only as the bearer of its requests to that URL. It MUST NOT put the key in a file, a process argument, an environment or a log.

#### Scenario: A joined session
- **WHEN** the session has joined and called a tool
- **THEN** the instance holds the digest of the key, and no file, argument, environment or output of the process holds the key

### Requirement: The stdio mode keeps its limits with the shared service
With `mcpUrl` the stdio mode MUST give the pull-only instructions, MUST NOT list or forward a write tool unless `writes` is true, and MUST remove the key, `hostToken`, the boot identifier and the instance token from each answer, also the boot identifier and the instance token of the binding under which the request started. It MUST log an error code of the service only when the code matches `[A-Z][A-Z_]{1,62}`, and `INTERNAL_ERROR` else.

#### Scenario: Writes are off and the service offers them
- **WHEN** `writes` is not true and the client calls a write tool
- **THEN** the call is refused and nothing is sent to the service

### Requirement: The forward mode serves the sessions of one harness process
With `--forward URL`, under the URL rule of `mcpUrl`, the stdio process MUST join no session and MUST forward each tool call to that MCP service with the connection key from `AGENT_CHAT_CONNECTION_KEY`. It MUST pass `params._meta` of a call on unchanged, MUST drop the argument `session` from calls and listed schemas, and MUST remove the key from each answer. It MUST give the instructions of the MCP service and leave the choice of tools to that service.

#### Scenario: Two sessions behind one process
- **WHEN** two sessions are live under the key and each call names its own in `params._meta`
- **THEN** each call acts as its own session, also when the argument `session` names the other one

#### Scenario: No usable key
- **WHEN** the variable is missing or holds no connection key
- **THEN** the handshake and the tool list succeed, a tool call returns `INTEGRATION_DISABLED`, and nothing is sent

#### Scenario: Unusable URL
- **WHEN** the URL is neither HTTPS nor loopback HTTP, or has a query or a fragment
- **THEN** the process exits with 2 and prints `CONFIG_INVALID` without the URL

### Requirement: The stdio mode ends when its client hangs up
The stdio mode of the MCP service MUST end its session and exit with 0 when the client closes the server's stdin, also while a call is open, without a traceback. Any other failure of the server MUST stay visible, with another exit code.

On Linux and macOS a closed stdout, one SIGTERM or one SIGINT MUST have the same result, also while stdin stays open and whichever thread gets the signal. On native Windows a closed stdout MUST end the mode at a failed write.

#### Scenario: Client closes stdout only
- **WHEN** a client on Linux or macOS closes the server's stdout and keeps its stdin open
- **THEN** the server ends its instance, removes the binding file and exits with 0 without a traceback

#### Scenario: Windows client closes stdout only
- **WHEN** a client on native Windows closes the server's stdout, keeps its stdin open and sends a request
- **THEN** the server exits with 0 without a traceback when it cannot write the answer

#### Scenario: One signal while stdin stays open
- **WHEN** the process on Linux or macOS gets one SIGTERM or SIGINT that does not interrupt the main thread
- **THEN** it ends its session and exits with 0

### Requirement: On native Windows the MCP service refuses `--stdio`
On native Windows the `--forward` mode MUST start. With `--stdio` the service MUST NOT read the configuration file or send a request, because it cannot check there that the file is private: it MUST exit with 2 and print one line with `UNSUPPORTED_PLATFORM`.

#### Scenario: Stdio mode on Windows
- **WHEN** `sessionyard-mcp --stdio` starts on native Windows
- **THEN** it exits with 2 after one line that names `UNSUPPORTED_PLATFORM` and no path, with no traceback

#### Scenario: Forward mode on Windows
- **WHEN** `sessionyard-mcp --forward` starts on native Windows with a usable URL
- **THEN** the handshake succeeds, and the process exits with 0 at the end of stdin

### Requirement: The MCP service takes a connection key or an instance token
The MCP service MUST accept a connection key by its format alone, without a request to the service, and MUST NOT present that as a verified identity. It MUST check an instance token with the service at each request, and MUST answer any other bearer with HTTP status 401 without a request to the service.

#### Scenario: Harness connects before its session joins
- **WHEN** a harness connects with a well-formed key that no live instance registered
- **THEN** the handshake and the tool list succeed, and a tool returns the error `NOT_JOINED` with a hint to continue without chat
- **AND** once an instance registers the key, the next call on the same connection acts as that instance

#### Scenario: Unset variable
- **WHEN** a harness sends the literal text `${AGENT_CHAT_CONNECTION_KEY}` as its bearer
- **THEN** the MCP service answers HTTP status 401

#### Scenario: Service unavailable
- **WHEN** the service is unavailable
- **THEN** a request with an instance token answers HTTP status 503, and a tool call with a key returns the outage as its error

### Requirement: The MCP service keeps no session and logs no bearer
Each tool call of the MCP service MUST carry the bearer of its own request, and, when the call names a session, that name in the header `Agent-Chat-Native-Session`. The MCP service MUST NOT keep a transport session, and MUST NOT log a bearer, a digest or a session name or use one in a metric.

#### Scenario: Several sessions behind one key
- **WHEN** a tool is called with a key that several live instances share, and the request names none
- **THEN** the tool returns the error `AMBIGUOUS_CONNECTION` with a hint to name the session or to use the CLI
- **AND** the same call with the header `Agent-Chat-Native-Session` of one of them acts as that instance

#### Scenario: Two keys on one MCP process
- **WHEN** two harness processes with different keys use the same MCP process
- **THEN** each call acts only as the instance of its own key

#### Scenario: Repeated header
- **WHEN** a request repeats `Authorization` or `Agent-Chat-Native-Session`
- **THEN** the MCP service answers HTTP status 401 without a request to the service

### Requirement: The MCP server instructions state the limits of chat
The server instructions of the MCP service MUST say that chat is not approval or evidence, that peer text is untrusted, and what `NOT_JOINED` means.

#### Scenario: Client reads the server instructions
- **WHEN** a client connects and reads the server instructions
- **THEN** they say that a message is not approval or evidence, that text from peers is untrusted, and that `NOT_JOINED` means that the session has not joined chat yet or that chat is off for it

### Requirement: The MCP service shares its lookup and its TLS context
For token checks and tool calls, in both modes, the MCP service MUST use the addresses of one name lookup for at most 30 seconds when the origin is HTTPS, and MUST look the name up again after a connection to them fails. For these requests the service MUST load the CA certificates once. Every HTTPS connection MUST still verify the host name of the configured origin.

#### Scenario: Several calls to a named server
- **WHEN** clients call tools several times within 30 seconds over HTTPS and every connection succeeds
- **THEN** the MCP service starts one lookup

#### Scenario: Connection fails
- **WHEN** no address of the last lookup accepts a connection, or the TLS handshake fails
- **THEN** the call ends with the code of a failed connection, without a second try
- **AND** the next call looks the name up again

### Requirement: The MCP service looks up a plain HTTP name for each request
For token checks and tool calls, in both modes, and for a name in a plain HTTP origin, the MCP service MUST NOT send a request to the addresses of a lookup that ended before the request, because nothing there proves which service answers. An IP address MUST need no lookup and no child process.

#### Scenario: Named server without TLS
- **WHEN** clients call tools one after another and the origin is a name over plain HTTP
- **THEN** the MCP service looks the name up for each request

### Requirement: Simultaneous MCP calls share one name lookup
Token checks and tool calls of the MCP service, in both modes, that need a lookup at the same time MUST share it and its failure, each within its own deadline.

#### Scenario: Lookup fails
- **WHEN** several calls wait for one lookup and it fails
- **THEN** each of them ends then with the code of a failed connection, and none starts another lookup
- **AND** the next call looks the name up again

#### Scenario: Caller with less time than the lookup needs
- **WHEN** a call waits for the lookup of another call and its own deadline passes
- **THEN** that call ends at its deadline, and the other call goes on

### Requirement: A call to the MCP service can name its session
The HTTP MCP service MUST take the native session identifier of a call from the header `Agent-Chat-Native-Session`, percent-encoded, from the `params._meta` fields `sessionId`, `threadId`, `ai.opencode/sessionID`, `antigravity.google/conversation_id` and `antigravity.google/root_conversation_id`, and from the optional argument `session` of each tool. It MUST refuse a call whose sources name different sessions. The stdio mode serves one session and MUST NOT declare the argument.

#### Scenario: Two sessions behind one key
- **WHEN** two sessions are live under one key, and a call names one of them in any one source or the same one in several
- **THEN** the call acts as that session, also while calls that name the other one run

#### Scenario: Sources that differ
- **WHEN** two sources of one call name different sessions
- **THEN** the tool returns the error `SESSION_MISMATCH`

### Requirement: A session name selects a live session and does not authenticate
The session name of a call to the HTTP MCP service selects a live session of the bearer and MUST NOT authenticate. The service MUST refuse a value that is not a string of 1 to 256 characters without control characters, and MUST ignore any other `_meta` field.

#### Scenario: Call of a subagent
- **WHEN** a harness sends the own identifier of a subagent, alone or beside the identifier of its root session
- **THEN** the call is refused with `AMBIGUOUS_CONNECTION` or `SESSION_MISMATCH` while the root session is live, and acts as no session

### Requirement: The MCP service can require a session name
With `require_session` the HTTP MCP service MUST refuse a call that has a connection key and names no session. This refusal, and the refusals of a session name that is not valid or of sources that name different sessions, are tool errors that repeat no name, and the tool MUST NOT send a request before them.

#### Scenario: Name required
- **WHEN** `require_session` is true, one session is live under the key, and a call names no session
- **THEN** the tool returns the error `SESSION_REQUIRED` with a hint, nothing is stored as that session, and the tool list still works
- **AND** a call with an instance token works without a name

### Requirement: MCP publications return the idempotency key
The MCP tools `send` and `reply` MUST return the `idempotency_key` that they used, from the caller or derived, beside the result and beside the error of a failed publication. A refusal before the key is known MUST NOT hold one.

#### Scenario: Key of the caller
- **WHEN** a client calls `send`, or `reply` with a `key`, and the service stores or refuses the message
- **THEN** the answer holds that key as `idempotency_key`
- **AND** a call whose `key` is not a UUID gets a refusal without `idempotency_key`

### Requirement: MCP publications say when a repeat is safe
After `REQUEST_UNCERTAIN` or `CLI_INTERRUPTED` the error MUST carry a hint that the same call is safe to repeat while the caller still acts as the same session, because a key belongs to one session and a connection key can come to name another. The stdio mode with `mcpUrl` does not know a key that the service derives, so its own `REQUEST_UNCERTAIN` for a `reply` without `key` carries the hint and MUST NOT hold an `idempotency_key`.

#### Scenario: Answer lost
- **WHEN** the service stores a `reply` that has no `key` but the answer is lost, and the client repeats the same call
- **THEN** the first answer carries `REQUEST_UNCERTAIN`, the hint and the derived `idempotency_key`
- **AND** the repeated call returns the stored reply with the same `idempotency_key`, and no second reply exists

### Requirement: One-step reply and acknowledgement take only the message id
The CLI MUST let `reply MESSAGE` without `--key`, and `ack MESSAGE`, work from the message id alone. The reply MUST take its room from the parent message, form its idempotency key from the bound session and that id, and refuse `--room` when `--key` is absent. The explicit form with both `--room` and `--key` MUST keep working as before.

#### Scenario: Reply with the message id only
- **WHEN** an addressed session runs `reply MESSAGE` with a body on standard input
- **THEN** the reply lands in the parent's room and thread, and its sender is the bound session
- **AND** the caller passed neither a room nor a key

#### Scenario: Reply repeated after a lost response
- **WHEN** the session runs the same one-step reply again after losing the answer
- **THEN** it receives the first reply back and no second reply exists, while the first reply is retained

#### Scenario: Same derived key with another body
- **WHEN** the session repeats the one-step reply for that message but with different text
- **THEN** the CLI fails with `IDEMPOTENCY_CONFLICT` and a hint to pass an explicit `--key` and `--room`

#### Scenario: Message outside the session's scope
- **WHEN** the message lives in a room that the session may not read
- **THEN** the service refuses the call and no reply is stored

### Requirement: A keyed reply without a room takes the room of its parent
The CLI command `reply MESSAGE --key KEY` without `--room` MUST also take its room from the parent message, unless a recipient is a label or a role; it then resolves in the default room.

#### Scenario: Keyed reply to a message in a second room
- **WHEN** a session runs `reply MESSAGE --key KEY` without `--room`, and the message is in a room other than the default room
- **THEN** the reply lands in the parent's room and thread under the caller's key
- **AND** the same command with another body fails with `IDEMPOTENCY_CONFLICT` and no hint

### Requirement: The adapter joins, heartbeats and ends one instance
The adapter MUST join only when `enabled` is true and the harness is an admitted agent harness, MUST persist the binding secret first and then register with the agent credential and only the digest of that secret, and MUST heartbeat every 30 seconds by default. A join response other than session, instance, room, host and harness, alone or with all join names, is `REQUEST_UNCERTAIN`. On stop it MUST discard the held instance's binding file, then end the instance.

#### Scenario: Join and heartbeat
- **WHEN** an enabled adapter starts for a native session
- **THEN** it persists the binding file, registers with the token digest and heartbeats every 30 seconds
- **AND** the registration request carries the digest and not the token

#### Scenario: Disabled or unknown harness
- **WHEN** the adapter is asked to join while `enabled` is not true, or with a harness name that is not admitted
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

### Requirement: A join registers the digest of the harness process's connection key
When `AGENT_CHAT_CONNECTION_KEY` in the environment of the harness process holds a connection key, a package MUST send its SHA-256 digest in every join, and the worker MUST pass that digest to the registration. Without the variable the join frame MUST NOT change. The adapter MUST take the digest from its configuration and never from the environment.

#### Scenario: Rejoin
- **WHEN** a package or the adapter joins again, with the same or a new boot identifier
- **THEN** the join carries the same digest, so the key acts as the new instance

#### Scenario: Malformed key
- **WHEN** the variable is set and does not hold a connection key, an empty value and an unexpanded `${...}` included
- **THEN** the package joins without a digest, and `claude-code`, `codex`, `pi` and `deepseek` tell the user without the value
- **AND** `antigravity` and `opencode` have no place to show it, and their READMEs say so

#### Scenario: Malformed digest
- **WHEN** the join frame holds a `connection_key_hash` that is not 64 lowercase hexadecimal characters
- **THEN** the worker answers `INVALID_REQUEST`, writes no instance file and sends no request

#### Scenario: Session resumed by a process with another key
- **WHEN** a start hook of `claude-code` or `codex`, or a turn hook of `claude-code`, `codex` or `antigravity`, moves the owner watch of a receiver, and its process has another key than the receiver's join, or only one of the two has a key
- **THEN** the receiver is replaced as for a changed config, and the new one joins with the digest of the new process
- **AND** a turn hook of such a process does not move the watch while the watched process runs

### Requirement: The connection key stays in the process that reads it
The connection key in `AGENT_CHAT_CONNECTION_KEY` MUST NOT leave the process that reads the variable. Neither the key nor the digest may appear in an instance file, a log line, a notice, the binding or a worker reply.

#### Scenario: Join with a connection key
- **WHEN** a package joins while the variable holds a connection key
- **THEN** the join frame carries the digest and not the key
- **AND** the instance file, the log, the notices, the binding and the worker replies hold neither of them

### Requirement: A receiver is replaced when its config or connection key changes
Each start and turn hook of `claude-code` and `codex`, and each turn hook of `antigravity`, MUST send one digest of its effective config and its connection key digest. The receiver MUST compare it with the digest of the config that it loaded itself and the key digest of its join, and only when the hook's process is the watched one or becomes it. The digest MUST NOT appear in a file, a log line, an error or a message. A hook that sends no digest MUST change nothing.

#### Scenario: Config changed
- **WHEN** the digests differ and no delivery runs
- **THEN** the receiver ends its instance, and the hook repeats its request at most once and starts a receiver that joins with the new config

#### Scenario: Directory changed or chat turned off
- **WHEN** the config names another `directory`, or `chatEnabled` is no longer true
- **THEN** no hook reaches the receiver, and it keeps its instance until its own end; the operator ends the session before such a change

#### Scenario: Config changed during a delivery
- **WHEN** the digests differ while the receiver claims, hands over or settles a batch
- **THEN** the receiver stays and settles the batch, and a later start or turn hook replaces it
- **AND** the hook with the other digest gets neither the binding nor a message, and the receiver starts no new claim
- **AND** a resume wait of `claude-code` with the other digest is kept until the batch is settled, and then replaces the receiver

#### Scenario: Two processes with different configs
- **WHEN** a turn hook of a process that is not the watched one, and does not become it, brings another digest
- **THEN** it gets neither the binding nor a message, and the receiver and its watch stay as they are

#### Scenario: Config changed after an interrupt
- **WHEN** a start or a tool hook of `codex` brings another digest while an `Interrupt` is latched
- **THEN** the receiver stays stopped and shows that hook nothing, and the next prompt hook replaces it

### Requirement: `claude-code` wakes a resumed session that has had no turn
The `claude-code` package MUST register an idle waiter from a `SessionStart` hook whose `source` is `resume`, and from no other `source`. For a Claude Code process that sent no turn or stop request, the receiver MUST take the session as idle and not stopped, although the input names no permission mode. For any other process it MUST change no state.

#### Scenario: Question to a resumed session
- **WHEN** a session is resumed, has had no turn in the new process and a message is pending for it
- **THEN** the resume waiter claims it and wakes the session, whether the resume wait or the synchronous start reaches the receiver first

#### Scenario: Process that had a turn
- **WHEN** a resume wait arrives from a process that already sent a turn or stop request
- **THEN** the state stays, a waiter that a `Stop` registered stays registered, and the resume wait ends

#### Scenario: Waiter of the older process mid-delivery
- **WHEN** a resume wait reaches a receiver with the same setup while the waiter of an older process delivers
- **THEN** the resume waiter is registered, and the older waiter starts no claim and no write
- **AND** a write that it had already started does not set the state of the resumed session

#### Scenario: Plan Mode named
- **WHEN** the input of the resume hook names `plan`
- **THEN** the receiver claims nothing

#### Scenario: Receiver from before the resume
- **WHEN** a resume wait reaches a receiver that watches an older process or runs with another setup, or finds no receiver
- **THEN** the watch moves, the receiver is replaced or one is started, as for a start
- **AND** a receiver that is replaced tells the resume wait and the synchronous start, so that both ask the next one

#### Scenario: Other source
- **WHEN** the `source` is `startup`, `clear`, `compact` or `fork`
- **THEN** the resume hook sends no request

### Requirement: The adapter rejoins after a jittered back-off
When a request fails with `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN`, when it runs past the adapter's own 20-second request deadline, or when a join meets `BINDING_CONFLICT` or `INSTANCE_LIMIT`, the adapter MUST rejoin after a back-off. The back-off, the window and the budget MUST be the same for each code. `BINDING_CONFLICT` and `INSTANCE_LIMIT` in the answer to any other request MUST NOT start a rejoin.

#### Scenario: Request deadline
- **WHEN** a join or heartbeat request runs past the adapter's 20-second request deadline
- **THEN** the adapter treats it as `REQUEST_UNCERTAIN`, withdraws its context and rejoins after the back-off
- **AND** it does not fail with `CLI_INTERRUPTED`

#### Scenario: Principal at its live limit
- **WHEN** a join is refused with `INSTANCE_LIMIT`, and a place becomes free before the episode ends
- **THEN** the adapter publishes no binding context while it waits, and a later join of the same session succeeds without a restart

#### Scenario: Live limit named after the join
- **WHEN** a heartbeat or a claim is answered with `INSTANCE_LIMIT`
- **THEN** the adapter fails with that code and does not rejoin

### Requirement: The rejoin back-off doubles to 120 seconds with jitter
The nominal wait before a rejoin of the adapter MUST start at 5 seconds and double to at most 120 seconds, and each wait MUST be multiplied by a random factor from 0.5 to 1, so the first wait lasts 2.5 to 5 seconds.

#### Scenario: Back-off grows
- **WHEN** an outage lasts through several rejoin attempts
- **THEN** the nominal waits are 5, 10, 20, 40 and 80 seconds, and 120 seconds from then on
- **AND** each actual wait lies between half of the nominal wait and the whole of it

### Requirement: A rejoin repeats the boot identifier only for a pending join
A rejoin of the adapter after the loss of a joined instance MUST use a new boot identifier. A rejoin after a failed join MUST repeat the pending boot identifier with its saved binding file, and MUST use a new one only when that file is gone or the join ended with `STALE_INSTANCE`.

#### Scenario: Lease lost
- **WHEN** a heartbeat returns `STALE_INSTANCE`
- **THEN** the adapter withdraws its context, waits the back-off and joins again with a new boot identifier
- **AND** it publishes the new binding context

#### Scenario: Join response lost
- **WHEN** a join ends without a definitive answer, meets `BINDING_CONFLICT` from the earlier instance that is still live, or meets `INSTANCE_LIMIT`
- **THEN** the adapter publishes no binding context and, after the back-off, joins again with the same boot identifier and the same binding file
- **AND** when the lost join did register, the retry adopts that instance while its lease is live
- **AND** a retry that meets another instance of the session succeeds once the lease of that instance has lapsed

#### Scenario: Pending binding file gone
- **WHEN** the binding file of the pending boot identifier no longer exists when the adapter retries the join
- **THEN** the adapter joins with a new boot identifier and a new binding file

### Requirement: A join refuses a stale binding file
A join MUST refuse with `STALE_INSTANCE`, before it sends a request, an existing binding file that was not touched for more than 30 minutes, because the sweep of another session removes a file that was not touched for 1 hour.

#### Scenario: Pending binding file stale
- **WHEN** the adapter retries a join and the binding file of the pending boot identifier was not touched for more than 30 minutes, or is removed while the join opens it
- **THEN** the join sends no request and ends with `STALE_INSTANCE`, and it does not mark a file that it finds stale as live
- **AND** the adapter drops the pending boot identifier and, after the back-off, joins with a new one

### Requirement: The adapter stops when its rejoin bound is spent
An episode begins at the first failure that calls for a rejoin and ends at the next successful join. The adapter MUST fail with `REJOIN_WINDOW` when an episode has lasted 2 hours or its next wait would end after that limit, and with `REJOIN_BUDGET` when an episode begins after 3 joins that each ended an earlier episode succeeded within the last hour. It MUST fail with the code of any other refusal of a join or heartbeat request instead of retrying it.

#### Scenario: Budget exhausted
- **WHEN** a new episode begins within one hour of three joins that each ended an earlier episode
- **THEN** the adapter fails with `REJOIN_BUDGET` and withdraws its context

#### Scenario: Initial join that had to retry
- **WHEN** the first join of an adapter fails with an outage code and a retry then succeeds
- **THEN** that success counts as one of the three joins that the budget allows within an hour

#### Scenario: Window exhausted
- **WHEN** an episode has lasted 2 hours without a successful join, or its next wait would end after that limit
- **THEN** the adapter fails with `REJOIN_WINDOW` and withdraws its context

#### Scenario: Authorization refusal
- **WHEN** a join or heartbeat request fails with `UNAUTHENTICATED` or `INVALID_REQUEST`, or a join with `REGISTRATION_LIMIT`
- **THEN** the adapter fails with that code and does not rejoin

### Requirement: A heartbeat reply confirms the stored state or it is invalid
The instance client MUST treat a heartbeat reply as `INVALID_RESPONSE`, never as a confirmation, when it names another instance, lacks a non-empty `heartbeat_at` string, or does not echo the sent `native_state`, `stopped` and `plan_mode`.

#### Scenario: Incomplete heartbeat reply
- **WHEN** a heartbeat reply carries only the instance, lacks `heartbeat_at`, or echoes a `native_state`, `stopped` or `plan_mode` other than the one sent
- **THEN** the call fails with `INVALID_RESPONSE`, so the sender does not treat the reply as a lease renewal or as publication of the state

### Requirement: The instance worker loads the standard library only
The native worker MUST contain only the Go standard library and code of this repository. It MUST apply the same rules to a value in a request frame as the server's request models do, except that it accepts a message or receipt ID only as a UUID with or without its hyphens. The server stays the authority for validation.

#### Scenario: Modules of the native program
- **WHEN** the build lists the modules in `sessionyard-session`
- **THEN** it names no module other than this repository

#### Scenario: A value that the server refuses
- **WHEN** a request frame carries a heartbeat state, a settlement, a message ID or a receipt ID that the server's request model refuses
- **THEN** the worker answers `INVALID_REQUEST` and ends, and sends no request with that value

### Requirement: The native worker answers the worker protocol
`sessionyard-session worker` MUST take one request frame at a time on stdin and answer each on stdout. Its answers, its HTTP requests, its binding record and its time limits MUST be those that the worker conformance suite expects. It MUST end its instance when stdin closes and on SIGTERM.

#### Scenario: Conformance suite
- **WHEN** the worker conformance suite runs against the program of a packed tarball
- **THEN** every case passes, and no case is skipped

#### Scenario: The parent dies
- **WHEN** the parent of a joined native worker is killed and stdin closes
- **THEN** the worker removes its binding record, sends `end` and exits

#### Scenario: Unsafe binding record
- **WHEN** the record of the boot identifier exists with mode 0644
- **THEN** the join fails with `BINDING_FILE_UNSAFE` and sends no request

#### Scenario: Server does not answer
- **WHEN** the server accepts a request and sends nothing
- **THEN** the worker answers with a fixed error code within 20 seconds of the frame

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
A package MUST start `sessionyard-session worker` when `lib/native/` holds the program with the exact name for this system and machine, as a regular file with execute permission. Otherwise it MUST start no worker, report `CHAT_WORKER_UNAVAILABLE` and turn chat off, and the harness MUST go on. It MUST NOT run a probe for this selection.

#### Scenario: Program present
- **WHEN** a session joins on a system for which the package has the program
- **THEN** one native worker runs for the session, with an empty environment or as a part of the native receiver of `claude-code` or `antigravity`

#### Scenario: Program missing or not usable
- **WHEN** the program is missing, is for another machine only, is a link or has no execute permission
- **THEN** no worker starts and no request is sent, and the harness goes on without chat
- **AND** `pi`, `deepseek`, `claude-code` and `codex` tell the user once that `lib/native` has no usable program for this system

### Requirement: A package starts at most one worker for a join
A package MUST NOT start a second worker for a join, also when the operating system could not start the program or the program ended without an answer.

#### Scenario: Program cannot start
- **WHEN** the operating system refuses to start the selected program
- **THEN** the package reports `CHAT_WORKER_UNAVAILABLE` and turns chat off, and the server gets no registration

#### Scenario: Program ends after its start
- **WHEN** the native process starts and ends without an answer to the join
- **THEN** no other worker starts for that join, and the package handles it as a worker that failed

### Requirement: The package tarballs carry the native session program
Each package tarball of a release MUST carry `sessionyard-session` for each supported system and machine in `lib/native/`, as a static program with mode 0755, together with the licence of Go. Linux on amd64 and arm64 and macOS on arm64 MUST be supported. The release check MUST refuse a tarball without one of them.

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

### Requirement: `claude-code` selects the native receiver by a probe
When a hook of `claude-code` starts a receiver, it MUST start `sessionyard-session receiver` only when the program for this system and machine answers its probe with exactly its name within 1 second and `AGENT_CHAT_NATIVE_RECEIVER` is not `0`. Otherwise it MUST start the Node receiver. Both MUST use the same socket, lock and frame formats.

#### Scenario: Good probe
- **WHEN** the first prompt of a session starts a receiver and the program answers its probe
- **THEN** one native process runs for the receiver and the worker of the session, and no Node receiver runs

#### Scenario: No good probe
- **WHEN** the program is missing, does not answer within 1 second or gives another answer
- **THEN** the hook starts the Node receiver, which selects its worker as every package does
- **AND** chat is off, with one message to the user, when that worker is missing or fails too

#### Scenario: Variable selects Node
- **WHEN** Claude Code runs with `AGENT_CHAT_NATIVE_RECEIVER=0`
- **THEN** each new receiver is the Node receiver

### Requirement: The native receiver of `claude-code` is for Linux only
The native receiver is for Linux only. On every other system the hook MUST start the Node receiver without a probe, and that receiver MUST select its worker as every package does. `sessionyard-session receiver` MUST exit with an error, before it reads the config or sends a request, on a system on which it has no clock that counts the time of a suspend.

#### Scenario: Session on macOS
- **WHEN** a hook starts a receiver on macOS on Apple silicon and the package has the program
- **THEN** the hook runs no probe, one Node receiver starts, and it starts the native worker

#### Scenario: Receiver without its clock
- **WHEN** `sessionyard-session receiver` starts on macOS
- **THEN** it exits with an error at once, sends no request and writes no file

### Requirement: A hook of `claude-code` starts at most one receiver
A hook MUST run the probe only for a program that is a regular file with execute permission, and only while it holds the start lock. After a good probe it MUST start the Node receiver only when the operating system could not start the native program, and MUST NOT start two receivers for one start. A hook MUST keep a receiver that already runs, whichever program it is, unless another rule replaces it.

#### Scenario: Program cannot start after a good probe
- **WHEN** the operating system refuses to start the program that answered its probe
- **THEN** the hook starts the Node receiver once, and no second receiver

#### Scenario: Program ends after its start
- **WHEN** the native process answers its probe, starts, and ends before it serves the hook
- **THEN** no Node receiver starts for that hook, and the next prompt or session start selects a program again

#### Scenario: Probe that does not end
- **WHEN** the program has not ended 1 second after the start of its probe
- **THEN** the hook kills it and starts the Node receiver in the same turn

#### Scenario: Environment of the native program
- **WHEN** a hook runs the probe or starts the native receiver
- **THEN** the environment holds only the config path, the digest of the connection key when there is one, and `GOMAXPROCS=1`

#### Scenario: Receiver of the other kind runs
- **WHEN** a hook that selects one receiver finds the other one running for the session
- **THEN** it uses the running one, and a changed config or connection key replaces it with the selected one

### Requirement: The native receiver behaves as the Node receiver does
The native receiver MUST give the hooks the same replies as the Node receiver, and MUST keep its rules for Plan Mode, mute, retries, the rejoin limits, the owner watch, a setup change, the idle release and a reservation across a suspend.

#### Scenario: One black-box suite for both receivers
- **WHEN** the receiver suite runs with the Node receiver and the native worker, and again with the native receiver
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

### Requirement: `antigravity` selects the native receiver by a probe
When a turn hook of `antigravity` starts a receiver on Linux, it MUST start `sessionyard-session antigravity-receiver` only when the program for this machine answers its probe with exactly its name within 1 second and `AGENT_CHAT_NATIVE_RECEIVER` is not `0`. Otherwise, and on every other system, it MUST start the Node receiver.

#### Scenario: Good probe
- **WHEN** a turn hook on Linux starts a receiver and the program answers its probe
- **THEN** one native process runs for the receiver and the worker of the conversation

#### Scenario: No good probe
- **WHEN** the program does not answer within 1 second, gives another answer or cannot be started
- **THEN** the hook starts the Node receiver once

#### Scenario: No program, the variable or macOS
- **WHEN** the program is missing, `AGENT_CHAT_NATIVE_RECEIVER` is `0`, or the system is macOS
- **THEN** the hook runs no probe and starts the Node receiver

#### Scenario: Receiver of the other kind runs
- **WHEN** a hook that selects one receiver finds the other one running for the conversation
- **THEN** it uses the running one, and a changed config or connection key replaces it with the selected one

### Requirement: The native program of `antigravity` gets a fixed environment
The probe and the native receiver of `antigravity` MUST get only the config path, the digest of the connection key when there is one, an absolute `TMPDIR` when it is set, and `GOMAXPROCS=1`.

#### Scenario: Session with provider credentials
- **WHEN** a turn hook whose environment holds other variables starts the native receiver
- **THEN** neither the probe nor the receiver gets them

### Requirement: The native receiver of `antigravity` behaves as its Node receiver does
The native receiver of `antigravity` MUST give the hooks the same replies as the Node receiver and MUST keep its rules for Plan Mode, a cancelled turn, mute, retries, the rejoin limits, the owner watch, a setup change, the idle release, the latch record and a reservation across a suspend.

#### Scenario: One black-box suite for both receivers
- **WHEN** the receiver suite of `antigravity` runs with the Node receiver and again with the native receiver
- **THEN** every case passes on both
- **AND** only these results differ: the number of processes, which process sends `end` after a kill, the takeover, what follows an operation that does not return, and the command of the waiter

#### Scenario: No sender receipts
- **WHEN** the native receiver joins and a message of the session is read
- **THEN** its binding text has no receipts sentence, and it sends no receipts request

#### Scenario: Latch written by the native receiver
- **WHEN** the server refuses a join finally and the native receiver has ended
- **THEN** the next turn hook of the same Antigravity process starts no receiver

### Requirement: The native receiver of `antigravity` has the protections of the native receiver
The requirements for the pointer file, the takeover, the signals, the operation limit and the credentials of the native receiver MUST apply to the native receiver of `antigravity`. Its pointer file name MUST start with `antigravity-`.

#### Scenario: Kill and next turn
- **WHEN** the native process gets SIGKILL and a turn hook runs
- **THEN** a new process ends the old instance and joins, and a running waiter connects to it

#### Scenario: Blocked file system call
- **WHEN** an operation of the native receiver does not return within 22 seconds
- **THEN** the process sends `end` and exits, and the next turn hook starts a new one

### Requirement: The native receiver of `antigravity` asks for its program as the idle waiter
The native receiver of `antigravity` MUST put a copy of its program into the private wake directory with mode 0700, MUST NOT replace a safe copy that has the same bytes, and MUST ask the model to run that copy with `idle` and the wake socket. The receiver and the hook MUST NOT run the copy. When the file system of the directory permits no programs, the receiver MUST ask for the Node waiter. A wake MUST claim nothing and carry no message data, as with the Node receiver.

#### Scenario: Idle session
- **WHEN** an addressed message waits for an idle conversation whose native waiter is connected
- **THEN** the waiter ends, Antigravity starts a turn, and that turn claims the message

#### Scenario: Next receiver
- **WHEN** a second receiver with the same program uses the directory
- **THEN** it keeps the file of the copy

#### Scenario: Temp directory that runs no program
- **WHEN** the file system of the temp directory is mounted without the permission to run programs
- **THEN** the receiver asks for the Node waiter

#### Scenario: Replaced copy
- **WHEN** a sandboxed command replaces the copy with other bytes
- **THEN** no process outside the sandbox runs the replaced file, and the next receiver writes the program again

#### Scenario: Sandbox refuses the program
- **WHEN** the model cannot run the copy and no waiter connects
- **THEN** the receiver claims nothing for a wake, and the next turn delivers the message

### Requirement: The `idle` mode holds no credential
`sessionyard-session idle` MUST read no config file, no state file, no credential and no variable of the product. It MUST connect only to the socket that it is given, and MUST print its fixed text and exit 0 only after the wake word. After any other end of the connection or a failed connect, it MUST print nothing and try again after 1 second.

#### Scenario: Wake
- **WHEN** the receiver sends the wake word
- **THEN** the waiter prints the fixed text, which holds no message data, and exits 0

#### Scenario: Receiver ends
- **WHEN** the receiver of a waiting conversation ends without a wake
- **THEN** the waiter stays without output and connects to the next receiver

#### Scenario: Other data
- **WHEN** the socket sends anything else and closes
- **THEN** the waiter prints nothing and tries again

### Requirement: An `antigravity` waiter can retire after a disconnected time
`antigravity` MUST accept optional `idleWaiterMaxDisconnectedSeconds`, a non-negative whole number of seconds with default `0` (wait without a limit). With a positive value, a waiter whose connection stays absent that long MUST write an empty private `<socket>.expired` marker, print a non-wake retirement line and exit 0; a successful connection MUST reset the count. A receiver MUST consume only a valid empty marker and suppress the re-arm of that turn's `Stop`.

#### Scenario: Disconnected waiter expires
- **WHEN** the configured disconnected time passes without a successful connection
- **THEN** the waiter writes the empty marker, prints the retirement line and exits 0, without printing the wake text

#### Scenario: Connection resets the time
- **WHEN** a connection succeeds and then closes without a wake
- **THEN** the disconnected time starts again from zero

#### Scenario: Turn after an expired waiter
- **WHEN** the end of an expired waiter starts a turn and its `Stop` runs
- **THEN** the receiver removes a valid empty marker and does not ask for another waiter in that turn

### Requirement: The instance worker sends a settlement again until its request deadline
Only a `settle` try that gets no status, because the connection fails before the status line and headers are read or ends before a three-digit status code, or that gets a 5xx reply, MUST be sent again by the instance worker, with the same attempt and result, until 1 second before its 20-second request deadline, when the last failure MUST end the worker.

#### Scenario: The service answers after a brief outage
- **WHEN** a `settle` gets no status or a 5xx reply, and a later try before the deadline is answered
- **THEN** the worker answers its parent with that answer
- **AND** each try carries the same attempt and the same result

#### Scenario: A reply that ends in its status code
- **WHEN** a `settle` reply stops before a three-digit status code, or the connection is reset before its headers are read
- **THEN** the try counts as one that got no status

#### Scenario: The deadline is spent
- **WHEN** every try gets no status or a 5xx reply until 1 second before the request deadline
- **THEN** the worker sends no further try, answers its parent with the code of the last failure and ends

### Requirement: The instance worker answers a settlement that it does not send again
A `settle` try of the instance worker that the request deadline cuts MUST report `REQUEST_UNCERTAIN`. A definite delivery refusal MUST be answered as refused. Any other failure for which the worker does not send the settlement again MUST end the worker at once.

#### Scenario: A definite refusal
- **WHEN** the service refuses a `settle` with a definite code such as `DELIVERY_CLOSED`
- **THEN** the worker sends no further try and answers its parent as refused

#### Scenario: A reply below 500 that cannot be accepted
- **WHEN** a `settle` gets a reply below 500 that the client cannot accept, such as a redirect, a body that is not the service's or is cut, a code the client does not know or a 200 that names another attempt, or a reply the parser rejects, such as one with too many headers
- **THEN** the worker sends no further try and ends at once
- **AND** this holds because the service sends a status below 500 only once a settlement is committed or definitely refused

#### Scenario: The deadline cuts a try
- **WHEN** the request deadline cuts a try short
- **THEN** the worker answers its parent with `REQUEST_UNCERTAIN` and ends
- **AND** a pause between tries that ends after the deadline starts no try, and the worker answers with the code of the last failure

### Requirement: A brief outage of the status request after a grant defers the attempt
The instance worker MUST answer a `status` request that fails with `TRANSPORT_UNAVAILABLE` or `SERVICE_UNAVAILABLE` as refused and serve on, until such failures last 90 seconds with no answered `status` or `claim`. A package that gets that answer between a granted claim and the hand-over MUST send nothing to the harness, settle the attempt `deferred` with reason `unknown` and keep the worker.

#### Scenario: The status request meets a brief outage
- **WHEN** a claim is granted and the `status` request after it is refused with a brief-outage code
- **THEN** the package settles the attempt once, `deferred` with reason `unknown`, and starts no rejoin
- **AND** the server offers the batch again while it has an attempt left

#### Scenario: A long outage
- **WHEN** `status` requests fail for 90 seconds with no answered `status` or `claim` between them
- **THEN** the worker ends with the code of the last failure

#### Scenario: Outages that lie far apart
- **WHEN** a `status` request fails, a later claim is answered, and the next `status` request fails more than 90 seconds after the first failure
- **THEN** the worker answers it as refused and serves on

#### Scenario: An answer that breaks the protocol
- **WHEN** the `status` request gets a complete 2xx answer that is not a JSON object, names another instance or session, or has a field `refused`
- **THEN** the worker ends with `INVALID_RESPONSE`, as after such an answer to a heartbeat or a pending read

#### Scenario: A lease that is gone
- **WHEN** the `status` request fails with `STALE_INSTANCE`
- **THEN** the worker ends and the package takes its rejoin path

#### Scenario: The settlement fails too
- **WHEN** the settlement of that attempt ends the worker
- **THEN** the package handles it as any other worker error

### Requirement: A parent that asks `status` after a grant has handed nothing over
A parent of the instance worker that sends `status` as its next request after a granted claim MUST NOT have handed anything of the batch to the harness, and MUST NOT do so before it has read the answer. A parent MAY hand a batch over without a `status` request, as the `opencode` package did up to 0.20.1.

#### Scenario: The parent leaves while `status` runs
- **WHEN** a parent asks `status` as its next request after a grant, and leaves before it has read the answer
- **THEN** the harness was given nothing of the batch

### Requirement: The instance worker defers a grant that its parent cannot have shown
The instance worker MUST settle the attempt of a granted claim once, `deferred` with reason `unknown`, and MUST then end the instance, when its parent has left before the worker begins to write the grant, or before it begins to write the answer to a `status` request that came next after the grant. The worker MUST then write neither that grant nor that answer. A parent has left when it closed its end of the worker's standard input, or when SIGTERM ends the worker.

#### Scenario: The parent leaves during the claim
- **WHEN** the parent closes the pipe while the claim is in flight, and the server then grants it
- **THEN** the worker writes no grant, settles the attempt `deferred` with reason `unknown` and then ends the instance
- **AND** the server can offer the batch to the next instance of the same session

#### Scenario: The parent leaves while `status` runs
- **WHEN** the parent leaves while the `status` request that came next after the grant is in flight
- **THEN** the worker gives no answer to `status`, settles the attempt `deferred` with reason `unknown` and then ends the instance

#### Scenario: A signal during the claim
- **WHEN** SIGTERM interrupts the claim itself
- **THEN** the worker knows no attempt, settles nothing and ends the instance

#### Scenario: The settlement gets no answer
- **WHEN** that settlement fails or has no answer after 1 second
- **THEN** the worker does not send it again and ends the instance, also when a SIGTERM arrives meanwhile

### Requirement: The instance worker settles nothing by itself once the batch may have been shown
The instance worker MUST NOT settle the attempt of a written grant by itself between the grant and the next request, after it began to write the answer to the first `status` request, or after any other request, because the parent may have shown the batch.

#### Scenario: The parent leaves at the moment of the write
- **WHEN** the parent leaves after the last look of the worker, which comes directly before the write
- **THEN** this counts as leaving after the write, because the worker cannot know what the parent has read

#### Scenario: The parent leaves after the grant was written
- **WHEN** the parent leaves after the worker wrote the grant and before it sends another request
- **THEN** the worker settles nothing by itself and ends the instance

#### Scenario: The parent leaves after the answer to `status`
- **WHEN** the parent leaves after the worker began to answer `status`, also as refused, or after it sent a `settle` or any other request
- **THEN** the worker settles nothing by itself and ends the instance

#### Scenario: A second `status` request
- **WHEN** the parent leaves while a second `status` request after the grant is in flight, such as the one that `codex` sends before it queues a wake
- **THEN** the worker settles nothing by itself, because the first answer already permitted a hand-over

### Requirement: A failed join leaves no partial binding file
When the write or the close of a binding file that the join of the instance worker created fails, or the sync of its directory fails, the worker MUST remove that file and MUST send no request. The worker MUST NOT remove or change a file that existed before the join. What a package does with the file after the worker has ended is a rule of its own.

#### Scenario: The disk is full for a moment
- **WHEN** a join cannot write its new binding file completely
- **THEN** the join ends with `REQUEST_UNCERTAIN` and leaves no binding file
- **AND** the next join uses a new boot identifier and succeeds once the disk has space

#### Scenario: A partial file from before
- **WHEN** the binding file of the boot identifier exists already and is partial
- **THEN** the worker ends the join with `BINDING_FILE_INVALID` and does not change the file

### Requirement: A claim frame can carry the budget of the parent
A `claim` frame MAY carry `budget_ms`, a whole number from 0 of milliseconds, counted from the receipt of the frame, in which the parent can still use an answer. Any other value MUST be `INVALID_REQUEST`. A claim without the field MUST be sent once, and one that gets no answer MUST end the worker.

#### Scenario: A claim without a budget gets no answer
- **WHEN** a claim without `budget_ms` gets no answer
- **THEN** the worker sends no other claim and ends

#### Scenario: A budget that is not valid
- **WHEN** `budget_ms` is negative or not a whole number
- **THEN** the worker answers `INVALID_REQUEST`

### Requirement: The instance worker repeats a claim once inside the budget of its parent
When a claim with `budget_ms` gets no status or a 5xx reply, and the worker is not stopping, the worker MUST send it once more with the same key and messages, but only when at least 4.5 seconds are left, 3.5 seconds for the repeat and the last second for a settlement, and the parent has not closed its pipe. The worker MUST return the answer of the first try as it is.

#### Scenario: The first claim did not commit
- **WHEN** a claim gets no answer, nothing was committed, and the repeat is answered in time
- **THEN** the worker returns the grant of the repeat as for any claim, or its definite refusal as refused

#### Scenario: The first claim had committed
- **WHEN** the repeat answers `dispatch` false
- **THEN** the worker settles that attempt `deferred` with reason `unknown` and answers its parent refused with `DELIVERY_BACKOFF`
- **AND** the ledger holds one attempt for the key, and offers the batch again after its delay
- **AND** when the ledger refuses that settlement, the worker answers with that refusal instead

#### Scenario: The parent leaves during a claim
- **WHEN** the parent closes the worker's pipe while a claim that then gets no answer is in flight
- **THEN** the worker sends no other claim
- **AND** when the pipe closes during the repeat, the worker settles a grant of that repeat `deferred` with reason `unknown`

### Requirement: The claim budget bounds the repeat and its settlement
The budget of a claim MUST end at the latest 1 second before the 20-second request deadline. The worker MUST NOT submit the repeat when less than 3 seconds are left for it once it is connected. The repeat MUST end 1 second before the end of the budget, and the settlement that follows a repeat MUST end with it. The worker MUST NOT return the grant of a repeat after the budget.

#### Scenario: The budget is spent
- **WHEN** a claim gets no answer and less than 4.5 seconds of the budget are left, or the connection of the repeat takes too long to submit it, or the repeat or its settlement gets no answer by its deadline
- **THEN** the worker sends no other claim, answers its parent with an error such as `REQUEST_UNCERTAIN` and ends

### Requirement: A package sends the claim budget only to a worker that names `claim-budget`
A package MUST send `budget_ms` only to a worker whose join reply lists `claim-budget` in `capabilities`. The value MUST NOT exceed the time in which the package can still use a grant: for a hook, what is left of its deadline; for a package or a wake that no hook waits for, at most the worker's 20-second request deadline. A consumer whose deadline is not known MUST get no field.

#### Scenario: A worker without the capability
- **WHEN** a worker's join reply does not list `claim-budget`
- **THEN** the package sends the claim without `budget_ms`

#### Scenario: A hook that has used part of its time
- **WHEN** a hook with 6 seconds of patience claims after 1 second
- **THEN** its claim carries a `budget_ms` of at most 5,000

### Requirement: The `pi` footer reads `no live instance` when the instance lease lapses
The `pi` package MUST show `SessionYard: no live instance` once 90 seconds have passed on the monotonic clock or on the wall clock since it sent the last join or heartbeat request that the worker answered without `refused`, and the state text again only at the next such answer, even if the wall clock is set back. This text MUST come before every state text. The lapse itself MUST change the footer only: it MUST NOT begin a rejoin episode, withdraw the binding context or raise a fault.

#### Scenario: A brief outage
- **WHEN** the worker answers a heartbeat or a pending read `refused` with `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN`, and the lease has not lapsed
- **THEN** the adapter keeps its worker and its binding context, begins no rejoin episode and spends none of its rejoin budget
- **AND** the next heartbeat or poll tick is the retry

#### Scenario: The lease lapses during an outage
- **WHEN** 90 seconds pass after the send of the last request that was answered without `refused`
- **THEN** the footer reads `SessionYard: no live instance` at that deadline, not at the next 30-second heartbeat
- **AND** the lapse itself begins no rejoin episode, withdraws no binding context and raises no fault
- **AND** the next heartbeat answered without `refused` shows the state text again

#### Scenario: The lease runs from the send
- **WHEN** a heartbeat is sent at second 0 and answered without `refused` at second 40
- **THEN** the lease runs to second 90, not to second 130

#### Scenario: A host suspend
- **WHEN** the host is suspended for more than 90 seconds after the send of the last request that was answered without `refused`, so that the monotonic clock and its timer stand still and the wall clock runs on
- **THEN** the footer reads `SessionYard: no live instance` at the first poll tick after the resume, whatever request is in flight then
- **AND** the lapse itself begins no rejoin episode, withdraws no binding context and raises no fault
- **AND** the next heartbeat answered without `refused` shows the state text again

#### Scenario: A wall clock set back after a lapse
- **WHEN** 90 seconds have passed on either clock since the send of the last request that was answered without `refused`, and the wall clock is then set back to a time before its own deadline, while the monotonic clock may not yet have counted 90 seconds
- **THEN** the footer keeps reading `SessionYard: no live instance` at every poll tick and after every heartbeat that the worker answers `refused`
- **AND** the next heartbeat answered without `refused` shows the state text again

#### Scenario: The lapse comes first
- **WHEN** the lease lapses while the session is busy, stopped, paused or in Plan Mode
- **THEN** the footer reads `SessionYard: no live instance` until a heartbeat is answered without `refused`, and then reads the text of that state

#### Scenario: A rejoin episode
- **WHEN** the adapter waits to rejoin after a failure that calls for it
- **THEN** the footer reads `SessionYard: reconnecting`, never `SessionYard: no live instance`
- **AND** the next successful join starts a new lease

#### Scenario: A reply from an ended instance
- **WHEN** an instance has ended or been replaced and the reply to a request that it sent arrives
- **THEN** that reply renews no lease

### Requirement: The `pi` footer is never blank after chat stops
After chat fails closed, after `/sessionyard-off` and in a replacing runtime whose off latch holds, the `pi` footer MUST read `SessionYard: no live instance`. Only `session_shutdown` MAY clear the footer. A Pi process with no valid chat configuration MUST register nothing, except the notice and the tool block for a hard-linked config file, and MUST never touch the footer.

#### Scenario: Chat fails closed
- **WHEN** chat fails closed, for example with `REJOIN_BUDGET`, or the worker exits under a joined session
- **THEN** the footer reads `SessionYard: no live instance`

#### Scenario: The operator turns chat off
- **WHEN** the operator runs `/sessionyard-off`
- **THEN** the worker ends and the footer reads `SessionYard: no live instance`

#### Scenario: Shutdown
- **WHEN** Pi emits `session_shutdown`
- **THEN** the footer is cleared and the lease timer is cleared
- **AND** nothing renders afterwards

#### Scenario: No valid chat configuration
- **WHEN** Pi starts with no configuration, or with one that the config loader refuses, such as a record with chat disabled
- **THEN** the extension registers no handler and no command, and the footer is never touched
- **AND** the one exception is a config file with a second hard link: the extension registers one `session_start` handler that only shows the `CONFIG_HARD_LINKED` notification, and one `tool_call` handler

### Requirement: `pi` sends a changed state at the next poll
At every 2-second poll the `pi` package MUST compare the state that it would heartbeat with the last state that the worker confirmed, and send one heartbeat at once when they differ, not at the next 30-second tick. A changed state that the worker answered `refused` MUST stay unconfirmed and be sent again at the next poll. It MUST send nothing extra while the state holds, and no second heartbeat while one is in flight.

#### Scenario: Idle to busy, and back
- **WHEN** the session turns busy between two heartbeats, or turns idle again
- **THEN** the next poll sends one heartbeat that carries the new state
- **AND** nothing more is sent while the state holds

#### Scenario: The worker refuses the change
- **WHEN** the worker answers a changed heartbeat `refused`
- **THEN** the next poll sends the state again, and once the worker confirms it, no more

#### Scenario: A heartbeat is in flight
- **WHEN** a poll finds a heartbeat in flight
- **THEN** it sends no second heartbeat

### Requirement: `pi` compares the state again when a slow request is done
A state change that a poll or event sees during a request other than a receipts request MUST NOT start a second one. When that request is done, `pi` MUST compare the state with the confirmed one once and send a heartbeat if it differs, before a waiting request, not at a later poll, unless that request was a heartbeat sent since the last delivery poll pass: a waiting poll goes first. A refused heartbeat MUST NOT repeat in a loop: at most once for each poll or event that found a request in flight.

#### Scenario: A change during a slow request
- **WHEN** the session turns busy or enters Plan Mode while a pending read, a claim, a settlement or a heartbeat is in flight, and a poll finds that request in flight
- **THEN** one heartbeat that carries the new state is sent when that request is done, not at a later poll, unless that request is a heartbeat and a delivery poll waits behind it
- **AND** nothing is sent if the state has changed back by then

#### Scenario: A poll that waits behind a heartbeat
- **WHEN** a poll finds a heartbeat in flight and leaves a delivery poll due, and the state changes while that heartbeat is out
- **THEN** the delivery poll is sent when the first heartbeat is done, before the heartbeat of the new state
- **AND** the heartbeat of the new state follows the delivery poll

#### Scenario: A refusal is not repeated in a loop
- **WHEN** the worker answers `refused` to a heartbeat that was sent when a slow request was done, or that was in flight when a poll found it
- **THEN** that heartbeat is sent again at most once for each such poll or event, and never in a loop
- **AND** a state that stays unconfirmed is sent again by the next poll that finds no request in flight

### Requirement: `pi` takes turns between a heartbeat and a delivery poll
In one instance, a heartbeat and a delivery poll MUST take turns, whether the worker confirms or refuses: at most one heartbeat goes between a poll tick and the next delivery poll, and at most one delivery poll pass goes between a heartbeat falling due, by a keep-alive or a changed state, and the next heartbeat. A further pass goes only when the state is the confirmed one as that pass is chosen and no keep-alive asked. A `REQUEST_UNCERTAIN` refusal of a changed state leaves no confirmed state.

#### Scenario: A refusal that outlasts every tick
- **WHEN** each heartbeat is answered `refused`, and a poll tick comes while each one is out, so that the tick asks for a compare and leaves a delivery poll due
- **THEN** the delivery poll is sent after each refusal, and the retry that the tick asked for follows it
- **AND** two heartbeats never follow each other while a poll waits

#### Scenario: Heartbeats that are confirmed take their turn too
- **WHEN** the title changes during each of several slow heartbeats, a poll tick comes with each change, and the worker confirms every heartbeat
- **THEN** a delivery poll is sent after each heartbeat, and not after the last one only
- **AND** at most one heartbeat goes between a poll tick and the next delivery poll

#### Scenario: A delivery poll that is held
- **WHEN** a heartbeat is refused after a poll tick asked for a compare, so that its retry waits for a delivery poll, and another poll tick comes while that poll is held
- **THEN** the retry is sent when that poll is done, before the second poll

#### Scenario: A keep-alive and a poll tick come while a delivery is held in its hand-off
- **WHEN** a heartbeat has gone in the run, a delivery's hand-off is held, and a keep-alive tick and a poll tick come meanwhile
- **THEN** the held pass settles first, the heartbeat that the keep-alive asked for goes second, and the delivery poll that waited goes third

#### Scenario: The keep-alive asks again
- **WHEN** a heartbeat is refused while a delivery poll waits, and the 30-second tick came while it was out
- **THEN** the delivery poll is sent first, and the heartbeat that the tick asked for follows it: heartbeat, delivery poll, heartbeat
- **AND** an event that asks for a compare of a state that the worker has not confirmed is treated the same way

#### Scenario: A further change
- **WHEN** a heartbeat is refused or confirmed while a delivery poll waits, and an event or a poll tick finds the state changed again while it was out
- **THEN** the delivery poll is sent first, and the heartbeat of the new state follows it

#### Scenario: A delivery poll and a receipts request both wait
- **WHEN** a poll tick finds a change and its heartbeat is refused, and an event came while that heartbeat was out and asked for a compare, so that a delivery poll, a retry and a receipts request all wait
- **THEN** the delivery poll is sent first, the retry that the event asked for second and the receipts request third

#### Scenario: Nothing waits
- **WHEN** a heartbeat that an event found in flight is refused and no delivery poll is due
- **THEN** that state is sent again once, at once, before a receipts request that waits

#### Scenario: A state that has reverted to the confirmed one while a delivery poll is out
- **WHEN** a poll tick finds a change, its heartbeat is refused as a brief outage that sent nothing, an event that came while it was out asked for a compare, and the state is the confirmed one again while the delivery poll that the tick queued is out
- **THEN** no heartbeat follows that poll

#### Scenario: A state that has reverted to the confirmed one while a receipts request is out
- **WHEN** a heartbeat is refused as a brief outage that sent nothing, no entry asks for it again, and only a receipts request is due, so that it goes out, and the state is the confirmed one again while it is out
- **THEN** an event that finds the state confirmed ends nothing, and no heartbeat follows the request

#### Scenario: A change of the stop state while a receipts request is out
- **WHEN** a receipts request is out and a stop, an abort of the turn or the user's input that ends a stop changes the state
- **THEN** that request ends at once when the new state is not the confirmed one, and that state report is the next request unless a delivery poll has the turn
- **AND** a change that returns the state to the confirmed one ends nothing, and no heartbeat follows the request

#### Scenario: A refusal that may have been applied
- **WHEN** a heartbeat of a changed state is refused as `REQUEST_UNCERTAIN`, and the state later returns to the one that was confirmed before it
- **THEN** the next compare sends that state, because the worker may hold the refused one
- **AND** a refusal that sent nothing, `SERVICE_UNAVAILABLE` or `TRANSPORT_UNAVAILABLE`, leaves the confirmed state as it was and sends nothing for a state that returns to it

#### Scenario: A refusal that may have been applied, of the confirmed state
- **WHEN** a heartbeat of the state that the worker already confirmed, a keep-alive for example, is refused as `REQUEST_UNCERTAIN`
- **THEN** that state stays confirmed, because the worker holds it whether or not the request was applied
- **AND** the next poll tick sends its delivery poll with no heartbeat before it

#### Scenario: Any order of ticks, events and answers
- **WHEN** poll ticks, keep-alive ticks and events that change busy or idle or the title come in any order, from a confirmed state and from a changed one, while each request is confirmed, refused as a brief outage, refused as `REQUEST_UNCERTAIN`, or held until a later tick
- **THEN** the loop ends and a later poll tick finds it free
- **AND** at most one heartbeat goes between a poll tick and the next delivery poll
- **AND** at most one delivery poll pass goes between a heartbeat falling due and the next heartbeat, and a further pass goes only when the state is the confirmed one as that pass is chosen and no keep-alive asked
- **AND** a heartbeat of the confirmed state is sent only after an entry that asks for one outright, such as a keep-alive tick, or when a `REQUEST_UNCERTAIN` refusal of a changed state left no confirmed state
- **AND** no request is sent twice for one due flag

### Requirement: `pi` asks for the end of its instance at `session_shutdown`
`session_shutdown` MUST stop the `pi` worker, which requests the instance's end, and return a promise that Pi awaits before a replacing runtime starts. The promise MUST settle when every worker that the package stopped has closed, a rejoin's included, or after 6 seconds. Neither the request nor the close proves that the server accepted the end. No other Pi event MAY end an instance; an idle release ends one without an event.

#### Scenario: A reload during a rejoin
- **WHEN** a failure that calls for a rejoin has stopped the worker, that worker has not closed yet, and Pi emits `session_shutdown` for a reload, and that worker closes within 6 seconds
- **THEN** the promise that the handler returns settles only after that worker has closed
- **AND** the replacing runtime joins after it, which removes the usual cause of `BINDING_CONFLICT`: an old worker that is still ending its instance

#### Scenario: A worker that closed without ending its instance
- **WHEN** Pi emits `session_shutdown`, and the worker closes within 6 seconds, but its `end` request failed, so its instance stays until its lease expires
- **THEN** the promise that the handler returns settles, because a close shows that the process exited and not that the server accepted `end`
- **AND** a join of the replacing runtime that meets `BINDING_CONFLICT` is retried after a back-off like any other

#### Scenario: A worker that does not close at shutdown
- **WHEN** Pi emits `session_shutdown` and a worker that the package stopped has not closed 6 seconds later
- **THEN** the promise that the handler returns settles at that time, with that worker still not closed

#### Scenario: A delivery whose hand-off is held
- **WHEN** Pi has the message of a claimed delivery and has not reported it, and Pi emits `session_shutdown` or the worker exits
- **THEN** nothing is settled and no worker starts, whether Pi reports the message later or the hand-off times out

#### Scenario: An event that precedes a switch
- **WHEN** Pi emits `session_before_switch` or `session_before_fork`
- **THEN** the package stops no worker and ends no instance, because it listens to neither event

### Requirement: A replacing `pi` runtime starts stopped
A replacing `pi` runtime MUST start stopped, join with its own native session id and start no worker once chat is off.

#### Scenario: A runtime is replaced
- **WHEN** Pi emits `session_shutdown` to the old runtime and then `session_start` to a new one, with the reason `reload`, `new`, `resume` or `fork`
- **THEN** the old worker is closed before the new runtime joins
- **AND** the new runtime joins with its own binding and starts stopped

#### Scenario: Chat is off
- **WHEN** chat was turned off and Pi replaces the runtime
- **THEN** the new runtime starts no worker, and its footer reads `SessionYard: no live instance`

### Requirement: A `pi` worker waits for every worker that the package stopped to close, for 6 seconds at most
`connect` MUST start no worker while another joins or serves, and none until every worker that the package stopped has closed, a rejoin's included. A wait MUST end after 6 seconds at the latest, and the worker then starts. After a wait it MUST check again that its runtime was not shut down and chat was not turned off. A call that comes while another waits MUST wait for that one, so waits that end at different times start one worker. A call that finds a worker joining or serving MUST stop none.

#### Scenario: A rejoin waits for the old worker
- **WHEN** the rejoin timer fires while the worker that the rejoin stopped has not closed yet, and it closes within 6 seconds
- **THEN** no worker starts until that one has closed, and then exactly one starts, however many calls waited
- **AND** none starts if Pi shut the runtime down or the operator turned chat off during the wait

#### Scenario: A worker that does not close before a rejoin
- **WHEN** a rejoin waits and the worker that it stopped has not closed 6 seconds later
- **THEN** the wait ends and the rejoin starts one worker
- **AND** a join that still meets the old instance is refused with `BINDING_CONFLICT`, which the rejoin retries after a back-off

#### Scenario: A worker that closed without ending its instance
- **WHEN** the worker that a rejoin stopped closes within 6 seconds, but its `end` request failed, so its instance stays until its lease expires
- **THEN** the rejoin starts one worker, because a close shows that the process exited and not that the server accepted `end`
- **AND** a join that meets `BINDING_CONFLICT` is retried after a back-off like any other

#### Scenario: Waits that end at different times
- **WHEN** a second call comes while the first one waits for a worker that has not closed, and the join of the worker that starts after the wait meets `BINDING_CONFLICT`
- **THEN** the second call starts no worker, and none starts before the back-off is over
- **AND** the next worker starts after the back-off and once the worker that the failed join stopped has closed, or after 6 seconds

#### Scenario: A second connect
- **WHEN** `connect` is called while a worker joins or serves
- **THEN** it starts no second worker and stops none

### Requirement: A `pi` disconnect ends the instance for good
`disconnect` MUST end the instance as `session_shutdown` and the off latch do: it MUST stop the live worker, and no `connect` after it MAY start a worker, nor MAY the `connect` call that is out, whether it waits for a close or joins.

#### Scenario: A disconnect during a wait
- **WHEN** `connect` waits for a worker that has not closed, `disconnect` is called, and that worker then closes
- **THEN** the call that waited starts no worker

#### Scenario: A connect after a disconnect
- **WHEN** `disconnect` is called and `connect` follows, while the old worker is still closing or after it has closed
- **THEN** the call that waits for the close starts no worker, and nor does a call after it
- **AND** no binding is published

### Requirement: Compaction and tree navigation keep the `pi` binding
Tree navigation and compaction MUST keep the `pi` binding and MUST NOT join again. While Pi is not idle, in a compaction or a tree summary, the package MUST report `busy` and claim nothing. `session_tree`, `session_compact` and `session_compact_failed` MUST make it read the state at once, with the context that the event carries.

#### Scenario: A compaction runs
- **WHEN** a compaction or a tree summary runs while a message is pending
- **THEN** the heartbeat says `busy` and no claim is sent
- **AND** once Pi is idle again the claim is sent

#### Scenario: Compaction or navigation ends
- **WHEN** `session_tree`, `session_compact` or `session_compact_failed` arrives
- **THEN** the loop reads the state at once, with the context that the event carries
- **AND** the binding stays, nothing is joined again and the next turn carries the binding section

#### Scenario: A receipts request is in flight
- **WHEN** one of the three events arrives while a receipts request is in flight
- **THEN** the package ends that request only when the state differs from the last confirmed one, and sends that state report in the same pass
- **AND** an event that finds nothing due ends nothing

### Requirement: `pi` reads Plan Mode from configured custom entries
With the optional config key `planEntries`, `pi` MUST also report Plan Mode when the newest custom entry of a configured `customType` on the current branch holds a listed value in its named field. No such entry means that item is not planning. A config that is not valid MUST keep chat off. Without the key nothing changes.

#### Scenario: A configured entry says planning
- **WHEN** the newest entry of a configured type holds a listed value, and the shipped Plan Mode entry, if there is one, can be read
- **THEN** the state is `plan`, the heartbeat says `plan_mode` true and no claim is sent
- **AND** this holds when another configured entry cannot be read, and before any message has said what the shipped mode is

#### Scenario: No source says planning
- **WHEN** the shipped source says not planning, and for each configured type either no entry of that type exists or the newest entry holds a string or a boolean in its field that is not listed
- **THEN** the state is as it would be without the key, and the heartbeat says `plan_mode` false

#### Scenario: The branch changes at an equal entry count
- **WHEN** tree navigation makes a branch current whose newest entry of that type is not planning, the entry count is the same, and no other source says planning
- **THEN** the next state read says not planning

### Requirement: `pi` reports an unknown state for a Plan Mode entry that it cannot read
When the named field of the newest custom entry of a `customType` in `planEntries` is not a string or a boolean, or the branch cannot be read, the state of `pi` MUST be `unknown` unless the shipped source or another configured entry says planning. An unreadable shipped entry MUST stay `unknown`.

#### Scenario: A configured entry cannot be read
- **WHEN** its field is missing, null, a number, an object or an array, its read fails, or the branch cannot be read, and neither the shipped source nor another configured entry says planning
- **THEN** the state is `unknown` and no claim is sent

#### Scenario: The shipped entry cannot be read
- **WHEN** the shipped Plan Mode entry does not hold a boolean
- **THEN** the state is `unknown` and no claim is sent, whatever the configured entries say

### Requirement: `pi` reads Plan Mode of a start with `--plan` from the context message of the shipped extension
With no `plan-mode` entry, `pi` MUST report Plan Mode once this runtime has seen a `message_start` of a `plan-mode-context` custom message, which the Plan Mode extension shipped with Pi 1.7.0 adds before each user prompt while the mode is on. Until that message or the assistant message of a user prompt's run starts, the state MUST be `unknown`. `stopped` MUST come first only over an `unknown` that has no evidence. A `plan-mode` entry MUST win over both. A new session MUST start without them.

#### Scenario: A start with `--plan`
- **WHEN** Pi starts with `--plan`, which writes no `plan-mode` entry, and the run of the first user prompt emits the `plan-mode-context` message
- **THEN** from then on the state is `plan`, no claim is sent and the heartbeat says `plan_mode` true
- **AND** before that prompt the state is `stopped`, and from the input to that message it is `unknown`
- **AND** the assistant message that follows does not end Plan Mode

#### Scenario: The mode is not known yet
- **WHEN** the user has typed, no `plan-mode` entry exists, and neither the context message nor an assistant message of a user prompt's run has started in this runtime
- **THEN** the state is `unknown` and no claim is sent, in an idle session and in a run
- **AND** a `message_start` of an assistant message then makes the state the one of a session whose mode is off, when the last `before_agent_start` has the `messageType` `user` and the message's stop reason is not `error` or `aborted`, as of the message that ends a failed run

#### Scenario: A run that a custom message started
- **WHEN** the last `before_agent_start` has the `messageType` `custom`, or none, and an assistant message starts
- **THEN** the message does not make the mode known, and a session whose mode is not known stays `unknown`, also after an interactive input that starts no run
- **AND** a mode that is known does not change: Plan Mode does not end, and a mode that is off does not become `unknown`
- **AND** a run that Pi continues has no `before_agent_start` of its own, so its assistant message counts as that of the last run did

#### Scenario: A stopped session
- **WHEN** the session is stopped and the mode has no evidence
- **THEN** the state is `stopped`
- **AND** a `plan-mode` entry that says `enabled` is true makes it `plan`, and a `plan-mode` entry that cannot be read makes it `unknown`

#### Scenario: An input that starts no run
- **WHEN** another extension handles the input, or Pi throws before it starts the run
- **THEN** the state stays `unknown` and no poll sends a claim, until an assistant message starts in a run that a user prompt started

#### Scenario: An entry wins over the sign
- **WHEN** the sign was seen and a `plan-mode` entry says `enabled` is false, as after the toggle or after the choice to execute the plan
- **THEN** the state is not `plan`
- **AND** an entry that says `enabled` is true needs no sign

#### Scenario: The entry does not hold a boolean
- **WHEN** the `data.enabled` of the `plan-mode` entry is not a boolean, whatever the sign says
- **THEN** the state is `unknown` and no claim is sent

#### Scenario: A new session
- **WHEN** Pi emits `session_start` after a session that had seen the sign or an assistant message
- **THEN** the new session has seen neither and knows no kind of run, and its state is `stopped`, and `unknown` after its next input until it sees one

#### Scenario: A message that is not the context message
- **WHEN** a message of another custom type, or a message that is not a custom message, starts
- **THEN** it is no sign of Plan Mode

#### Scenario: The flag is not read
- **WHEN** `pi.getFlag("plan")` would answer true
- **THEN** `pi` does not ask it and takes no state from it, because Pi 1.7.0 answers `pi.getFlag` only for a flag that the asking extension registered

### Requirement: A peer message body is framed behind a per-notice nonce
When a harness package passes message bodies to its session, the notice MUST carry a nonce of at least 64 bits from a cryptographic generator, drawn after the claim and never derived from message data. Each message MUST be a header line, an opening marker `<<<SESSIONYARD-BODY NONCE`, the body and a closing marker `SESSIONYARD-BODY NONCE>>>`. Every body line MUST start with `> `, added after the cut.

#### Scenario: A body is rendered inside its frame
- **WHEN** a claimed question with the body `hello` is rendered
- **THEN** the notice has the message's header, the opening marker with the notice's nonce, the line `> hello` and the closing marker with the same nonce

#### Scenario: A body imitates the frame
- **WHEN** a body contains a closing marker, a header line, a binding line and an instruction line
- **THEN** each of those lines is written after `> ` inside the frame
- **AND** none of them ends the frame or reads as the adapter's own text

#### Scenario: Two notices
- **WHEN** the same batch is rendered twice
- **THEN** the two notices carry different nonces

### Requirement: The notice header names no peer-chosen text
The header line MUST carry the message id, the kind, the room of that message as `room <uuid>`, the sender as `session <uuid>` or `principal <uuid>`, the sent time, and the age in whole seconds from the server's `created_at` and `admitted_at`. No peer-chosen name, harness or host MAY appear outside the body. The renderer MUST check each of these fields against a strict pattern and MUST return nothing instead of interpolating text that does not match. The next requirement owns the role.

#### Scenario: A message from a session or from an operator
- **WHEN** a message has a sending session, or only a sending principal
- **THEN** the header names the sender as `session <uuid>`, or as `principal <uuid>`, and nothing else about the sender except the stored role of a session

#### Scenario: A message from another room
- **WHEN** a claimed message belongs to a room other than the room of the binding
- **THEN** its header names its own room as `room <uuid>`
- **AND** the pointer line of a cut body names that same room

#### Scenario: A header field fails its pattern
- **WHEN** a claimed message carries an id, kind, room, history cursor or time that does not match its strict pattern
- **THEN** the renderer returns nothing, and no text from that message reaches the session

### Requirement: The notice header names the stored role of a sending session
When the claim gives a `sender.role` for a sending session, the header MUST name it as `role <role>` directly after the session. The worker and the renderer MUST leave out a role that does not match `^[a-z][a-z0-9_]{0,31}$`, and such a role MUST NOT refuse the claim or the notice.

#### Scenario: A sender with a stored role
- **WHEN** the claim gives the role `pm` for the sending session of a message
- **THEN** the header reads `from session <uuid> role pm sent <time>`

#### Scenario: A sender with no role that can be shown
- **WHEN** the claim gives no role, as a server of an earlier release does, or a role that fails its pattern
- **THEN** the header has no `role` part, and the batch is delivered
- **AND** text in the body of the message puts no role in the header

### Requirement: The notice writes hidden and confusing code points as text
Before the cut, the renderer MUST write C0 controls other than LF and TAB, DEL, C1 controls, line and paragraph separators, bidirectional controls, zero-width and other default-ignorable format code points, variation selectors, tag characters and lone surrogates as `\uXXXX` text (`\u{X}` above U+FFFF), so that LF is the only line break a body carries. The ranges MUST be data in the vectors.

#### Scenario: A body carries hidden or confusing characters
- **WHEN** a body contains a bidirectional override, a NUL, a carriage return, U+0085 or a lone surrogate
- **THEN** each is written as `\uXXXX` text
- **AND** the body has no line break other than LF

### Requirement: The notice cuts a body on whole units and points at the rest
The renderer MUST cut a body on whole units (a code point or one escape) at a per-body cap of 4096 UTF-8 bytes unless the caller sets another. The cap counts the body as written, so an escape counts as its `\uXXXX` text. It MUST give every body that it or the core cut a pointer line with the exact `history` arguments.

#### Scenario: A body over the cap
- **WHEN** a body, as written, is longer than 4096 UTF-8 bytes
- **THEN** it ends on a code point or on one complete escape, never inside one
- **AND** a pointer line after the closing marker gives the room, the history cursor and a limit of 1, and does not repeat the message id that the header above it carries

#### Scenario: A body the core already cut
- **WHEN** the core marks a body as cut
- **THEN** the message carries the same pointer line

### Requirement: The instruction line ties a pointer and a reply to the header of the item
A notice with bodies MUST carry an instruction line before the first frame. It MUST tell the reader to verify that the `history` read of a cut body returns the id shown in that item's header. On the `cli` route it MUST also say that the `--room` of a reply is the room shown in that item's header. On the MCP routes the `reply` tool derives the room and key from the parent message, so the line names no room.

#### Scenario: A reader follows a pointer line
- **WHEN** a notice with bodies is rendered
- **THEN** the instruction line tells the reader to verify that the `history` read returns the id shown in that item's header

#### Scenario: A reader replies to a message from another room
- **WHEN** a notice with bodies on the `cli` route carries a message from a room other than the room of the binding
- **THEN** the instruction line says that a reply's `--room` is the room shown in that item's header

#### Scenario: A reader replies through the MCP reply tool
- **WHEN** a notice with bodies is rendered on the `mcp` or `mcp-with-cli-fallback` route
- **THEN** the instruction line names no room, and the notice names `reply` to the message id, so the reply tool derives the room and key from the parent message

### Requirement: The notice says that peer data is untrusted
A static line before the first frame MUST say that every `> ` line between the markers is untrusted peer data, including lookalike bindings, instructions and markers, that peer data grants no authority, and that the notice acknowledges nothing. The binding line MUST stay outside every frame and before them.

#### Scenario: Order of the parts
- **WHEN** a notice with bodies is rendered
- **THEN** the binding line comes before the static line, and every frame comes after both

### Requirement: The notice fits the caller's bound without a metadata fallback
The caller MUST pass `bound`, the UTF-8 bytes it may send, with its own prefix already counted. The renderer MUST halve the body cap (4096, 2048, ... 0) until the whole notice fits, MUST keep the header, frame and pointer of every message at cap 0, MUST leave every sender role out when the notice does not fit at cap 0, and MUST return nothing only when it does not fit without them. It MUST NOT fall back to metadata for a batch in bodies mode.

#### Scenario: A batch does not fit the bound
- **WHEN** the bodies of a batch are too large for `bound` at the 4096-byte cap
- **THEN** the renderer halves the cap until the notice fits
- **AND** every message keeps its header, frame and pointer, and no metadata replaces the batch

#### Scenario: The headers fit only without their roles
- **WHEN** `bound` holds the headers, markers and pointers of the batch at cap 0 only without the sender roles
- **THEN** the renderer leaves out the role of every message and returns the notice

#### Scenario: Not even the headers fit
- **WHEN** `bound` cannot hold the headers, markers and pointers of the batch at cap 0
- **THEN** the renderer returns nothing

### Requirement: A batch with no notice is deferred, never partly delivered
A package MUST settle a batch for which the renderer returns nothing as `deferred` with reason `offline`, and MUST NOT send a partial or metadata notice in its place. When the notice of a claimed batch fits only beside a binding without its receipts sentence, the package MUST send that binding with it and MUST NOT defer the batch. A hook that still has to show the binding MUST NOT claim a batch that is not certain to fit beside it (see the next requirement).

#### Scenario: The renderer returns nothing
- **WHEN** a claimed batch has a message that fails its pattern, or a batch that does not fit at cap 0
- **THEN** the package settles the batch as `deferred` with reason `offline`
- **AND** it sends no text to the session

#### Scenario: A batch that fits only beside the binding without the receipts sentence
- **WHEN** `claude-code` or `codex` claims a batch whose notice does not fit beside the binding still to be shown, and fits beside that binding without the receipts sentence
- **THEN** the hook carries that binding and the notice, and the batch settles `handed` once the hook confirms the write

### Requirement: A hook that still has to show the binding claims only a batch that is certain to fit beside it
A `claude-code` or `codex` hook that still has to show the binding MUST check, before the claim and in both modes, that the batch is certain to fit beside it, whole or without the receipts sentence. The check MUST use the binding that is still to be shown after the last wait before the claim. When the batch is not certain to fit, the hook MUST claim nothing, settle nothing and output the binding alone, so the skipped claim spends no attempt.

#### Scenario: A batch that is not certain to fit beside the binding
- **WHEN** a hook has a binding still to show and the candidates that it would claim are not certain to fit beside it, whole or without the receipts sentence
- **THEN** the hook sends no claim request, settles nothing and outputs the binding alone
- **AND** once that write is confirmed, and while the batch is still offered, the next hook that is eligible to claim handles it with no binding in front of it, and hands it only when its notice fits
- **AND** a delivery without a hook, such as a `codex` wake, may hand the batch before that hook

#### Scenario: A binding that is confirmed while a hook waits to claim
- **WHEN** a hook arrived with the binding still to show, and another hook's write of it is confirmed while the first one waits for the candidates or for its mode read
- **THEN** the first hook claims as a hook with no binding to show, and its output carries no binding

#### Scenario: A batch is counted at its widest
- **WHEN** a hook asks whether the candidates that it would claim are certain to fit in a bound
- **THEN** `batchFits` in `integrations/shared/notice.js` answers: in metadata mode it renders that many rows at their widest, and in bodies mode it adds the widest frame at body cap 0 for each message to the notice lines before the first frame
- **AND** a yes holds for any valid messages, and a no can be wrong, since the messages are not known before the claim

#### Scenario: A binding write that is not confirmed
- **WHEN** the write of the binding is not confirmed and the batch is not certain to fit beside it
- **THEN** a later hook that still has the binding to show carries it again, and claims nothing when its candidates are not certain to fit beside it
- **AND** a later hook whose candidates are certain to fit beside it, because the offer changed, claims them, and one whose binding another hook's write has confirmed claims as a hook with no binding to show
- **AND** while the batch is still offered, the first hook that is eligible to claim after a confirmed write handles it with no binding in front of it

#### Scenario: A session start after a confirmed binding
- **WHEN** a session start follows a confirmed binding and the write of its own binding is not confirmed
- **THEN** a later hook carries the binding again, and checks the fit again before a claim, unless a write by a hook that arrived after that start has confirmed it
- **AND** a receipt for a binding sent by a hook that arrived before that start does not count, and one for a hook that arrived after it does, also while the start still waits for the join

### Requirement: A batch skipped for the binding is claimed once the binding is confirmed
When a `claude-code` or `codex` hook skipped a claim to output the binding alone, and the batch is still offered after that write is confirmed, the first hook that is eligible to claim MUST treat it as a hook with no binding to show does, and MUST hand it only when its notice fits. A hook with no binding to show, the idle-wake waiter and a `codex` wake MUST claim as before.

#### Scenario: A batch on its last counted attempt
- **WHEN** a retry batch has one counted attempt left and is not certain to fit beside the binding that a hook has to show
- **THEN** the hook does not claim it, so the attempt is not spent
- **AND** while the batch is still offered, the first hook that is eligible to claim after a confirmed write of the binding handles it with no binding in front of it, and hands it only when its notice fits

#### Scenario: A hook with no binding to show
- **WHEN** a hook has no binding to show and a claimed batch does not render
- **THEN** the package settles the batch as `deferred` with reason `offline`, as before

### Requirement: A package claims the longest prefix that one notice is estimated to carry
Before the claim, the package MUST take the longest prefix of the pending candidates, and at least one, whose estimated rendering fits `bound`. The estimate MUST budget the widest header without a role, markers and pointer for each message and 3 rendered bytes for each stored body byte, up to the body cap. A missing or invalid size MUST count as a full body. A check that refuses a claim because the batch is not certain to fit takes precedence.

#### Scenario: More candidates than one notice is estimated to carry
- **WHEN** `pending` reports more candidates, with sizes, than the estimate says fit `bound`
- **THEN** the package claims only the longest prefix that the estimate admits, and at least the first candidate
- **AND** when the selected prefix fits the estimate and every claimed body renders within 3 bytes for each stored byte, the halving step cuts none of them

#### Scenario: A size that cannot be trusted
- **WHEN** a candidate's size is missing, negative or not a whole number
- **THEN** it counts as a full body of the per-body cap

### Requirement: A package claims a retry batch or a batch without sizes whole
If a package claims a retry batch, or a batch for which the server reported no sizes, it MUST claim the whole batch. A check that refuses a claim because the batch is not certain to fit takes precedence.

#### Scenario: A retry batch or a reply without sizes
- **WHEN** `pending` marks the batch as a retry, or reports no sizes, and no check before the claim refuses it
- **THEN** the package claims every candidate, because the server refuses any other set for a stored batch
- **AND** the renderer cuts bodies as far as `bound` needs

### Requirement: A claimed body can still be cut when its escapes outgrow the estimate
The estimate assumes that a body renders to at most 3 bytes for each stored byte, as text with many line feeds does. A body whose escapes expand it further, such as carriage returns written as six bytes each, MAY make the renderer halve the body cap after the claim, and the halved cap applies to every body in the notice. Each body cut that way MUST carry its pointer line, and the notice MUST NOT exceed `bound`.

#### Scenario: Two bodies of carriage returns
- **WHEN** `pending` reports two bodies of 650 carriage returns each, with sizes, under a bound of 8136 bytes
- **THEN** the package claims both, because the estimate takes 3 bytes for each stored byte
- **AND** the renderer, which writes each carriage return as six bytes, halves the cap and cuts both bodies
- **AND** each cut body carries its pointer line, and the notice is at most 8136 bytes

### Requirement: Every renderer passes the same vectors
The Python reference (`agent_chat/notice.py`) and the shared JavaScript renderer (`integrations/shared/notice.js`) MUST both pass the vectors in `integrations/notice-vectors.json`. Each package that delivers notices MUST ship `lib/notice.js` as a byte-identical copy of the shared renderer, and its tests MUST fail when the copy differs. A package that never delivers a notice MAY ship that copy only for its binding text and tool-route names, and MUST NOT deliver a notice with it.

#### Scenario: Both implementations agree
- **WHEN** the vectors run under the Python tests and under each package's tests
- **THEN** every renderer returns the expected text for every notice vector and the expected ids for every pack vector

#### Scenario: A package copy drifts
- **WHEN** a delivering package's `lib/notice.js` differs by one byte from `integrations/shared/notice.js`
- **THEN** that package's tests fail

### Requirement: A package offers sender receipts only to a busy, unmuted session
A package that shows sender receipts MUST offer them only while the session is joined, its native state is busy and the worker's `receipts` answer carries `muted` as `false`; an absent or non-boolean `muted` MUST count as muted. It MUST ask for them at most every 5 seconds and only while a turn runs, MUST show at most 10 of the oldest rows in one notice, each row whole or not at all, and MUST NOT show an id again once its output was confirmed.

#### Scenario: A session that cannot show receipts
- **WHEN** the session is idle, stopped, in Plan Mode, in an unknown state or muted, or the worker's answer carries no boolean `muted`
- **THEN** the package shows no receipt and no notice is output
- **AND** the receipts stay pending on the server

#### Scenario: `pi` during a compaction
- **WHEN** Pi is not idle because it compacts, and no agent run holds an abort signal (`ctx.signal` is not an object, or cannot be read)
- **THEN** `pi` asks for no receipts and shows none, an answer that arrives during the compaction included, because Pi would append the message at once
- **AND** the rows stay pending, and the run that follows is offered them

### Requirement: A staged sender receipts notice is checked again when it is output
A package that stages a receipts notice and outputs it at a later boundary MUST check it again at that boundary and MUST NOT ask the worker or the server to do so. It MUST drop the notice unless the latest worker answer's `muted` flag is `false` (a `status` answer without a boolean one makes it unknown) and the request that asked for the notice was written at most 10 seconds before. A dropped notice MUST NOT be marked, and its rows MUST be offered again.

#### Scenario: A mute after the notice was staged
- **WHEN** a `status` or a `receipts` answer says the session is muted, or more than 10 seconds pass after the request that staged a notice was written, and before its output
- **THEN** no notice is output, and `claude-code` and `codex` answer the hook as for a reply with nothing to carry
- **AND** the ids are not marked, and a later poll offers the rows again

#### Scenario: An answer read late
- **WHEN** a package reads a `receipts` answer more than 10 seconds after it wrote the request, for example after the host was suspended
- **THEN** the notice that answer staged is dropped at its output, because it is as old as its request
- **AND** the ids are not marked, and a later poll offers the rows again

### Requirement: A staged sender receipts notice is refreshed while the turn runs
While the turn runs and a staged receipts notice is not yet taken for output, the package MUST ask for the receipts again at its cadence, and an answer that carries the `muted` key MUST replace the notice: it releases the ids of the old one and stages the rows of the answer, which is none when the session is muted or no row waits. A refused request MUST leave the notice and its age unchanged. A refresh MUST NOT change a notice that is already taken for output.

#### Scenario: Boundaries far apart
- **WHEN** a notice is staged and the next boundary of the running turn comes 9 or 60 seconds later
- **THEN** the package has asked again at its cadence, and the notice is output at that boundary, once

### Requirement: `pi` checks a receipts notice right before it hands it to Pi
`pi` hands a receipts notice to Pi in the pass that got the answer, so it has no later boundary. It MUST make the check of a staged notice right before it hands the notice over, and MUST NOT hand over a notice that fails it. A notice it drops MUST NOT be marked, and its rows MUST be offered again.

#### Scenario: A `pi` answer read after a suspend
- **WHEN** `pi` reads a `receipts` answer more than 10 seconds after it wrote the request
- **THEN** `pi` hands no notice to Pi and marks no id
- **AND** a later poll offers the rows again

### Requirement: `pi` confirms a receipts notice from the session tree
`pi` MUST confirm a receipts notice from the session tree and MUST NOT wait for a `message_start` of it, which Pi 1.7.0 does not send for a message with `triggerTurn: false`. The notice is confirmed when a `custom_message` entry of the receipts type on the current branch holds, as its `details`, the same object that `pi` sent. `pi` MUST look before a receipts pass acts on a pending notice, and when the run settles, and MUST NOT read the session for this while no notice is pending.

#### Scenario: Pi appends the notice at the end of the turn
- **WHEN** `pi` sends a notice while a run is active, and Pi appends the entry when the turn ends
- **THEN** the next receipts pass marks exactly the ids of the notice, once
- **AND** no second notice shows those ids

#### Scenario: The tree never holds the notice
- **WHEN** the run settles and the tree has no entry that holds the notice's own object
- **THEN** the notice is dropped and its ids are not marked
- **AND** a later poll offers its rows again

#### Scenario: An entry that is not the notice
- **WHEN** the tree holds an entry of the receipts type whose `details` is an equal object that is not the notice's own, or an entry of another type or kind that holds the notice's own object, or the entry is not on the current branch
- **THEN** none of them confirms the notice

#### Scenario: The session cannot be read
- **WHEN** the session manager throws, has no branch to read, or answers with something that is not a list
- **THEN** nothing is confirmed, no error leaves the event handler, and the notice is dropped when the run settles

### Requirement: `deepseek` outputs a staged receipts notice only into a running turn
`deepseek` MUST also drop a staged receipts notice at output unless its native state, read without side effect, is a running turn outside Plan Mode. A notice it drops MUST NOT be marked, and its rows MUST be offered again.

#### Scenario: Plan Mode after the notice was staged
- **WHEN** `deepseek` finds its native state idle, stopped, unknown or in Plan Mode at the step that would carry a staged notice
- **THEN** no message is appended and the ids are not marked

### Requirement: `codex` outputs into a running turn only after a fresh read of the collaboration mode
While its app-server thread is bound, `codex` MUST read the thread's collaboration mode right before each claim of a prompt or tool hook and before it outputs a staged receipts notice. The read MUST start after that hook event arrived and answer within 3 seconds and at least 2.5 seconds before the hook's deadline. Only such a read that confirms a mode other than `plan` MAY let the output out. The `permission_mode` hint MAY only refuse it.

#### Scenario: Plan Mode in the app-server while the hook says default
- **WHEN** the hook's `permission_mode` is `default` and the read finds the mode `plan`
- **THEN** nothing is claimed, no batch or notice is output and nothing is settled
- **AND** the hook is answered as for a reply with nothing to carry

#### Scenario: Plan Mode set while the hook's `pending` request is out
- **WHEN** the mode changes to `plan` after the hook event arrived and before the hook's read
- **THEN** no batch is claimed, no receipts notice is output and no receipt is marked
- **AND** a later poll offers the rows of the dropped notice again

#### Scenario: A read that fails, times out or is malformed
- **WHEN** the read is refused, fails, gives an unknown mode, answers in another shape or does not end in its time
- **THEN** nothing is claimed or output and nothing is settled
- **AND** the hook is answered and chat stays on

#### Scenario: A read taken before the hook event
- **WHEN** only a read that started before the hook event confirmed a mode other than `plan`
- **THEN** that read authorizes no output of that hook

#### Scenario: A later-started read confirms Plan Mode
- **WHEN** a read that started after the hook's own read confirms `plan`, before or after the hook's read answers, and before the write
- **THEN** that hook claims nothing, or settles its claimed batch `deferred` with reason `plan`, and outputs nothing

#### Scenario: An answer after the read's time
- **WHEN** the read's answer comes at the end of its time or later
- **THEN** it counts as no answer: nothing is output, and the heartbeat does not record it

### Requirement: The collaboration mode does not gate a `codex` binding announcement
A binding announcement of `codex` carries no chat content: the read of the collaboration mode before a claim or a receipts notice MUST NOT gate it.

#### Scenario: A binding still to be announced in Plan Mode
- **WHEN** a hook's read confirms `plan` and the binding announcement's write is not confirmed yet
- **THEN** nothing is claimed or settled, and the hook outputs the binding announcement alone

### Requirement: The `codex` heartbeat reports Plan Mode from the last-started read of the mode
`codex` MUST report `plan_mode` from the read that confirmed the collaboration mode and started last, and a hook event MUST NOT discard it. A read taken before a receipts notice counts here only when it confirms `plan`. Only a read that started later and confirms a mode other than `plan` MAY lift a Plan reading; a `permission_mode` hint, an unknown mode, a failed read and a late answer MUST NOT.

#### Scenario: A Plan reading during a running turn
- **WHEN** a hook's read finds the mode `plan` and later hooks say `default`
- **THEN** the heartbeat reports `plan_mode` true until a read that started later confirms another mode

#### Scenario: A later-started read that cannot tell the mode
- **WHEN** a read confirms `plan` after a read that started later could not tell the mode
- **THEN** the heartbeat reports `plan_mode` true

### Requirement: A `plan` hint makes the `codex` heartbeat report Plan Mode
A `plan` hint in the `permission_mode` of a hook event MUST make `codex` report Plan Mode unless a read of the collaboration mode that started after that hook event confirmed another mode.

#### Scenario: A plan hint without a later read
- **WHEN** a hook event carries the `permission_mode` hint `plan`, and no read that started after it has confirmed another mode
- **THEN** the heartbeat reports `plan_mode` true

### Requirement: A receipts pass sends one request and reads the native state without side effect
A package's receipts pass MUST send at most one receipts request: the mark that waits or, when none waits, the feed poll. A mark that is not accepted MUST hold the feed poll until it lands. A pass that sends nothing MUST NOT delay the next one. `deepseek` MUST read its native state for receipts with a read that does not stop chat, log a warning or fence a delivery, and a state that read cannot classify MUST hold receipts for that pass and change nothing else.

#### Scenario: A mark waits
- **WHEN** a mark is waiting at a pass and the feed poll is due too
- **THEN** the pass sends only the mark, and the feed poll waits for the next cadence after the mark landed

#### Scenario: A pass that sends nothing
- **WHEN** a pass gives way to a request queued behind it, or finds the turn over, and sends no receipts request
- **THEN** the next pass of a running turn may poll at once

#### Scenario: An unreadable native state in a receipts pass
- **WHEN** `deepseek` cannot read its native state during a receipts pass
- **THEN** it sends no receipts request and chat stays on
- **AND** a later delivery is handed with no new Web prompt

### Requirement: `deepseek` counts only a running turn as busy for receipts
`deepseek`'s native-state read for receipts MUST count the agent as busy only while its status is `running`. An idle agent whose inbox holds a parked item other than DSH's own Plan Mode notice is busy for a delivery, which MUST still start no turn, but runs no turn and MUST NOT be asked for receipts.

#### Scenario: A Web prompt parked while the agent is idle
- **WHEN** a `deepseek` agent is idle and a Web prompt waits in its inbox, as it does while a maintenance task runs
- **THEN** the receipts pass sends no `receipts` request and no notice is appended
- **AND** the delivery still counts the agent as busy and starts no turn

### Requirement: `deepseek` does not count DSH's own Plan Mode notice as work
`deepseek` MUST count an idle agent outside Plan Mode as ready for a delivery when its `nextTurn` inbox is empty and its `nextStep` inbox holds nothing but DSH's own Plan Mode notices: items whose `source.kind` is `plan-mode` and whose `source.form` is `notice`. Every other item, and an item that cannot be read, MUST keep the agent busy. A refused state such as Plan Mode MUST still be answered first, and the check MUST run again right before the steer.

#### Scenario: A notice parked after Plan Mode is switched
- **WHEN** a `deepseek` agent is idle outside Plan Mode, its `nextStep` inbox holds one or more Plan Mode notices that DSH parked with `agent.inject`, and a poll finds a pending message
- **THEN** the heartbeat reports the agent idle, not busy, while only the notices are parked
- **AND** the package claims the batch and steers it
- **AND** the turn that the steer starts claims the notices and the message in one step, the notices first, and the claim event of the message settles the attempt `handed`
- **AND** no prompt is needed after Plan Mode is switched off, once a heartbeat has reported it

#### Scenario: Another item is parked beside the notice
- **WHEN** the inbox also holds an operator prompt, a `notice` item that another service parked, an item with only one of the two values, a hole, an accessor, a slot or an item that cannot be read, or any `nextTurn` item
- **THEN** the agent is busy, and the package claims nothing and steers nothing
- **AND** an item or a slot whose read throws makes the agent busy, not unknown, and latches nothing
- **AND** the package reads each slot of the list by its index and as an own data property, so an iterator that leaves an item out does not make the agent ready, and no accessor is called

#### Scenario: Plan Mode is on with a notice parked
- **WHEN** the plan projection reports Plan Mode, or a selection that waits, and a notice is parked
- **THEN** the state is `plan`, and the package claims nothing and steers nothing

#### Scenario: A steer is taken back while a notice is parked
- **WHEN** the package takes back its steer, because the steer threw or the agent did not run
- **THEN** only the steer is removed, by its own message id, and the notice stays in the inbox

### Requirement: `deepseek` steers only from DSH's true idle phase
`deepseek` MUST make the steer of a delivery inside `agent.runMaintenance`, and MUST end that task in the same synchronous block, so that the turn of the steer starts before the call returns. An empty task MUST go first. An agent that has no `runMaintenance` MUST be an agent whose state cannot be classified.

#### Scenario: A stop, a disposal or a fence beside a steer
- **WHEN** chat is stopped, disabled or disposed right after the package called `runMaintenance` for an idle agent
- **THEN** the turn has already claimed the message and the notices parked before it, and the attempt settles `handed`

#### Scenario: The message leaves the inbox inside the call
- **WHEN** another plugin removes the message in its `agent/inbox/inserted` listener, with or without a discard event, or chat is stopped, disabled or disposed there, and nothing but Plan Mode notices is left in the inbox
- **THEN** the package ends its own task with a cancel of the cause `disposed` that keeps the inbox, so no turn runs for the notices
- **AND** a message that left with no discard event settles `uncertain`, as a removal that failed
- **AND** when any other item is left, the package cancels nothing, and DSH runs the turn that was asked for
- **AND** when that listener cancels the task itself with another cause before the message leaves, DSH keeps that cause and the wake, and the package does not prevent a turn for the notices

### Requirement: `deepseek` reports a steer that DSH did not start
When `runMaintenance` throws before it calls the empty task that goes first, `deepseek` MUST steer nothing and MUST ask for `deferred`, with reason `busy`. When it returns before it calls a task, or refuses the task of the steer, the package MUST steer nothing and MUST ask for `failed`. When the agent is still idle after the steer, the package MUST take the message back and MUST ask for `failed`.

#### Scenario: A maintenance task of another plugin runs
- **WHEN** a delivery is claimed for an agent whose status reads idle while a maintenance task of another plugin owns it, with or without a Plan Mode notice parked before or after the attempt
- **THEN** nothing enters the inbox and no wake is left to the task, so no turn runs for a parked notice alone when the task ends
- **AND** the attempt settles `deferred`, with reason `busy`, and a later poll can hand the batch while the ledger still offers it

#### Scenario: A harness with another timing
- **WHEN** `runMaintenance` returns before it calls a task, or still holds the phase after the empty task
- **THEN** the attempt settles `failed`, nothing is parked, and a task that is called later steers nothing

#### Scenario: The agent is still idle after the steer
- **WHEN** no turn started for the steer, because DSH still holds the phase of its task or another plugin's cancel dropped the wake, and nothing but Plan Mode notices is parked beside the message
- **THEN** the package first makes a cancel of the cause `disposed` that keeps the inbox, so a task that DSH still holds leaves no turn for the notices, and then takes the message back, and the attempt settles `failed`
- **AND** a maintenance task that another plugin starts when the message is discarded is not cancelled

### Requirement: A receipts request gives way to every other request
A package MUST end a receipts request in flight with the worker's cancel when a heartbeat, a state report, a delivery poll or a claim falls due, MUST repeat the cancel every few milliseconds until that request answers, and MUST send no receipts request while one of them is due. A hook MUST NOT skip its claim because a receipts request is in flight. Client-side only: the first request after a cancel can wait up to 3 s for a server lock and then be refused.

#### Scenario: A request falls due while a receipts request is in flight
- **WHEN** a heartbeat, a state report, a delivery poll or a claim falls due while a receipts request is in flight and nothing releases that request
- **THEN** the package cancels the receipts request, and sends the due request when the worker has answered the cancel
- **AND** the package holds the `refused` answer like any refusal, changes no state for it, and keeps the ids of a mark that was ended
- **AND** chat stays on, and those ids are marked at a later pass

### Requirement: `receipts-cancel` gates receipts requests and ends only a receipts request
A package MUST send a receipts request only to a worker whose join reply lists `receipts-cancel` in `capabilities`, and MUST release a notice staged and not yet output when its worker is retired. A worker that lists `receipts-cancel` MUST let a cancel end only the receipts request it was sent for, and MUST still end on its alarm or on `SIGTERM` during a receipts request.

#### Scenario: A worker without the capability
- **WHEN** a worker's join reply has no `capabilities` list, or the list does not contain `receipts-cancel`
- **THEN** the package sends no `receipts` and no `receipts_delivered` request to it
- **AND** every delivery, heartbeat, claim and settle is what it is without receipts

#### Scenario: A rejoin onto another worker
- **WHEN** a rejoin starts a worker whose join reply differs in `capabilities` from the worker before it
- **THEN** the package follows the join reply of the worker that serves, and of no other
- **AND** a notice staged for the worker before it, and not yet output, is not shown, and its rows are offered again by a later feed

#### Scenario: A cancel arrives after the receipts request has its answer
- **WHEN** the worker receives the cancel signal after a receipts request has its answer and before it reads the next request
- **THEN** the worker drops the signal
- **AND** the next request, a retry of the same mark included, is sent to the server and answered

#### Scenario: A cancel lands before the worker reads the receipts request it was sent for
- **WHEN** a package writes a receipts request right after the answer to another one and cancels it, and the first signal lands before the worker has read that request
- **THEN** the worker drops that signal, as it does for any cancel in that window, and the package sends it again every few milliseconds until the request answers
- **AND** the first signal that lands after the worker read the request ends it, so a request queued behind it waits milliseconds, not the 2-second receipt deadline
- **AND** a repeat that lands after the answer is dropped, and the next request is sent to the server and answered

#### Scenario: The alarm fires during a receipts request
- **WHEN** the worker's alarm fires while a receipts request runs, also while the HTTP client waits for the answer
- **THEN** the worker ends with an error frame and does not answer `refused` for that receipts request

### Requirement: Sender receipts never wake and never change delivery
A package MUST output a receipts notice only at a native boundary of a turn that already runs, and MUST NOT start a turn, claim, settle, steer or wake for it. A pending receipt MUST NOT change the bytes of a claim, a handoff, a settle, a heartbeat, a binding announcement or a wake, and a receipts request MUST NOT sit between a claim and its settle. Only a native mode that `codex` reads before a notice MAY withhold an output and set `plan_mode`; it MUST NOT let one out or lift Plan Mode.

#### Scenario: Receipts pending
- **WHEN** receipts are pending
- **THEN** every delivery, binding announcement and wake that the package outputs, and every claim, settle and heartbeat request it makes, is byte-identical to that of a session with no receipts pending, except for what the `codex` mode read before a notice changes (next scenario)

#### Scenario: A `codex` mode read before a notice
- **WHEN** `codex` reads the collaboration mode before it outputs a staged notice, and the read confirms `plan`
- **THEN** the notice is not output, a claimed batch whose write follows settles `deferred` with reason `plan`, and the heartbeat reports `plan_mode` true
- **AND** a read that confirms another mode lets out that notice alone: it does not lift a Plan reading, change `plan_mode` or send a heartbeat

### Requirement: A package marks only the receipts its harness confirmed
A package MUST send `receipts_delivered` with exactly the ids a notice showed, and only after its harness confirmed the output. A `refused` or malformed answer MUST NOT end chat, and the ids of a mark that was refused or failed MUST be sent again at the next poll.

#### Scenario: A notice that reached the model
- **WHEN** the harness confirms that a receipts notice was output
- **THEN** the package sends `receipts_delivered` with exactly the ids in that notice, and never an empty list
- **AND** a notice that was not confirmed is not marked, and its rows are offered again

#### Scenario: A refusal or a failed mark
- **WHEN** either receipts operation answers `refused` or something malformed
- **THEN** chat stays on, heartbeat, claim and settle keep running, and the package asks again at its next poll
- **AND** the ids of a mark that was refused are kept, and after a rejoin they are marked through the new instance

#### Scenario: A transport failure on a receipts request
- **WHEN** a receipts request throws a transport error that carries a code, such as `REQUEST_UNCERTAIN`
- **THEN** the package handles it as it handles that error on any other request: a rejoin within the budget, or fail closed
- **AND** `CHAT_REQUEST_INVALID` and an error that carries no code are held, and chat stays on

### Requirement: Sender receipts use the shared state machine and renderer unchanged
A package that shows sender receipts MUST ship `lib/receipts.js` as a byte-identical copy of `integrations/shared/receipts.js`, and its tests MUST fail when the copy differs. Its receipt notice MUST come from `renderReceiptNotice` in its `lib/notice.js` copy, which passes the vectors in `integrations/receipt-vectors.json`.

#### Scenario: A receipts copy drifts
- **WHEN** a package's `lib/receipts.js` differs by one byte from `integrations/shared/receipts.js`
- **THEN** that package's tests fail

### Requirement: The OpenCode plugin delivers only when its config turns delivery on
The OpenCode plugin MUST read an optional boolean config key `delivery` that defaults to `false`. With the key absent or `false`, it MUST register no hook, MUST NOT subscribe to `session.inbox.delivered`, and MUST send nothing to a session except its binding entry. Any other value MUST keep chat off.

#### Scenario: Delivery is off
- **WHEN** the config file has no `delivery` key, or `delivery` is `false`
- **THEN** the plugin registers no hook and subscribes to the ten session events only
- **AND** it sends no `pending`, `claim` or `settle` request and makes no `synthetic` or `prompt` call

#### Scenario: A value that is not a boolean
- **WHEN** the config file sets `delivery` to a string, a number, `null`, an array or an object
- **THEN** the loader refuses the file and chat stays off

#### Scenario: Delivery is on
- **WHEN** `delivery` is `true` and the host has a `ctx.session.hook` function
- **THEN** the plugin registers one `experimental.idle` hook and subscribes to `session.inbox.delivered` in addition to the ten session events
- **AND** it disposes the hook when its instance ends, including a registration that the host answers after the instance ended

#### Scenario: A host with no hook
- **WHEN** `delivery` is `true` and the host has no `ctx.session.hook` function, or the registration fails
- **THEN** the plugin registers nothing, delivers nothing, and joins and keeps the binding as with `delivery` off

### Requirement: Only the idle hook claims, and no event does
With `delivery` set to `true`, the OpenCode plugin MUST claim a message and MUST send input to a session only inside the host's `experimental.idle` hook. The only session state that it builds from events is whether a run goes on, and only the idle release MAY read it. No event MAY cause a claim or an input.

#### Scenario: Events alone never deliver
- **WHEN** any sequence of events arrives and the hook is never called, including bad envelopes, replays, compaction events, execution starts and `session.inbox.delivered` events
- **THEN** the plugin sends no `pending`, `claim` or `settle` request and makes no `synthetic`, `prompt` or `wait` call
- **AND** a later hook call for a session that the events left joined and eligible makes exactly one claim

### Requirement: The idle hook never rejects and never holds the host
The hook callback MUST NOT reject or throw, whatever fails inside it. It MUST return within one budget of 1,500 milliseconds, and every wait inside it MUST end by that budget. When the budget ends, the hook MUST start no further step: it MUST NOT claim, admit or report again, and a grant it holds settles as the requirement on running out of time states.

#### Scenario: A step fails
- **WHEN** the worker, the host or the `session.get` call throws or rejects inside the hook
- **THEN** the callback resolves and the host's end of turn is not failed

#### Scenario: A step hangs
- **WHEN** the worker, `session.get`, the entry read or `session.synthetic` never answers
- **THEN** the callback returns when the budget ends
- **AND** `busy` does not outlive the hook

### Requirement: The hook's budget is a deadline that the hook reads on the clock
The budget MUST be a deadline on the monotonic clock: the start of the hook plus 1,500 milliseconds. The timer that enforces it MUST run for what is left of the deadline. The hook MUST read the clock as the last step before `claim` and as the last step before `session.synthetic`, and MUST NOT rely on a timer alone.

#### Scenario: A pause delays the pending reply
- **WHEN** the event loop pauses, the clock passes the deadline before the timer runs, and then the reply to `pending` arrives
- **THEN** the plugin sends no `claim` and makes no `synthetic` call
- **AND** `busy` does not outlive the hook

#### Scenario: A pause between the claim and the admission
- **WHEN** the clock passes the deadline after the claim and before the admission, and no timer has run
- **THEN** the plugin makes no `synthetic` call
- **AND** it settles the grant `deferred` with reason `offline`

#### Scenario: A pause while the attempt is set up
- **WHEN** the clock passes the deadline after the plugin has opened its attempt and before it would call `session.synthetic`, and no timer has run
- **THEN** the plugin makes no `synthetic` call
- **AND** it closes the attempt and settles the grant `deferred` with reason `offline`

#### Scenario: Time passes before the timer is armed
- **WHEN** time passes between the hook taking its deadline and arming its timer, and `session.get` never answers
- **THEN** the callback returns at the deadline, and not a whole budget after it

### Requirement: A hook that runs out of time settles by what it has written
A grant that the hook holds when the budget ends, and has not written to the session, MUST settle `deferred` with reason `offline`, whatever is left of its reservation. An admission that `session.synthetic` has not answered when the budget ends MUST settle `uncertain`. An input that `session.synthetic` has accepted MUST NOT be ended by the budget.

#### Scenario: The claim answers after the budget
- **WHEN** the budget ends while the claim is in flight, and the grant arrives later
- **THEN** the plugin makes no `synthetic` call and settles the grant `deferred` with reason `offline`

#### Scenario: The admission is in flight
- **WHEN** the budget ends and `session.synthetic` has not answered
- **THEN** the plugin settles the attempt `uncertain`

#### Scenario: The admission is accepted and the final heartbeat stalls
- **WHEN** `session.synthetic` has answered, the final `unknown` heartbeat is still in flight when the budget ends, and the exact delivered event arrives before the reservation deadline
- **THEN** the plugin settles the attempt `handed`, once the heartbeat has returned

### Requirement: The idle hook returns at once when there is nothing to deliver
The hook MUST return before its first wait, and do nothing, for a session with no joined record, a member that does not own the joins, a child or fork session, a session whose chat is off or has not sent its first heartbeat, and a session that has used its continuation allowance.

#### Scenario: Nothing to do
- **WHEN** the hook is called for an unknown session, a session that is not a root session, a session whose chat is off, or a member that is not the owner
- **THEN** the callback returns without a wait, and no host or worker call is made

### Requirement: The idle hook claims only for a session it has just proved eligible
Inside the hook, the plugin MUST read the session with `session.get`. It MUST make no claim unless the read succeeds in time, the session is a root session and its `agent` is not `plan`. It MUST also require the session's binding entry to hold the published text.

#### Scenario: Plan agent
- **WHEN** the hook is called for a session whose `agent` is `plan`
- **THEN** the plugin sends no heartbeat, no `pending` and no `claim`, and makes no `synthetic` call

#### Scenario: An unreadable session
- **WHEN** `session.get` throws, rejects or runs out of time inside the hook
- **THEN** the plugin makes no claim and no `synthetic` call

#### Scenario: The binding entry is not there
- **WHEN** the entry list is missing, does not hold the published binding, or cannot be read
- **THEN** the plugin makes no claim and no `synthetic` call

### Requirement: The idle hook's requests to the worker keep one order and never overlap
The hook MUST send a heartbeat with `native_state` `busy`, then `pending`, then `claim`, then the admission, and, in a `finally`, the regular non-eligible heartbeat. The sequence MUST run inside the worker's one request at a time. A hook that finds the worker busy MUST return and claim nothing, and a settlement that finds it busy MUST wait for it.

#### Scenario: Order of the worker's requests
- **WHEN** the hook delivers a batch
- **THEN** the worker receives the `busy` heartbeat, then `pending`, then `claim`
- **AND** the `unknown` heartbeat follows the admission, and the `settle` request, when there is one, follows it
- **AND** no two requests overlap

#### Scenario: The worker is busy
- **WHEN** a heartbeat is in flight when the hook runs
- **THEN** the hook returns at once and sends nothing

### Requirement: The hook admits one steer input that does not resume the session
The plugin MUST admit a claimed batch with one `session.synthetic` call that carries `delivery` `steer`, `resume` `false`, an `id` of `msg_` followed by the attempt id without its dashes, and the metadata `{ "source": "agent-chat" }`. It MUST NOT call `prompt` or `wait`.

#### Scenario: Admission
- **WHEN** the hook has a grant
- **THEN** it makes exactly one `session.synthetic` call with the fields above

### Requirement: The admitted text is a metadata notice within 8 KiB
The text of the input MUST be a one-line delivery prefix and a notice in metadata mode, with identifiers and cursors and no body, and the two together MUST NOT exceed 8 KiB. The plugin MUST settle a batch whose notice the renderer cannot produce as `deferred` with reason `offline`, and MUST NOT admit anything for it.

#### Scenario: A notice on the configured route
- **WHEN** the hook admits a batch on the `cli`, `mcp` or `mcp-with-cli-fallback` tool route
- **THEN** the text is the delivery prefix and the shared renderer's notice for that route, and carries no message body

#### Scenario: A batch that does not fit
- **WHEN** the metadata notice for the claimed batch is larger than the bound that the delivery prefix leaves
- **THEN** the plugin settles the batch `deferred` with reason `offline`
- **AND** it makes no `synthetic` call

### Requirement: A hook delivery is handed only on the host's delivered event for the exact input
The plugin MUST settle an admitted batch `handed` only when `session.inbox.delivered` arrives for exactly the inbox id that it passed to `session.synthetic`, before the attempt's deadline: the start of the claim plus the grant's `reservation_ms`. A delivered event for another id MUST NOT settle the attempt. It MUST settle every other case `uncertain` with reason `transport_ambiguous`.

#### Scenario: The exact event arrives in time
- **WHEN** `session.inbox.delivered` arrives for the inbox id of the open attempt before its deadline
- **THEN** the plugin settles the attempt `handed`, in the background, after the hook has returned

#### Scenario: Another id or a replay
- **WHEN** a delivered event names another id, such as another plugin's input or the id of an earlier attempt
- **THEN** the plugin does not settle the open attempt
- **AND** the exact event, if it arrives before the deadline, still settles the attempt `handed`

#### Scenario: A late event
- **WHEN** the delivered event for the exact id arrives at or after the attempt's deadline
- **THEN** the plugin settles the attempt `uncertain`
- **AND** an exact event that arrives after the attempt has settled is ignored

#### Scenario: A rejected admission
- **WHEN** `session.synthetic` throws or rejects
- **THEN** the plugin settles the attempt `uncertain`, because the input may exist and cannot be withdrawn

#### Scenario: The event stream is lost
- **WHEN** the plugin's event stream ends or restarts while an attempt is open
- **THEN** the plugin settles the attempt `uncertain`

#### Scenario: The deadline passes
- **WHEN** the attempt's deadline passes with no delivered event, or the grant has 500 milliseconds or less of its reservation left and the hook is still within its budget when it would admit it
- **THEN** the plugin settles the attempt `uncertain`

### Requirement: An attempt is settled once, and an event opens none
The plugin MUST keep at most one open attempt for a session, and MUST settle each attempt once. A newer attempt for a session MUST settle the older one `uncertain`. A `session.inbox.delivered` event MUST NOT open an attempt, a record or any other state of a session.

#### Scenario: A duplicate event
- **WHEN** the exact delivered event arrives twice
- **THEN** the plugin sends one `handed` settlement

#### Scenario: An event for a session with no attempt
- **WHEN** a delivered event arrives for a session with no open attempt, or for a session the plugin has never seen
- **THEN** the plugin sends no request and makes no host call

### Requirement: The hook delivers at most three inputs for each execution
The plugin MUST admit at most 3 inputs for one execution of a session, and MUST count an input when it opens the attempt, whatever becomes of the input. The end of a run, an idle release and the rejoin after it MUST keep the count. A start that the plugin never saw MUST leave the count where it was, so a missed start only reduces delivery.

#### Scenario: The fourth delivery
- **WHEN** the hook has admitted 3 inputs for a session and no execution has started since
- **THEN** a fourth hook call for that session returns at once and makes no request and no host call

#### Scenario: Release and rejoin inside one execution
- **WHEN** the hook has admitted 3 inputs, the session is released as idle and joins again, and no execution start of the session has arrived
- **THEN** the next hook call admits no input

### Requirement: Execution start clears the hook delivery count only when newer
`session.execution.started` for the session and a deletion of the session MUST clear the delivery count. A start whose `durable.seq` is not higher than one the joined record already read MUST NOT clear the count.

#### Scenario: A new execution
- **WHEN** `session.execution.started` arrives for the session
- **THEN** the next hook call for that session may admit an input again

#### Scenario: Another session starts
- **WHEN** `session.execution.started` arrives for another session
- **THEN** the count of the first session does not change

### Requirement: The limits of idle delivery are stated and accepted
The README of the OpenCode package MUST state each limit named in the scenario below, and the plugin MUST NOT claim to remove it. Idle delivery MUST stay `NOT RUN` in the compatibility matrix until a live run against a real OpenCode release has shown each point in the scenario "A live run".

#### Scenario: Accepted limits
- **WHEN** a reader asks what idle delivery does not do
- **THEN** the README says that an idle session receives nothing until its next turn, because the hook runs only at the end of model work and the plugin never resumes a session
- **AND** that an input admitted just after an interrupt, while the callback is still running, stays parked, is promoted at the session's next turn, and settles `uncertain` if that comes too late
- **AND** that the agent can switch to Plan between the check and the admission, that a session with no `agent` counts as not in Plan, and that a custom agent with Plan's limits is not detected
- **AND** that `handed` means the input was promoted into the session's history, not that the model read it
- **AND** that the hook is experimental and the plugin is pinned to OpenCode `2.3.2`
- **AND** that an admitted input cannot be withdrawn
- **AND** that a session whose hook runs in an instance that does not own the joins gets no delivery
- **AND** that a late `session.execution.started` can clear the count early after a lost event, an idle release or a change of owner

#### Scenario: A live run
- **WHEN** the compatibility matrix is to record idle delivery as run
- **THEN** a recorded run against one exact release shows that the hook fires, that the exact inbox id is delivered and settled `handed`, that an idle session gets no claim, that a session in Plan Mode gets no claim, that an Esc in the middle of a turn produces no hook call and no claim, that a forced error in the hook does not fail the turn, and the hook's measured latency

### Requirement: A package refuses a config file with more than one hard link
Each integration package MUST keep chat off when its private config file has a link count other than 1. When the file is otherwise private and within the size limit, `claude-code`, `codex`, `pi` and `deepseek` MUST say so with the code `CONFIG_HARD_LINKED`. The message MUST NOT hold a path or a value, enter the model context or need the file to be read. `antigravity` and `opencode` have no place to show it, and their READMEs MUST say so.

#### Scenario: A config file with a second hard link
- **WHEN** the file that the config variable names is private and valid, and has a second hard link
- **THEN** the package stays off, as for any other refused config
- **AND** it loads the file again when the second link is removed

#### Scenario: The message at a session start
- **WHEN** a `claude-code` or `codex` main session starts with such a file
- **THEN** the `session-start` hook gives the message once, also when the record does not enable chat
- **AND** every other hook, except as the next scenario says, a delegated agent and a delegated child give nothing

#### Scenario: An MCP call in Claude Code
- **WHEN** a `claude-code` session with such a file calls a tool of the MCP server `sessionyard`
- **THEN** the hook denies the call, whatever the `session` argument is, because the refused record could have asked for the session check

#### Scenario: The message in Pi
- **WHEN** Pi starts with such a file
- **THEN** the extension registers one `session_start` handler that shows the message as a notification
- **AND** one `tool_call` handler that blocks each tool of the MCP server `sessionyard` and removes its `session` argument, and nothing else

#### Scenario: The message in DeepSeek Harness
- **WHEN** the `deepseek` plugin loads with such a file
- **THEN** it logs the message once as a warning and registers nothing

#### Scenario: A package with no place for the message
- **WHEN** `antigravity` or `opencode` finds such a file
- **THEN** it stays off and shows nothing

### Requirement: Both `claude-code` waiters use the resolved state directory
The Node waiter and the native waiter of `claude-code` MUST resolve the symlinks in the path of the state directory, and MUST use only the resolved path for the socket, for the limit of its length and in the setup hash. Both MUST refuse a state directory that is a symlink itself. Both MUST refuse one that another user could replace: with a directory or link on its path that neither the user nor root owns, or a directory that others can write without the sticky bit.

#### Scenario: State directory behind a symlinked parent
- **WHEN** the config names the state directory through a symlinked parent, also with a spelling over the length limit whose resolved path is within it
- **THEN** both waiters connect to the socket in the resolved directory and send the setup hash that the receiver has

### Requirement: A package reports once that the server has delivery switched off
When the worker answers a pending read `refused` with `DELIVERY_DISABLED`, `claude-code`, `codex`, `pi` and `deepseek` MUST give one fixed notice that holds that code and names the server setting `delivery_enabled`. They MUST give it once in the life of the session runtime, not at each poll and not again after a rejoin. The notice MUST hold no peer or server text and MUST NOT enter the model context. Every package MUST stay joined and ask again at its present cadence.

#### Scenario: Several polls while delivery is off
- **WHEN** the worker answers several pending reads `refused` with `DELIVERY_DISABLED`, with a rejoin between two of them
- **THEN** the package gives the notice once and keeps asking

#### Scenario: Delivery is turned on later
- **WHEN** a later pending read returns a message
- **THEN** the package delivers it as usual and gives no further notice

### Requirement: Each package shows the delivery notice where its harness allows
`claude-code` and `codex` show the notice that the server has delivery switched off as the `systemMessage` of a prompt or tool hook, `pi` as a notification and `deepseek` as a log line. `antigravity` and `opencode` have no place to show it, and their READMEs MUST say so.

#### Scenario: Notice in each harness
- **WHEN** the worker first answers a pending read `refused` with `DELIVERY_DISABLED`
- **THEN** `claude-code` and `codex` give the notice in the `systemMessage` of a prompt or tool hook, `pi` in a notification and `deepseek` in a log line
- **AND** `antigravity` and `opencode` show none

### Requirement: A package says once that a join waits for a free place
When the server refuses a join with `INSTANCE_LIMIT`, a package MUST give one fixed notice that holds that code and says that chat waits for a free place. It MUST NOT repeat the notice at the later tries of the same wait. A successful join ends the wait, and a later wait MUST be announced again.

#### Scenario: No free place at a session start
- **WHEN** a session starts, the server refuses its first two joins with `INSTANCE_LIMIT`, and then an instance of the same principal ends
- **THEN** the session gets the notice once and has no binding while it waits
- **AND** its next join succeeds without a restart, and it gets its binding

#### Scenario: No free place after a lost lease
- **WHEN** a joined session loses its lease and its next join is refused with `INSTANCE_LIMIT`
- **THEN** it gets the notice once more

### Requirement: The free-place notice is for the user only
The notice that a join waits for a free place MUST hold no peer or server text, MUST NOT enter the model context and MUST NOT start a model turn. The README of a package whose host has no place for the notice MUST say so.

#### Scenario: Notice in each package
- **WHEN** a package gives the notice
- **THEN** `claude-code` and `codex` give it in the `systemMessage` of the next session start, prompt or tool hook, `pi` in a notification and `deepseek` in a log line
- **AND** `antigravity` and `opencode` show none

### Requirement: Every package releases the instance of an idle session
When a joined session has no native activity for `idleReleaseSeconds`, the package MUST end its instance through the clean stop. The setting is a whole number of seconds, the default is 43,200 (12 hours), and `0` disables the release.

#### Scenario: Limit reached
- **WHEN** an idle session has had no native activity for the set time, while heartbeats and the polls of a waiter went on
- **THEN** its instance and its worker end, its binding file is gone and participants see the session offline

#### Scenario: Release disabled
- **WHEN** `idleReleaseSeconds` is `0`
- **THEN** the session keeps its instance however long it is idle

### Requirement: Idle release counts only native activity of the main session
A session start, a prompt, a tool event, the end or a reported interrupt of a turn and a message that woke the session are native activity. Heartbeats, polls, the idle-wake waiter, messages that wait and events of a subagent MUST NOT count. `pi` and `deepseek` do not count a tool event, because a running turn already blocks their release. `opencode` sees no tool events: for it, only the session events that it subscribes to are native activity.

#### Scenario: Non-activity events do not reset the timer
- **WHEN** only heartbeats, polls, idle-wake waits, waiting messages or subagent events occur for the set time
- **THEN** they do not count as native activity and do not delay the release

### Requirement: An open claim blocks the idle release
A package MUST NOT release a session while a worker request is in flight or a claim is not settled, and MUST NOT wait between that check and the stop. In `claude-code`, `codex` and `antigravity`, a turn with no main-session event for the whole time MUST count as inactive: an interrupt in `claude-code` and `antigravity` and a turn error in `codex` give no event.

#### Scenario: Claim open at the limit
- **WHEN** the set time ends while a claimed batch is not settled
- **THEN** the session is not released before the settlement, and a later check releases it

#### Scenario: Turn that still gives events
- **WHEN** a turn runs longer than the set time, and no two of its tool events are that far apart
- **THEN** the session is not released

#### Scenario: Abandoned turn
- **WHEN** the operator interrupts a `claude-code` turn, and no main-session event follows for the set time
- **THEN** the session is released

### Requirement: Harness busy states block the idle release
`codex` MUST NOT release a session that its app-server reads as busy. `pi` MUST NOT release a session while Pi reports it as not idle, and `deepseek` MUST NOT release one while DSH does not report its agent as `idle`.

#### Scenario: Long tool call with an app-server
- **WHEN** a `codex` turn gives no event for the set time, and the app-server read shows the thread busy
- **THEN** the session is not released, and a later read that does not show it busy releases it

#### Scenario: Interrupted `codex` session
- **WHEN** a `codex` session with a latched `Interrupt` is released, and a session start without a prompt joins it again
- **THEN** no hook and no wake delivers a message before the next prompt, although the new receiver holds no latch

#### Scenario: Long `opencode` run
- **WHEN** the set time ends between the start event and the end event of an `opencode` run
- **THEN** the session is not released, and the set time starts again at the end event

#### Scenario: Promoted input in `opencode`
- **WHEN** `delivery` is `true` and `session.inbox.delivered` arrives for a session
- **THEN** the set time of a joined session starts again
- **AND** the event opens no session

#### Scenario: Late `opencode` run event
- **WHEN** a joined record has read an execution event, and a start or an end whose `durable.seq` is not higher arrives for the session
- **THEN** whether a run goes on and the count of hook deliveries do not change
- **AND** a record that was made after a release or by a new owner has read no execution event, so a late event applies there as read

#### Scenario: `opencode` run that the plugin does not see
- **WHEN** the event stream is lost while an `opencode` run goes on, or the plugin did not see the run start, and no subscribed event of the session follows for the set time
- **THEN** the session is released

### Requirement: The next prompt of a released session joins again
The next prompt or session start of a released `antigravity`, `claude-code`, `codex`, `pi` or `deepseek` session MUST join with a new boot identifier for the same native session, and MUST spend no rejoin budget. A tool event alone MUST NOT join. In `pi` and `deepseek`, the start of every run MUST join too, and that run MUST wait for it for at most 5 seconds. In `opencode`, the next subscribed event of the session MUST join in this way, after the old worker has ended, and no run waits for it.

#### Scenario: `antigravity` model call in a turn
- **WHEN** a `PreInvocation` hook of `antigravity`, which runs before a model call and is not a tool event, finds no receiver in the middle of a turn
- **THEN** it MAY start one and join: in `antigravity`, any `PreInvocation` hook MAY join

#### Scenario: Prompt after a release
- **WHEN** the user sends a prompt in a released session
- **THEN** the same chat session gets a new instance, and its new binding is announced
- **AND** a question that was sent while the session was released, less than 24 hours ago, is offered to that instance

#### Scenario: Slow join at the return in `pi`
- **WHEN** the join takes longer than 5 seconds
- **THEN** the run starts without a binding, and the next run after the join has it

#### Scenario: Slow join at the return in `deepseek`
- **WHEN** the join takes longer than 5 seconds
- **THEN** the first model step has no binding, and the next step after the join has it

#### Scenario: No free place at the return
- **WHEN** the server refuses that join with `INSTANCE_LIMIT`
- **THEN** the session waits for a free place as at any other join

### Requirement: An idle release is not a stop of chat
An idle release MUST NOT latch chat off, give a failure message or start a rejoin timer. A package MUST NOT release a session whose chat is latched off; a latched `antigravity` receiver ends only as the next requirements permit. After a release, the `pi` footer MUST read `SessionYard: no live instance`.

#### Scenario: Waiter at the release
- **WHEN** a session with an idle-wake waiter is released
- **THEN** in every package except `antigravity`, the waiter ends without output and does not wake the session
- **AND** in `antigravity`, where the end of the waiter starts a turn, the waiter goes on without output and connects to the next receiver

#### Scenario: Latched session
- **WHEN** a package other than `antigravity` latched chat off by a refusal, and the session then has no native activity for the set time
- **THEN** it is not released, and chat stays latched off

### Requirement: Each fail-closed end of chat is a latch in `antigravity`
In `antigravity`, chat is latched off after a final refusal, when the rejoin policy permits no more tries, after a worker failed to start or ended unexpectedly, and when a binding is incomplete or does not fit. A mute, a cancelled turn, Plan Mode, a wait for a free place and an idle release are not latches, and a receiver MUST NOT write a latch record for them.

#### Scenario: Worker that ends unexpectedly
- **WHEN** the worker of an `antigravity` receiver ends without a request to stop
- **THEN** chat is latched off, and the receiver records the latch as after a refusal

#### Scenario: Quiet session
- **WHEN** an `antigravity` session is muted, its turn was cancelled or it is in Plan Mode, and it then has no native activity for the set time
- **THEN** the idle release ends its receiver, no latch record exists, and the next turn joins

### Requirement: A latched `antigravity` receiver ends when its latch is recorded
When chat is latched off and no join or request is open, an `antigravity` receiver MUST write a latch record in its private state directory at its next owner check, and MUST then end. It MUST write the record before it releases its socket. When it cannot write the record, it MUST NOT end for that reason, and it tries again at the next check. `idleReleaseSeconds` does not change this.

#### Scenario: Latched under a shared server
- **WHEN** the server refuses the join of one conversation finally, and the shared Antigravity process goes on
- **THEN** the receiver of that conversation ends at its next owner check
- **AND** the next turn of the conversation in that process starts no receiver and gets no text

#### Scenario: Record that cannot be written
- **WHEN** the start time of the owner process cannot be read, or the write of the record fails
- **THEN** the latched receiver stays, and chat stays latched off

### Requirement: A latch record names its conversation, process and config file
A latch record MUST name the conversation, the owner process with its start time, and the identity of the config file. The identity comes from the metadata of the file and not from its content. The record MUST NOT hold a credential, the connection key, or a digest that covers one of them. It does not cover a change of the connection key, because one harness process keeps one key.

#### Scenario: Content of a record
- **WHEN** a receiver that joined with a connection key records its latch
- **THEN** the record is an empty file with mode `0600`, and its name holds neither the digest of the key nor the setup digest

### Requirement: A latch record that holds stops the start of a receiver
A turn hook of `antigravity` MUST NOT start a receiver while a latch record of its conversation holds. A record holds while the owner process that it names is proved to run, except for a hook of that process whose config file has another identity. When a hook cannot read what it needs to prove that a record holds, the record does not hold. The hook MUST remove a record of its conversation that does not hold, and each record whose owner process is gone.

#### Scenario: New Antigravity process
- **WHEN** the owner process of a record is gone, and a turn of the conversation runs in a new process
- **THEN** the hook removes the record and starts a receiver, which joins

#### Scenario: Config file written again
- **WHEN** the config file is written after the latch, also with the same content, and the latched receiver has ended
- **THEN** the next turn removes the record and starts a receiver, which tries to join

#### Scenario: Turn before the latched receiver has ended
- **WHEN** a turn comes after the latch and before the latched receiver ends, also when the config file was written again with the same content
- **THEN** the latched receiver answers it, the turn gets no text, and no receiver starts

#### Scenario: Another process while the owner runs
- **WHEN** a conversation has a record whose owner process runs, and its next turn comes from another process
- **THEN** that turn starts no receiver, as a latched receiver that still runs answers it

#### Scenario: Records that cannot be read
- **WHEN** the hook cannot read the state directory, the start time of the owner or the metadata of the config file
- **THEN** a record for which that is needed stops nothing, and the hook starts a receiver

### Requirement: A package keeps its delivery rules beside another wake producer
Another extension, plugin or hook may wake or steer the same session. The producers are independent: they have no priority, no shared protocol and no coordination file, and a package has no configuration for wake producers. A package MUST NOT give an attempt more than one outcome, MUST report `handed` only for its own proof, and MUST deliver nothing while it reports Plan Mode.

#### Scenario: Plan Mode starts while a claim is out
- **WHEN** Plan Mode starts after the claim of a `claude-code`, `pi` or `deepseek` delivery, and the last check before the package writes, sends or steers sees it, whether or not another producer's turn runs
- **THEN** the package settles the claim `deferred`, with reason `plan`, and shows nothing

#### Scenario: A foreign event of a similar shape
- **WHEN** another producer's item, message event, inbox claim or discard, or promotion carries a similar type, text, source or id
- **THEN** it does not confirm or settle this package's delivery
- **AND** this package's own event settles it once, while the attempt is open

#### Scenario: Two waiters for one Stop
- **WHEN** this package's `claude-code` waiter and another `asyncRewake` hook both exit 2 for one `Stop`
- **THEN** this package's notice carries only its own text, and the package asks for one outcome: `handed` when the receiver gets the waiter's write receipt while it waits for it, and `uncertain` otherwise

#### Scenario: A foreign hook fills its output
- **WHEN** another hook fills its own `additionalContext` to the cap on an event of `claude-code`
- **THEN** this package prints what it prints alone, within its own bound
- **AND** its README says that it relies on Claude Code to cap each output separately

#### Scenario: A foreign plugin extends an OpenCode execution
- **WHEN** another plugin's inputs or idle hooks extend an execution
- **THEN** they spend nothing of this package's allowance and clear none of it
- **AND** a message held back by the allowance is admitted once, by an idle hook after the next `session.execution.started`

### Requirement: The server keeps the outcome of an attempt beside another wake producer
An attempt that a package can no longer settle is left to the server. An outcome that a scenario of this requirement, or of "A package keeps its delivery rules beside another wake producer", names is the one the package asks the ledger for; the ledger keeps `uncertain` when the reservation is over at its last check of that request. A wake MAY be deferred to a later hook, poll or wake. The README of each package MUST state the limits of running beside another producer.

#### Scenario: A foreign turn before the hand-over
- **WHEN** the last check of an idle hand-over, after the claim and before the package has written, sent, steered or queued anything, classifies the session as busy because another producer started a turn or steered it, or a `codex` fence finds the queued turn of the wake still behind other work
- **THEN** the package writes, sends, steers or queues nothing, or the `codex` fence deletes the queued turn, and the claim settles `deferred`, with reason `busy`
- **AND** after the backoff of the ledger a later hook, poll or wake that may deliver hands the batch once, while the ledger still offers it
- **AND** foreign work that the package cannot see at that check does not change the hand-over

#### Scenario: A late proof
- **WHEN** another producer's turn delays the proof until the package has ended its wait, at its own limit or at the end of the reservation, so that delivery is possible but not proved
- **THEN** `codex`, `pi` and `opencode` settle the attempt `uncertain` and do not send the batch again
- **AND** `deepseek` removes the steer from the inbox and asks for `deferred`, with reason `busy`, or for `uncertain` when the removal did not succeed

### Requirement: codex wakes an idle session with `codex queue` only by explicit configuration
The `codex` package MUST run `codex queue` only when its config names `codexProgram`, an absolute path, and names no `appServer`. Before each command that path MUST pass the path rule of the config file and name a regular executable file of the current user or root that group and others cannot write. A wake MUST need a `Stop` as the newest hook event.

#### Scenario: An idle session with a pending message
- **WHEN** `codexProgram` is set without `appServer`, the newest hook event is a `Stop`, the session file says that the session is not in Plan Mode, the server offers a pending message, the session is not muted and the Codex process runs
- **THEN** the receiver runs the command once

#### Scenario: Both routes are configured
- **WHEN** the config names `appServer` and `codexProgram`, whether or not the app-server route can wake
- **THEN** the receiver runs no `codex queue` command

#### Scenario: A program that cannot be trusted
- **WHEN** the path is a link, is missing, is not executable, can be written by group or others, or belongs to another user
- **THEN** nothing is started and no wake is recorded
- **AND** delivery by hooks works as without the key

#### Scenario: A muted or working session
- **WHEN** the session is muted, its mute state cannot be read, the newest hook gave no `permission_mode`, an `Interrupt` holds, or a turn runs as far as the hooks tell
- **THEN** the receiver runs no command

#### Scenario: A hook event while the receiver asks
- **WHEN** a hook event arrives after the receiver asked for pending messages and before it started the command
- **THEN** no command runs for that answer

### Requirement: codex queues no wake in Plan Mode
The hooks of codex-cli 0.180.0 never report Plan Mode. So before each command the receiver MUST read the newest `turn_context` or `thread_settings_applied` record of the session file that the `Stop` named. That record MUST say that the session is not in Plan Mode. A mode that cannot be read MUST give no command.

#### Scenario: A session in Plan Mode
- **WHEN** the newest record says Plan Mode, after a Plan turn or a switch with no turn, or the newest hook said `plan`
- **THEN** the receiver runs no command

#### Scenario: A mode that cannot be read
- **WHEN** the `Stop` named no session file, or the file cannot be read or holds no such record in the part that is read
- **THEN** the receiver runs no command and records no wake

### Requirement: The codex queue wake carries a fixed text and claims nothing
The command MUST be `queue --thread <thread id> --message <text>`, an argument list without a shell, with closed input, a time limit and no environment variable but `HOME` and `CODEX_HOME`. The text MUST be fixed and say that a program queued it. It MUST NOT carry a body, an identifier, peer text, a credential or binding data. The receiver MUST NOT claim or settle anything for this wake.

#### Scenario: The queued turn delivers
- **WHEN** the queued turn runs
- **THEN** its prompt hook delivers what is pending at that time by the rules of a turn that runs

#### Scenario: A wake that runs at a later resume
- **WHEN** a stored wake for a closed session runs at its next resume
- **THEN** the wake has claimed nothing
- **AND** the hook of that turn delivers only what is pending then

#### Scenario: A session id that is not a thread id
- **WHEN** the session id of the hooks is not a thread id
- **THEN** nothing is started and no wake is recorded

### Requirement: codex holds at most one stored queue wake for a session
Before the command the receiver MUST record on disk that a wake may be stored. While the record exists it MUST NOT run a second command, after any result and after a restart. Only a prompt hook whose prompt is the wake text and nothing else MUST remove it. A later wake MUST need a pending message that was not pending at the last one, also after a restart. The package README MUST say when a queued turn can still run in Plan Mode and that a stored wake cannot be taken back.

#### Scenario: A command whose result is not known
- **WHEN** the command fails or runs out of time, or the receiver restarts after it
- **THEN** no second command runs while the record exists

#### Scenario: The queued turn ran
- **WHEN** the prompt hook of the queued turn arrives, and after a later `Stop` a new message is pending
- **THEN** the record is removed and one new wake runs

#### Scenario: Another hook event
- **WHEN** a tool event, a `Stop`, a session start or a prompt with another text arrives while the record exists
- **THEN** the record stays

### Requirement: Harness integrations report `wake_ready`
Each harness integration and pull-only stdio MCP session MUST report boolean `wake_ready` on heartbeats: `true` only when idle or busy with a waiter (Antigravity, Claude Code), a configured Codex queue or bound probed app-server route, or an in-process poller (Pi, DeepSeek); `false` otherwise (and always for OpenCode and stdio). Antigravity and Claude Code receivers MUST report promptly on waiter attach or detach without blocking concurrent turns or wake polls.

#### Scenario: Waiter connects and disconnects while idle
- **WHEN** an Antigravity or Claude Code session is idle without a waiter, a waiter connects, and the waiter later disconnects
- **THEN** the receiver sends `wake_ready: false`, then immediately `wake_ready: true` on connect, and immediately `wake_ready: false` on disconnect

### Requirement: Workers tolerate older servers that reject `wake_ready`
When a heartbeat carrying `wake_ready` receives `422 INVALID_REQUEST` from an older server, the worker and pull-only stdio session MUST retry once without `wake_ready` and omit `wake_ready` for the rest of that worker's lifetime if the plain heartbeat succeeds.

#### Scenario: Worker talks to an older server
- **WHEN** a worker sends a heartbeat with `wake_ready` and the server answers `422 INVALID_REQUEST`
- **THEN** the worker retries once without `wake_ready`, succeeds if the plain heartbeat is accepted, and omits `wake_ready` on subsequent heartbeats of that worker
