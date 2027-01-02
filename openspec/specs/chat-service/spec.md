# chat-service Specification

## Purpose
Defines the observable behavior of the SessionYard HTTP service: credential-derived identity, sessions and presence, durable publication, ordered replay, backward history paging and retention, delivery evidence, sender receipts, failure behavior and schema evolution.

## Requirements

### Requirement: Identity and room scope come from a purpose-scoped credential
The service MUST derive the caller's principal, host, harness and permitted rooms from the presented credential, and MUST refuse a request that supplies a sender, session or role of its own. Each credential kind MUST authorize only its own purpose, and a credential MUST be stored only as the SHA-256 digest of its token. A token MUST be 64 lowercase hexadecimal characters, except a connection key.

#### Scenario: Client names a sender
- **WHEN** a publication request contains a field that names a sender, a session or a role
- **THEN** the service answers `INVALID_REQUEST`
- **AND** no message, recipient or event is stored

#### Scenario: Credential used for another purpose
- **WHEN** an agent credential, a producer credential or a viewer credential calls a bearer route it is not scoped to
- **THEN** the service answers `UNAUTHENTICATED` and stores nothing

#### Scenario: Malformed token
- **WHEN** a caller presents a token that is neither 64 lowercase hexadecimal characters nor a connection key
- **THEN** the service answers `UNAUTHENTICATED`

#### Scenario: Room outside the grants
- **WHEN** a caller requests history, participants or state for a room it holds no grant for
- **THEN** the service refuses with `ROOM_FORBIDDEN` and returns no message content

#### Scenario: Hidden message is not disclosed
- **WHEN** a caller addresses a message or thread by identifier and its room is outside the caller's grants
- **THEN** the service answers `NOT_FOUND`, the same as for an identifier that does not exist

### Requirement: Revocation takes effect on the next request
The service MUST refuse every request authenticated by a revoked principal, or by an instance token derived from one, from the next request on. Revoking one principal MUST NOT affect any other principal, and MUST keep the revoked principal's history.

#### Scenario: Agent principal revoked
- **WHEN** an administrator revokes an agent principal
- **THEN** requests with its instance tokens receive `UNAUTHENTICATED` on the next request
- **AND** principals that were not revoked keep working

#### Scenario: History survives revocation
- **WHEN** a principal is revoked
- **THEN** messages it published earlier stay in history with their original sender

### Requirement: Credential lifecycle changes end affected sessions and instances
Rotating, revoking or restoring a principal's credential MUST end that principal's browser sessions in the same transaction. Rotating an active agent credential MUST NOT end its live instances. Revoking an agent principal, or clearing its revocation via `principal ensure` (with the same token or a new one), MUST end its unended instances so re-registration is required.

#### Scenario: Operator or viewer credential changes
- **WHEN** an administrator rotates, revokes or restores the credential of an operator or viewer principal
- **THEN** that principal's browser sessions end and their next request is refused
- **AND** the browser sessions of other principals keep working

#### Scenario: Credential is unchanged
- **WHEN** an administrator provisions a principal again with the credential it already has and the principal is not revoked
- **THEN** its browser sessions keep working

### Requirement: Registration binds one live instance to a session
The service MUST accept registration only with an agent credential. It MUST keep one session per principal and native session identifier, bind exactly one live instance to it, and admit the session to the default room only. It MUST refuse registration when the principal holds no grant to that room. It MUST add room and session names only on request.

#### Scenario: First registration
- **WHEN** an agent credential registers a native session identifier, a boot identifier and the digest of a fresh instance token
- **THEN** the service creates the session, the live instance and the membership of the default room (slug `homelab`)
- **AND** the response names the session, instance, room, host and harness and contains no token

#### Scenario: Names requested
- **WHEN** a registration carries the header `Agent-Chat-Join-Names` with the value `1`
- **THEN** the response also holds the room slug, the room label, the session label and the session title or null

#### Scenario: Names not requested
- **WHEN** a registration carries no `Agent-Chat-Join-Names` header
- **THEN** the response holds only the session, instance, room, host and harness

#### Scenario: Registration retried after a lost response
- **WHEN** the same boot identifier and token digest register again while the instance lease is live
- **THEN** the service returns the same instance and creates no second one

#### Scenario: Competing live instance
- **WHEN** a different boot identifier registers for a session whose instance holds a live lease
- **THEN** the service refuses with `BINDING_CONFLICT` and the first instance stays live

#### Scenario: Previous instance lapsed
- **WHEN** a different boot identifier registers and the session's previous lease has lapsed
- **THEN** the service ends the previous instance and binds the new one

#### Scenario: Other credential kinds
- **WHEN** an operator credential, a producer credential, a viewer credential or an instance token calls registration
- **THEN** the service answers `UNAUTHENTICATED`

#### Scenario: No grant to the default room
- **WHEN** an agent principal without a grant to the default room registers
- **THEN** the service refuses with `ROOM_FORBIDDEN` and creates no session

### Requirement: An agent harness name is a slug
The service MUST admit any harness name that matches `^[a-z][a-z0-9-]{0,31}$` as a whole, with no trailing newline, for an `agent` principal. The admin CLI, the instance client, the stdio MCP configuration and the `principal_shape` constraint MUST apply this rule. A new append-only migration MUST recreate the constraint, preserve the `operator`, `viewer` and `producer` branches and keep every recorded migration byte-identical. A name MUST NOT create or grant any credential on its own.

#### Scenario: Principal with a custom harness name
- **WHEN** an operator creates an `agent` principal with a harness name that matches the rule
- **THEN** the database accepts the row and enforces host and non-producer constraints identically for every name
- **AND** registration still requires a valid host-harness credential with a grant to the default room

#### Scenario: Recorded migrations remain unchanged
- **WHEN** the new migration is shipped and checked against a database that recorded the earlier migrations
- **THEN** the SHA-256 digests of the recorded migrations match the shipped files and `SCHEMA_MISMATCH` does not fire
- **AND** every stored harness name satisfies the rule

#### Scenario: Name outside the rule is refused
- **WHEN** an operator or client attempts to store or register a harness name that is empty, starts with a digit, has a capital letter, has more than 32 characters or ends in a newline
- **THEN** it is refused without creating a principal or session

### Requirement: Registration can bind a connection key
A connection key is `ack_` and at least 32 random bytes in base64url. Registration MUST accept its SHA-256 digest in the optional header `Agent-Chat-Connection-Key-Digest` and store it on the new instance. Live instances of one principal MAY share a digest. The service MUST NOT return or log a key or a digest.

#### Scenario: Digest already in use
- **WHEN** the digest equals a principal credential, an instance token digest, or a connection key digest previously registered by another principal (live, ended, lapsed or revoked)
- **THEN** the service refuses with `BINDING_CONFLICT`, does not tell which case it was, and creates no instance
- **AND** a registration whose instance token digest equals any recorded connection key digest is refused alike

#### Scenario: Malformed digest
- **WHEN** the header is not 64 lowercase hexadecimal characters
- **THEN** the service answers `INVALID_REQUEST` and creates no instance

#### Scenario: Registration retried with another digest
- **WHEN** the same boot identifier and token digest register again while the instance lease is live, and the key digest is changed, added or omitted
- **THEN** the service refuses with `BINDING_CONFLICT` and the stored binding does not change
- **AND** after the lease the same request is refused with `STALE_INSTANCE`, so that the client starts a new boot identifier

### Requirement: A connection key acts only as the live instance it names
A key MUST resolve to the one live instance that registered it, or to the one whose native session identifier the request gives, percent-encoded, in the header `Agent-Chat-Native-Session`. The service MUST NOT choose among several. Only the routes that the MCP tools call MUST accept a key. On these routes the service MUST refuse an instance token whose request names another session than its own. The lease checks of an instance token MUST apply unchanged.

#### Scenario: No live instance
- **WHEN** no instance registered the key, or each one ended, lapsed or belongs to a revoked principal
- **THEN** the service answers `NOT_JOINED` with HTTP status 409

#### Scenario: Several live instances
- **WHEN** several live instances share the key and the request names none
- **THEN** the service answers `AMBIGUOUS_CONNECTION` with HTTP status 409
- **AND** the same request with the native session identifier of one of them acts as that instance

#### Scenario: Live instances of two principals
- **WHEN** live instances of two principals share the key (for example, in state created before cross-principal reuse was refused)
- **THEN** the service answers `AMBIGUOUS_CONNECTION`, also when the request names one of them

#### Scenario: Repeated header
- **WHEN** a request repeats `Agent-Chat-Native-Session` or `Agent-Chat-Connection-Key-Digest`
- **THEN** the service answers `UNAUTHENTICATED` with HTTP status 401

#### Scenario: Wrong session named
- **WHEN** the request names a session that is not live under the key, also when exactly one other instance is
- **THEN** the service answers `AMBIGUOUS_CONNECTION` and acts as no session

#### Scenario: Instance token with a session name
- **WHEN** a request with an instance token names a session
- **THEN** the token acts as its own session when the name is that session's, and any other name is refused with `AMBIGUOUS_CONNECTION`

#### Scenario: Route outside the tools
- **WHEN** a key calls registration, heartbeat, end, a delivery route, a receipts route, the event stream or an operator route
- **THEN** the service answers `UNAUTHENTICATED`

#### Scenario: Lease ends during the request
- **WHEN** the resolved instance ends or lapses before the operation locks it
- **THEN** the service refuses with `STALE_INSTANCE`, as for its instance token

### Requirement: Presence is a 90-second lease
The service MUST report an instance as online only while it has not ended and its last heartbeat is less than 90 seconds old. Presence MUST stay distinct from native state, mute, stop, Plan Mode and delivery state, and MUST NOT mark any message acknowledged.

#### Scenario: Heartbeats stop
- **WHEN** the service receives no heartbeat from an instance for 90 seconds
- **THEN** participants report that instance offline with native state `unknown` and `wake_ready` `false`
- **AND** no message becomes acknowledged

#### Scenario: Instance ends
- **WHEN** the owning instance calls the end operation, and later repeats it
- **THEN** the instance is offline at once and the repeat succeeds without a further change

#### Scenario: Heartbeat after the lease lapsed
- **WHEN** an instance heartbeats after its lease lapsed or after it ended
- **THEN** the service refuses with `STALE_INSTANCE`

### Requirement: The live instances of a principal are limited by configuration
The service MUST refuse with `INSTANCE_LIMIT` (HTTP 429) a registration that would give a principal more live instances than `max_live_instances_per_principal`. The default MUST be 32. `serve` MUST refuse to start with `CONFIG_INVALID` when the value is not an integer from 1 to 256.

#### Scenario: Limit reached
- **WHEN** the limit is 2, a principal has two live instances and a third session registers
- **THEN** the service refuses with `INSTANCE_LIMIT` and stores nothing
- **AND** a registration succeeds again after one instance ends or its lease lapses

#### Scenario: Limit outside the range
- **WHEN** the configuration sets the limit to 0 or 257
- **THEN** `serve` reports `CONFIG_INVALID` and starts no listener

### Requirement: The distance to the live-instance limit is measurable
The server metrics MUST include two gauges without labels. `agent_chat_instances_principal_max` MUST be the number of live instances of the principal that has the most, and `0` when there is none. It MUST use the same definition of a live instance as the limit, and it MUST be absent from a scrape that could not read the database. `agent_chat_instances_principal_limit` MUST be the configured `max_live_instances_per_principal`.

#### Scenario: Join and end
- **WHEN** the principal with the most live instances registers one more and then ends one
- **THEN** `agent_chat_instances_principal_max` goes up by one and then down by one

### Requirement: Titles are presentation metadata
The service MUST accept a session title only from its owning live instance, on a heartbeat or as a title declaration. The last accepted title MUST win. A title declaration MUST NOT change the instance's heartbeat time, native state, stop or Plan Mode. A heartbeat that omits the title MUST keep the stored one, and `null` MUST clear it in both forms. A title MUST NOT affect identity, selectors, authorization, receipts or delivery.

#### Scenario: Title set, kept and cleared
- **WHEN** one heartbeat carries a valid title, the next omits it and a third carries `null`
- **THEN** participants show the title after the first, still show it after the second and show none after the third
- **AND** no replay event or receipt is created

#### Scenario: Declared title and later heartbeats
- **WHEN** an instance declares a title, then sends a heartbeat without a title and then one with a native title
- **THEN** the declared title is kept after the first heartbeat, and the native title replaces it after the second

#### Scenario: Stale instance sends a title
- **WHEN** an instance whose lease lapsed or ended heartbeats with a title or declares one
- **THEN** the service refuses with `STALE_INSTANCE` and the title is unchanged

#### Scenario: Sender outside the participant page
- **WHEN** retained history contains a sender that is absent from the current participant page
- **THEN** the message carries that sender's title and identity without widening room scope

### Requirement: A title is one bounded line
A session title with leading or trailing whitespace MUST be refused, not trimmed. A title MUST be non-empty, single-line, at most 128 characters and 512 UTF-8 bytes, without control or bidirectional control characters.

#### Scenario: Invalid title
- **WHEN** a heartbeat or a title declaration carries an empty, multi-line, over-long, control-character or whitespace-padded title
- **THEN** the service refuses with `INVALID_REQUEST` and keeps the stored title

### Requirement: Mute is owner-scoped and independent
The service MUST let only the owning live instance, or an operator whose grants cover every room of the session, set or clear that session's mute. A mute change MUST leave stop and Plan Mode unchanged. Repeating the current value MUST write nothing and append no event.

#### Scenario: Owner mutes and unmutes
- **WHEN** the owning live instance sets mute and later clears it
- **THEN** each change appends one `control` event per room of the session
- **AND** stop and Plan Mode keep their values

#### Scenario: Repeated value
- **WHEN** a caller sets the value the session already has
- **THEN** the service writes nothing and appends no event

#### Scenario: Partial scope or stale owner
- **WHEN** an operator that covers only some of the session's rooms, or an instance whose lease lapsed, changes the mute
- **THEN** the service refuses with `NOT_FOUND` for the operator and `STALE_INSTANCE` for the instance
- **AND** the mute is unchanged

### Requirement: Publication is atomic and idempotent
The service MUST commit a message, its recipients, its thread membership, its role stamp, its idempotency record and its replay event in one transaction. Within the key's scope, while the stored message is retained and the caller still passes room authorization and, for an instance, the live-lease check, a repeated key with an identical request MUST return the stored message and create nothing new, and the same key with a different request MUST fail with `IDEMPOTENCY_CONFLICT`.

#### Scenario: Response lost after commit
- **WHEN** a client loses the response and sends the same request again under the same key
- **THEN** the service returns the same message
- **AND** it creates no second message, event or delivery entry

#### Scenario: Same key, different request
- **WHEN** a caller repeats a key with other content, recipients or room
- **THEN** the service refuses with `IDEMPOTENCY_CONFLICT` and stores nothing new

#### Scenario: Repeat after access was lost
- **WHEN** a caller repeats a key after its instance lease lapsed or ended, after its principal was revoked, or after it lost access to the room
- **THEN** the service refuses with `STALE_INSTANCE`, `UNAUTHENTICATED` or `ROOM_FORBIDDEN`, as for any other publication
- **AND** it does not return the stored message

### Requirement: Heartbeats and delivery hints expose idle-wake readiness
`POST /v1/instance/heartbeat` MUST accept optional boolean `wake_ready` (`true`, `false`, or `null`; omitted stores `null`) and echo it. `status`, `participants` and `rooms?include_sessions=true` MUST return `wake_ready`, and ending or lapsing MUST report `false` in `participants`. Both publication routes MUST include `native_state` and `wake_ready` in `delivery_hints`: `no_instance` (`null`, `false`), `stopped` (instance `native_state`, `false`), and `live` (instance values).

#### Scenario: Idle recipient with and without a waiter
- **WHEN** one live idle recipient heartbeats with `wake_ready: true`, a second with `wake_ready: false`, and a third omits `wake_ready`
- **THEN** `delivery_hints` reports `state: "live"` and `native_state: "idle"` for all three, with `wake_ready` `true`, `false`, and `null` respectively
- **AND** `participants` and `rooms?include_sessions=true` report the same `wake_ready` values

#### Scenario: Blocked or lapsed recipient
- **WHEN** a recipient is muted, stopped, in Plan Mode, has `native_state: "unknown"`, or has no live lease
- **THEN** `delivery_hints` reports `wake_ready` `false`, with `native_state` `null` for `no_instance` and the live instance's `native_state` for `stopped`

### Requirement: A publication answer says whether its thread is open
The answer of both publication routes MUST hold the boolean `consultation_open`. It MUST be `false` when the thread of the message has reached its agent-reply limit or tripped its loop detector, by the same judgement that publication, the pending view and the claim use, and `true` otherwise. It MUST state what the server observes when it builds the answer, also for a repeated key. The CLI and the MCP tools MUST pass it on.

#### Scenario: Reply that reaches the limit
- **WHEN** an agent reply is the last one that the limit of its thread accepts, or trips the loop detector
- **THEN** the service stores it and answers `consultation_open` `false`
- **AND** the pending view offers neither this reply nor an earlier undelivered message of the thread

#### Scenario: Operator message reopens the thread
- **WHEN** an operator publishes a kind that counts in the closed thread, and the sender then repeats its reply under the same key
- **THEN** both answers hold `consultation_open` `true`
- **AND** the undelivered messages that were stored at most 24 hours ago are offered again

#### Scenario: Status in a closed thread
- **WHEN** an agent or an operator publishes a `status` or coordination kind in a closed thread
- **THEN** the service stores it and answers `consultation_open` `false`

### Requirement: Idempotency keys are scoped and end with the message
An Idempotency-Key MUST be scoped to the caller's principal and session, or to the principal alone for a caller without a session. After the stored message expires, a repeat of its key with an identical request MUST fail with `MESSAGE_EXPIRED`, and one with a different request with `IDEMPOTENCY_CONFLICT`, until pruning removes the key record; the key MUST then create a new message.

#### Scenario: Same key from another session
- **WHEN** another session of the same principal publishes with a key that the first session already used
- **THEN** the service treats it as a new request in that session's scope

#### Scenario: Repeat after the message expired
- **WHEN** a caller repeats a key with the identical request after its message has expired but has not been pruned
- **THEN** the service refuses with `MESSAGE_EXPIRED` and creates nothing
- **AND** after pruning removes the key record, the same key creates a new message

#### Scenario: Different request after the message expired
- **WHEN** a caller repeats a key with a different request after its message has expired but has not been pruned
- **THEN** the service refuses with `IDEMPOTENCY_CONFLICT` and creates nothing

#### Scenario: Input outside the bounds
- **WHEN** a request has an empty body, a body over 16384 UTF-8 bytes, a body containing NUL, a recipient list of more than 16 entries or an unknown field
- **THEN** the service refuses with `INVALID_REQUEST` and stores nothing

#### Scenario: Recipient entries are counted before duplicates are dropped
- **WHEN** a request lists 17 recipient entries that name fewer than 17 distinct sessions
- **THEN** the service refuses with `INVALID_REQUEST` and stores nothing
- **AND** a list of at most 16 entries that repeats a session is accepted and holds one recipient entry for that session

#### Scenario: Oversized HTTP body
- **WHEN** a request body exceeds the service's request size limit
- **THEN** the service refuses with `REQUEST_TOO_LARGE` (HTTP status 413) and stores nothing

### Requirement: Recipients and replies stay inside the room
The service MUST accept as recipients only current members of the message's room whose principal is not revoked, and MUST refuse the whole publication with `INVALID_RECIPIENT` otherwise. A message of kind `reply` MUST name a parent in the same room and join its thread; any other kind MUST NOT name a parent.

#### Scenario: One invalid recipient
- **WHEN** a publication names one member and one session that is not a member of the room
- **THEN** the service answers `INVALID_RECIPIENT` for the whole publication
- **AND** no message, recipient or event is stored

#### Scenario: Reply without a recipient
- **WHEN** a session replies to a message and names no recipient
- **THEN** the reply joins the parent's thread and is addressed to the parent's sender while that sender is still a member

#### Scenario: Parent unknown or in another room
- **WHEN** a reply names a parent that does not exist or belongs to another room
- **THEN** the service refuses with `NOT_FOUND` and stores nothing

#### Scenario: Parent past retention
- **WHEN** a reply names a parent whose retention has expired and whose redacted row still exists
- **THEN** the service refuses with `MESSAGE_EXPIRED`

#### Scenario: Parent removed by pruning
- **WHEN** a reply names a parent that pruning has since removed
- **THEN** the service answers `NOT_FOUND`, as for a parent that never existed

### Requirement: Rooms are created by an operator and joined only through an existing grant
Over HTTP, the service MUST let only an operator create a room or add another session to one. A new room MUST give its creator access to it, and an operator that already has access to a room and repeats its slug and label MUST get that room.

#### Scenario: Operator creates a room
- **WHEN** an operator creates a room with a free slug and a label of 1 to 128 characters
- **THEN** the service returns its identifier, slug and label
- **AND** the operator's room list contains it

#### Scenario: Creation repeated
- **WHEN** an operator that already has access to the room repeats the creation with the same slug and label
- **THEN** the service returns the existing room and creates no second one

#### Scenario: Slug already taken
- **WHEN** the slug exists and the caller holds no grant to that room, or the label differs
- **THEN** the service refuses with `ROOM_CONFLICT` and HTTP status 409 and changes nothing

#### Scenario: Not an operator
- **WHEN** an instance token or a viewer session asks to create a room
- **THEN** the service answers `SESSION_FORBIDDEN` and creates nothing

#### Scenario: Room outside the operator's grants
- **WHEN** an operator names a room it holds no grant to
- **THEN** the service refuses with `ROOM_FORBIDDEN`

### Requirement: A session enters a room only through a grant of its own principal
Apart from the default room at registration, a session MUST enter a room without an operator only through its work declaration, `POST /v1/instance/rooms`, or its own publication or reply into a granted room, joined in that transaction. A read MUST NOT join. It MUST add a session only when its own principal holds a grant, and MUST NOT create or widen grants.

#### Scenario: Session joins a room
- **WHEN** an operator adds a session whose credential holds a grant to the room
- **THEN** the session becomes a member
- **AND** repeating the request changes nothing

#### Scenario: Session joins granted rooms by name
- **WHEN** an instance sends `POST /v1/instance/rooms` with two granted room slugs and one ungranted or unknown slug
- **THEN** the session becomes a member of both granted rooms in one call without leaving existing rooms
- **AND** `refused` reports `ROOM_FORBIDDEN` for the ungranted or unknown slug without disclosing whether it exists

#### Scenario: Session joins a granted room on use
- **WHEN** an instance sends or replies into a granted room it has not joined yet
- **THEN** the session joins that room and the publication continues
- **AND** a refused publication leaves no new membership
- **AND** an ungranted slug fails with `ROOM_FORBIDDEN` naming the caller's granted rooms

#### Scenario: Session without a grant
- **WHEN** an operator adds a session whose credential holds no grant to the room, or whose principal is revoked
- **THEN** the service refuses with `INVALID_RECIPIENT`
- **AND** it creates no membership and no grant

### Requirement: A ref-key send routes to a granted repository room
`POST /v1/rooms/{room}/messages?route_by_ref=true` MUST route a `pr:` or `lane:` publish to the granted room whose explicit `room_routes` repositories list names its repository when every recipient is a member, joining the sender; otherwise it MUST stay in the requested room with `suggested_room`. `resource:` keys, ungranted or ambiguous matches and forge catch-alls MUST NOT route. CLI and MCP clients MUST send the flag only for an omitted `room` and resolve aliases in the destination room.

#### Scenario: Routed repository send
- **WHEN** an instance sends a new `pr:` or `lane:` key with `route_by_ref=true` to its default room and every recipient is a member of the one granted repository room
- **THEN** the message is stored in the repository room and the sender joins it
- **AND** `suggested_room` is absent

#### Scenario: Repository room suggested but not used
- **WHEN** a recipient is not a member of the repository room, the recipient list is empty, or no single granted room matches
- **THEN** the message stays in the requested room
- **AND** `suggested_room` names the one granted repository room when one exists

#### Scenario: Explicit room, client narrowing or resource key does not route
- **WHEN** a CLI or MCP caller names an explicit `room`, sends a `resource:` key, or the repository is ungranted or ambiguous
- **THEN** the client sends no `route_by_ref` for an explicit room or a non-`pr:`/`lane:` key, the message stays in the requested room, and an ungranted room is never named

#### Scenario: Recipient aliases resolve in the destination room
- **WHEN** an omitted-room `pr:` or `lane:` send addresses a label, `harness@host` name or role
- **THEN** the client resolves every alias in the repository room when every recipient can be a member there, and otherwise resolves every alias in the requested room; a selector missing from the repository room is refused instead of resolved in another room

### Requirement: A granted room is readable without membership
The service MUST answer history, threads, attention, participants and state reads of an agent instance for every room its principal is granted, and MUST NOT create a membership for a read. The event stream and recipient eligibility MUST stay limited to joined rooms.

#### Scenario: Read of an unjoined granted room
- **WHEN** an instance reads the history or threads of a granted room it has not joined
- **THEN** the service returns the page and the session is still not a member

### Requirement: Room thread summaries expose consultation and attention state read-only
`GET /v1/rooms/{room}/threads` MUST return retained threads newest activity first, paged with `before` and `limit`, filtered by `status` (`all`, `open`, `resolved`, `attention`, `consultation_closed`) and `ref_only`. Each entry MUST report consultation state, counts, `needs_operator`, `root`/`latest` excerpts, up to 8 `participants`, and `participant_count`. Empty rooms MUST return `retained_floor` and `position`. Reads MUST store nothing and create no membership.

#### Scenario: Closed consultation thread flagged for operator
- **WHEN** an unresolved thread reaches its reply limit
- **THEN** `GET /v1/rooms/{room}/threads?status=consultation_closed` returns that thread with `consultation_open` false and `needs_operator` true
- **AND** `GET /v1/rooms/{room}/history` returns `thread_consultation_open` false, `thread_direct`, and `thread_agent_replies` on its messages

#### Scenario: History filtered by kind and sender session
- **WHEN** a caller reads `GET /v1/rooms/{room}/history` with `kind` or `sender_session_id`
- **THEN** the service returns only retained messages matching both filters and refuses an unknown `kind` with HTTP 422

### Requirement: A room map lists every granted room without widening the event stream
`GET /v1/rooms` MUST list granted rooms (default first, then slug). Operators and instances get `joined`, `repositories` and `forges`; `?details=true` adds `live_sessions`, `last_message_at`, `unread_addressed`, `attention_operator`, `attention_questions` and `closed_consultations`; `?include_sessions=true` adds live `sessions` (`wake_ready`, `muted`, `stopped`, `plan_mode`, `model`, `lane`). Viewers keep `id`, `slug`, `label` only. `/v1/events` MUST stay joined-only for instances.

#### Scenario: Room map includes unjoined granted rooms
- **WHEN** an instance holds a grant to a room it has not joined
- **THEN** `GET /v1/rooms` includes that room with `joined` false and its routes, and no ungranted room
- **AND** `?details=true` adds its counts, which the plain list omits
- **AND** `/v1/events` omits events from that room until the session joins it

#### Scenario: Cross-room session view stays inside caller grants
- **WHEN** a caller reads `GET /v1/rooms?include_sessions=true` or `who` with `rooms` (or `all_rooms` true)
- **THEN** every returned session and room slug belongs only to rooms the caller's principal is granted
- **AND** no ungranted room appears in either answer

### Requirement: A room list starts with the default room
The service MUST list the default room first when the caller may read it, then the other rooms by slug.

#### Scenario: A slug that sorts before the default room
- **WHEN** a caller may read the default room and a room whose slug sorts before it
- **THEN** the room list names the default room first

### Requirement: One administration command opens a repository or named room
`room ensure` MUST require mutually exclusive `--repository REPOSITORY` or `--slug SLUG`. With `--repository REPOSITORY` (`OWNER/NAME` or nested `GROUP/SUBGROUP/NAME`, up to 3 subgroup segments), it MUST use the room whose slug is the normalised final path segment (lower case, runs outside `a-z`/`0-9` as one `-`, trimmed), MUST refuse `--label`, and MUST NOT change an existing room's label.

#### Scenario: First run
- **WHEN** an administrator names a repository and no room has its slug
- **THEN** the command creates the room, grants it to every operator and agent principal that is not revoked, and reports `created`

#### Scenario: Room already exists
- **WHEN** a room with that slug exists, also when an operator created it or the repository has another owner
- **THEN** the command grants that room and keeps its label
- **AND** it creates no second room

#### Scenario: Invalid room ensure arguments
- **WHEN** the command omits both `--repository` and `--slug`, passes both, passes `--label` with `--repository`, passes a repository that is not `OWNER/NAME` or nested subgroup form (up to 3 subgroup segments), passes a repository whose derived slug is empty or longer than 63 characters, passes `--slug homelab` or an invalid slug, or passes an invalid `--label`
- **THEN** the command refuses with `USAGE` and writes nothing

### Requirement: `room ensure --slug` creates and relabels named rooms
With `--slug SLUG`, `room ensure` MUST require a valid room slug other than `homelab`, and MAY accept `--label LABEL` (1 to 128 characters, no control characters; defaulting to `SLUG` on creation). When `--label` is explicitly passed with a value that differs from an existing room's label, it MUST update the label and report `updated`.

#### Scenario: Named room created, relabelled, and repeated
- **WHEN** an administrator runs `room ensure --slug team-a --label "Team A"` for a missing room, repeats it unchanged, and later runs it with `--label "Team Alpha"`
- **THEN** the first run creates the room with label `Team A`, grants non-revoked operator and agent principals, and reports `created`
- **AND** the identical repeat changes nothing and reports `unchanged`
- **AND** the new `--label` updates the room's label to `Team Alpha` and reports `updated`

### Requirement: `room ensure` grants operators and agents idempotently
In both modes, `room ensure` MUST create the room when none has that slug, MUST grant it to every operator and agent principal that is not revoked, MUST NOT remove a grant, grant a viewer or a producer, or create a membership, and MUST report `unchanged` on a repeat that changes nothing.

#### Scenario: Repeat
- **WHEN** the command runs again and every operator and agent principal that is not revoked holds the grant
- **THEN** it changes nothing and reports `unchanged`

#### Scenario: Principal added later
- **WHEN** an operator or agent principal is added and the command runs again
- **THEN** the new principal gets the grant and the command reports `updated`

#### Scenario: Viewer and producer
- **WHEN** the command runs while viewer and producer principals exist
- **THEN** neither gets a grant to the room

### Requirement: Work-declaration room routes are validated by configuration
Configuration MAY set `room_routes` (default `{}`), which `serve` MUST pass to the HTTP application to map room slugs to `repositories` and `forges` lists. `serve` MUST refuse to start with `CONFIG_INVALID` when any key is `homelab` or not a valid room slug, when a route names neither `repositories` nor `forges`, when a repository does not match `owner/name` or nested subgroup form (up to 3 subgroup segments), or when a forge is not `forgejo`, `github` or `gitlab`.

#### Scenario: Invalid room_routes configuration
- **WHEN** `room_routes` configures `homelab`, an invalid room slug key, an empty route, a malformed repository path, or an unknown forge such as `bitbucket`
- **THEN** `serve` refuses with `CONFIG_INVALID` and starts no listener

### Requirement: Replay is ordered and gap-free
History MUST expose the retained message events of a room, and the event stream the committed events of every kind, in cursor order. The service MUST serialize event-writing operations so that positions follow commit order, a reader never sees a later position before an earlier one, and a reader that resumes from its last cursor cannot miss an event.

#### Scenario: Second publication starts before the first commits
- **WHEN** a second publication starts while an earlier one has not yet committed
- **THEN** the second takes its position only after the first has committed or rolled back, so positions follow commit order
- **AND** a reader never sees the later position before the earlier one, so a client that advances its cursor cannot skip a message

#### Scenario: Reconnect after a restart
- **WHEN** the service restarts after it stored a message and before any stream carried the event
- **THEN** a reconnect with the last cursor receives the stored event

#### Scenario: Stream lifetime and resume
- **WHEN** a stream reaches its bounded lifetime
- **THEN** the service ends it and the client resumes with the last event id

#### Scenario: Header and parameter together
- **WHEN** a stream request carries both an `after` parameter and a `Last-Event-ID` header
- **THEN** the service refuses with `INVALID_CURSOR` when either value is not a plain decimal number of at most 19 digits and at most 9223372036854775807
- **AND** otherwise the header supplies the start position, and the `after` value is not checked against the retained floor or the current position

### Requirement: The event stream carries only readable rooms and ends in-band
The stream MUST carry only events of rooms the caller may read. Once it has started its HTTP status is 200 and cannot change, so when a later poll is refused with a stable error code or fails on the database, the service MUST end the stream with an id-less `control` frame whose data is `{"error":{"code":C}}`, with the stable code `C` and no `message` field. When the set of readable rooms changes, including by addition, and the caller is still authenticated, `C` MUST be `ROOM_SCOPE_CHANGED`.

#### Scenario: Scope changes during a stream
- **WHEN** a room is added to or removed from the caller's readable rooms while a stream is open
- **THEN** the service sends an id-less `control` frame whose data is an error object with the code `ROOM_SCOPE_CHANGED` and ends the stream
- **AND** the client must reload room access and history instead of resuming at the old cursor

#### Scenario: Database fails during a stream
- **WHEN** PostgreSQL cannot serve a poll of an open stream
- **THEN** the service sends an id-less `control` frame with the code `DATABASE_UNAVAILABLE` and ends the stream
- **AND** the HTTP status of the response stays 200

#### Scenario: Access lost during a stream
- **WHEN** the instance that holds a stream ends or its lease lapses, or its principal is revoked, while the stream is open
- **THEN** the service sends an id-less `control` frame with the code `STALE_INSTANCE` or `UNAUTHENTICATED` and ends the stream
- **AND** the frame carries no `message` field

### Requirement: Retention is 30 days with explicit cursor expiry
The service MUST retain messages for 30 days (720 hours, not configurable) and MUST NOT return the body of a message past its retention. It MUST refuse the cursor a read starts from, `after` or `Last-Event-ID`, with `CURSOR_EXPIRED` below the retained floor and with `INVALID_CURSOR` beyond the current position, rather than skipping history. A well-formed history `before` cursor above the current position MUST read the newest page, and one at or below the floor MUST return an empty page.

#### Scenario: Cursor predates the floor
- **WHEN** a client reconnects with a `Last-Event-ID`, or asks for history `after` a cursor, below the retained floor
- **THEN** the service answers `CURSOR_EXPIRED` with HTTP status 410
- **AND** the client recovers by reloading history from the retained floor

#### Scenario: Cursor from the future
- **WHEN** the start cursor of a read, `after` or `Last-Event-ID`, is above the current position, or any cursor, a history `before` included, is not a plain decimal number of at most 19 digits and at most 9223372036854775807
- **THEN** the service answers `INVALID_CURSOR` with HTTP status 422

#### Scenario: History before a cursor above the position
- **WHEN** a client asks for history `before` a well-formed cursor above the current position
- **THEN** the service answers HTTP 200 with the newest page
- **AND** a `before` cursor at or below the retained floor returns an empty page

#### Scenario: Message past retention
- **WHEN** a message has passed its retention
- **THEN** history no longer returns it and the event stream carries no body for it

#### Scenario: Prune runs
- **WHEN** the prune operation runs after messages passed retention
- **THEN** it redacts their bodies, deletes old events only as a prefix and advances the retained floor only across that prefix
- **AND** it removes browser sessions past their expiry and room state that expired 30 days ago
- **AND** each batch handles at most a bounded number of items of each kind, so one run can leave some of this work for a later run

### Requirement: Overdue retention is measurable
The server metrics MUST include the gauge `agent_chat_retention_overdue_seconds` without labels. Its value MUST be the time in seconds since the oldest expiry that has passed on a message that still has a body, and `0` when there is none. The gauge MUST cover exactly the messages that the prune operation still has to redact. It MUST be absent from a scrape that could not read the database.

#### Scenario: Nothing is overdue
- **WHEN** no expired message has a body, as on a new installation or after prune removed all expired bodies
- **THEN** the gauge is `0`, also while redacted messages remain

#### Scenario: Prune ends at its limit
- **WHEN** a prune run ends at its batch limit and expired bodies are left
- **THEN** the gauge stays above `0` and shows the oldest expiry that is left

### Requirement: History reads backwards in pages that never repeat
A history read with `before` MUST return the newest retained messages below that cursor, at most `limit` (1 to 100), in commit order. `next_cursor` MUST be the cursor of the oldest message on the page, or the current position when the page is empty, and `has_more` MUST be true only while an older message that matches the filters remains. Paging with `before` set to `next_cursor` MUST NOT repeat a message. The service MUST refuse `before` together with `after` with `INVALID_REQUEST`.

#### Scenario: Newest page, then older pages
- **WHEN** a client reads history with `before` 9223372036854775807 and a `limit` smaller than the number of retained messages
- **THEN** the page holds the newest messages in commit order and `has_more` is true
- **AND** a read with `before` set to its `next_cursor` returns the messages just below that page, in commit order, with none repeated

#### Scenario: Oldest page
- **WHEN** a backward page holds the oldest retained message that matches
- **THEN** `has_more` is false and `next_cursor` is the cursor of the oldest message on the page, not the current position
- **AND** a read with `before` set to that `next_cursor` returns an empty page, so a client that stops on `has_more` never re-reads the newest page

#### Scenario: Nothing below the cursor
- **WHEN** a backward read finds no message below its cursor, for example because `before` is at or below the retained floor
- **THEN** the page is empty, `has_more` is false and `next_cursor` is the current position
- **AND** a client has to stop on `has_more` and must not continue from that `next_cursor`

#### Scenario: Filters apply to a backward read
- **WHEN** a backward read names a thread with `thread_id` and a `limit` smaller than the number of messages in that thread
- **THEN** the page holds only messages of that thread, and `has_more` is true while an older message of that thread remains

#### Scenario: After and before together
- **WHEN** a read gives both `after` and `before`, each a valid cursor
- **THEN** the service answers `INVALID_REQUEST` with HTTP status 422

### Requirement: MCP history pages stay compact and size-bounded
The MCP `history` tool MUST default to `limit` 20 and return compact rows by default, with `receipts` (`include_receipts`) and full sender fields (`full_sender`) on request. Multi-message pages MUST stay within 24,000 UTF-8 JSON bytes (keeping at least one message intact), setting `has_more` and `size_limited` true and advancing `next_cursor` without repeats or skips. The HTTP route MUST keep default limit 100 and its full row shape.

#### Scenario: Default MCP history page
- **WHEN** an MCP client calls `history` without `limit`, `include_receipts` or `full_sender`
- **THEN** the tool requests `limit=20` from the HTTP route
- **AND** each row omits `receipts`, `room_id`, null optional fields, `sender.principal_id` and `sender.native_session_id`

#### Scenario: Receipts and full sender on request
- **WHEN** an MCP client calls `history` with `include_receipts` true and `full_sender` true
- **THEN** each row includes `receipts` and the full `sender` object

#### Scenario: Paging across the size bound in both directions
- **WHEN** a room holds messages whose combined serialized size exceeds 24,000 UTF-8 JSON bytes
- **THEN** reading forward from the start with `after` set to each `next_cursor` and reading backward from `latest` with `before` set to each `next_cursor` each set `size_limited` true on shortened pages
- **AND** every retained message appears exactly once in commit order with none skipped or repeated

#### Scenario: Single oversized message
- **WHEN** one message alone exceeds 24,000 UTF-8 JSON bytes
- **THEN** the tool returns that message intact on a one-message page so paging always advances

### Requirement: One read lists what still waits for an answer
The service MUST offer a read of the retained messages of a room that still wait for an answer, oldest first, with the access rules, refusals and retention of a history read. It MUST list a `decision_needed` or `blocked_on` message until an operator writes later in its thread, and a `question` or `consultation` while a recipient other than its sender has neither acknowledged it nor replied to it. It MUST NOT list a message of a resolved thread.

#### Scenario: Decision answered by an operator
- **WHEN** an operator writes in the thread of a listed decision or blocker
- **THEN** the next read does not list it
- **AND** a message of an agent session in that thread does not remove it

#### Scenario: Sender is also a recipient
- **WHEN** a session names itself and another session as recipients of a question, and the other session answers
- **THEN** the next read does not list the question
- **AND** a question that names only its sender is never listed

#### Scenario: Thread resolved and reopened
- **WHEN** a thread with an open item is resolved
- **THEN** the next read does not list the item, and lists it again after the thread is reopened

#### Scenario: Pages
- **WHEN** a client reads with `after` set to each `next_cursor` until that is null
- **THEN** it reads each open item once, in commit order, at most `limit` (1 to 100) on a page

#### Scenario: Questions of the calling session
- **WHEN** an agent session reads with `waiting_for` set to `me` or `others`
- **THEN** the page holds only questions and consultations that this session has not answered, or only those that it asked and that have an open recipient
- **AND** an operator or a viewer that gives `waiting_for` gets `SESSION_FORBIDDEN`

### Requirement: An attention item is an excerpt with its open recipients
An item of that read MUST hold an excerpt of at most 240 characters in place of the body and, for a question or consultation, the recipients other than its sender that did not answer, each with whether it has a live lease. A recipient that is not a member of the room, or whose principal is revoked or no longer granted the room, MUST be reported without a live lease. The read MUST store nothing and MUST wake no session.

#### Scenario: Question partly answered
- **WHEN** one of two recipients of a question acknowledges it or replies to it
- **THEN** the item names only the other recipient, and it leaves the list when that recipient answers

#### Scenario: Long body
- **WHEN** the body of an item is longer than 240 characters
- **THEN** the excerpt ends with an ellipsis and has 240 characters

### Requirement: Delivery evidence is explicit
The service MUST record stored, handed, acknowledged and replied as separate states of each recipient entry. It MUST NOT infer acknowledgement from presence or a transport write, MUST keep unconfirmed delivery visible as uncertain, and MUST NOT let an acknowledgement wake any session.

#### Scenario: Handed without acknowledgement
- **WHEN** an adapter settles a delivery attempt as handed and the recipient has not acknowledged
- **THEN** the entry shows handed and not acknowledged

#### Scenario: Ambiguous transport
- **WHEN** an adapter settles an attempt as uncertain, or a reservation lapses without a result
- **THEN** the entry shows the uncertainty reason `transport_ambiguous` or `claim_expired` and is not shown as handed

#### Scenario: Acknowledgement repeated
- **WHEN** the addressed live instance repeats an acknowledgement after a lost response
- **THEN** the service returns the original acknowledgement time and appends no event

#### Scenario: Reply without a separate acknowledgement
- **WHEN** an addressed session publishes a reply to a message
- **THEN** the reply and the first reply reference commit in one transaction
- **AND** acknowledgement stays a separate state

#### Scenario: Acknowledgement by a member that was not addressed
- **WHEN** a session that can read the room but is not a recipient acknowledges a message
- **THEN** the service refuses with `SESSION_FORBIDDEN` and records nothing

### Requirement: Only question, consultation and reply are delivered, and only when enabled
The service MUST offer a message for delivery only when its kind is `question`, `consultation` or `reply`, and only when delivery is enabled by configuration. While delivery is disabled, which is the default, the pending view and the claim operation MUST be refused with `DELIVERY_DISABLED` (HTTP 403). The result of an attempt admitted earlier MUST still be accepted, and acknowledgements and sender receipts MUST NOT depend on the setting.

#### Scenario: Ordinary message and status
- **WHEN** a message of kind `message`, `status` or a coordination kind is addressed to a session, delivery is enabled, and that session is not blocked and has no attempt in flight
- **THEN** the pending view never lists it and a claim for it is refused with `DELIVERY_INELIGIBLE`
- **AND** a session that is blocked, or has an attempt in flight, is refused with `DELIVERY_BLOCKED` or `DELIVERY_IN_FLIGHT` before the eligibility check
- **AND** while delivery is disabled the claim is refused with `DELIVERY_DISABLED` first

#### Scenario: Delivery disabled
- **WHEN** an adapter asks for the pending view or a claim while delivery is disabled
- **THEN** the service refuses with `DELIVERY_DISABLED`

#### Scenario: Result after delivery is disabled
- **WHEN** an adapter reports the result of an attempt that was admitted before delivery was disabled
- **THEN** the service records the result

#### Scenario: Acknowledgement and receipts while delivery is disabled
- **WHEN** an addressed instance acknowledges a message, or a sender's instance reads its receipts, while delivery is disabled
- **THEN** the service answers as it does when delivery is enabled

### Requirement: Undelivered messages expire after 24 hours
The service MUST leave a recipient entry stored more than 24 hours ago, with no handed, acknowledged or reply evidence, out of the pending view and, while delivery is enabled, MUST refuse its claim with `DELIVERY_INELIGIBLE`, unless an earlier refusal such as `DELIVERY_BLOCKED` applies. It MUST NOT wake a session or charge wake budget for it.

#### Scenario: Resumed session with an old pending message
- **WHEN** delivery is enabled and a session comes back and holds a pending message that was stored over 24 hours earlier
- **THEN** the pending view omits it and no wake occurs
- **AND** once the entry is settled, the message remains in history with the uncertainty reason `expired_undelivered`

#### Scenario: Claim for an expired message
- **WHEN** delivery is enabled and an adapter makes a first claim for a retained message with a body stored more than 24 hours ago, from a session that is not blocked and has no attempt in flight
- **THEN** the claim is refused with `DELIVERY_INELIGIBLE` and creates no attempt
- **AND** the refusal does not roll back the expiry sweeps of that claim, so the entry is settled `expired_undelivered` if it is among the entries those sweeps take
- **AND** a blocked session, or one with an attempt in flight, receives `DELIVERY_BLOCKED` or `DELIVERY_IN_FLIGHT` instead
- **AND** a message with earlier attempts is refused with `DELIVERY_INELIGIBLE` like a first claim unless a guard on those attempts refuses the claim before the eligibility check
- **AND** an eligible entry without an open attempt is settled when a sweep reaches it

#### Scenario: A recipient claims a message after retention expires
- **WHEN** a live recipient claims a message whose retention has expired and whose row still exists
- **THEN** the claim is refused with `MESSAGE_EXPIRED` and the expiry sweep skips the message

### Requirement: A batch is offered again until three of its attempts count
A member MUST be offered again, and admitted for claim, only after its last attempt ended `failed` or `deferred` and while fewer than three of its attempts count. An attempt MUST count unless it ended `deferred` with reason `busy`, `plan`, `stopped` or `muted`. An attempt that does not count MUST NOT reset the count.

#### Scenario: The session was not ready
- **WHEN** a batch is deferred three times with reason `busy`, `plan`, `stopped` or `muted` and the delay after the last attempt is over
- **THEN** the pending view offers it again and a claim is admitted as attempt 4
- **AND** its receipts show `attempt` 4

#### Scenario: Counted and uncounted attempts mixed
- **WHEN** a batch ends `failed`, `deferred` `busy`, `failed`, `deferred` `busy` and `failed` in turn
- **THEN** it is offered again after each of the first four and is exhausted after the fifth

#### Scenario: Upgrade with batches that deferrals exhausted
- **WHEN** a database holds a batch, younger than 24 hours, that three `busy` deferrals exhausted before this rule, and the operator migrates
- **THEN** the batch is offered again once the delay after its last attempt is over

### Requirement: Retry eligibility and ordinals are tracked per batch member
The service MUST evaluate retry eligibility, counted-attempt exhaustion, backoff, and terminal closure per batch member against attempts that included that member (`delivery_attempts.message_ids`), while keeping attempt ordinals monotonic across the batch. The ordinal of an attempt MUST be its running number in the batch, so it can exceed three.

#### Scenario: Partially ineligible retry batch
- **WHEN** some members of a deferred or failed batch become ineligible (acknowledged, replied, handed, uncertain, past 24 hours, redacted, consultation limit reached, or room access removed) while other members remain eligible
- **THEN** the pending view and the pending gauge offer and count only the remaining eligible subset
- **AND** claiming that exact remaining eligible subset is admitted as the next attempt ordinal, recording per-attempt `message_ids` while keeping `delivery_batches.message_ids` and `recipients.delivery_batch_id` immutable so earlier attempt history on omitted siblings and idempotent replay for both earlier and later attempts are preserved
- **AND** when that narrowed attempt settles (`handed`, `uncertain`) or exhausts (`delivery_exhausted`) its claimed subset, any omitted sibling whose temporary ineligibility later clears (for example after an operator resets its thread's consultation counter) remains deliverable in the pending view, the pending gauge, and `claim` as the next batch ordinal, and each member settles `delivery_exhausted` when its own counted attempts reach three
- **AND** claiming a subset that omits any still-eligible, claimable sibling is refused with `DELIVERY_BATCH_CONFLICT`

### Requirement: Three counted attempts settle eligible members as exhausted
When a `failed` or `deferred` result brings a member of that attempt to three counted attempts, the service MUST immediately settle that member, if retained, younger than 24 hours and still without handed, acknowledged, reply or uncertainty evidence, with uncertainty reason `delivery_exhausted` and a receipt event; members already past 24 hours MUST remain unsettled for `expired_undelivered`.

#### Scenario: Three counted attempts
- **WHEN** three attempts of a batch ended `failed`, or `deferred` with reason `offline`, `unknown` or `stale_binding`
- **THEN** the pending view and the pending gauge leave the batch out
- **AND** a claim is refused with `DELIVERY_EXHAUSTED` unless an earlier refusal such as `DELIVERY_BLOCKED` applies

#### Scenario: Entry past the age limit
- **WHEN** every entry of a batch with fewer than three counted attempts was stored more than 24 hours ago
- **THEN** the pending view leaves the batch out and a claim is refused with `DELIVERY_INELIGIBLE` (and settles eligible old rows as `expired_undelivered`)

### Requirement: The delay before the next attempt grows to 15 minutes
The service MUST offer a batch again, and admit its claim, only once the delay after its last attempt is over. The delay MUST be 1, 5, 30, 120 and 300 seconds after attempt 1, 2, 3, 4 and 5, and 900 seconds after every later attempt, whether the attempts count or not. The pending view, the claim and the pending gauge MUST apply one definition of the delay and of the attempts that count.

#### Scenario: Claim inside the delay
- **WHEN** an adapter claims a batch with fewer than three counted attempts before the delay after its last attempt is over
- **THEN** the claim is refused with `DELIVERY_BACKOFF` unless an earlier refusal applies
- **AND** the pending view and the pending gauge leave the batch out

#### Scenario: A batch that is always deferred
- **WHEN** one batch that is not from a direct thread is deferred with reason `busy` each time, as soon as it is offered, for an hour
- **THEN** it uses 9 of the 20 wake admissions that the session has in that hour for threads other than direct ones, and a second such batch 9 more
- **AND** a new message of such a thread is still offered while one of the 20 is left
- **AND** the wake admissions for direct threads are not used

### Requirement: Expired questions, consultations and replies are settled
The service MUST settle an eligible recipient entry of a retained `question`, `consultation` or `reply` whose body is present and that was stored more than 24 hours ago, has no handed, acknowledged or reply evidence and has no uncertainty reason yet, with uncertainty reason `expired_undelivered` and a receipt event. It MUST NOT settle an entry of another kind, and MUST NOT replace an existing uncertainty reason such as `transport_ambiguous`.

#### Scenario: Settlement is not clock-driven
- **WHEN** a claim made while delivery is enabled, or a result call, runs for the session
- **THEN** the oldest retained `question`, `consultation` and `reply` entries of that session with a body, past 24 hours, that have no evidence, no uncertainty reason and no open attempt are settled `expired_undelivered`, up to 100 entries per sweep
- **AND** a call runs up to two sweeps. A refusal handled before the normal sweep runs only the refusal-path sweep. A refusal handled after the normal sweep runs both, except a claim refused at its deadline, which runs only the normal sweep
- **AND** a refusal-path sweep that cannot get a lock in time rolls back alone: the call keeps the normal sweep's work and answers with its refusal
- **AND** later sweeps continue with the oldest remaining eligible entries
- **AND** an entry covered by an open attempt is not settled

#### Scenario: Prune settles across sessions
- **WHEN** the prune operation runs
- **THEN** it settles such entries of every session, with no session scope, in bounded batches
- **AND** one run can leave some of them for a later run
- **AND** an entry covered by an open attempt is not settled

#### Scenario: Entries that are never settled
- **WHEN** an addressed `message` entry, or an entry already marked `transport_ambiguous`, is older than 24 hours
- **THEN** settlement leaves it unchanged

### Requirement: Sender receipts do not wake
The service MUST record a sender receipt, at most once per message, recipient and state, when an eligible message reaches `handed` or `acked`. Recording it MUST NOT itself wake a session, append a replay event or charge wake budget; the acknowledgement or handoff that causes it appends its own `receipt` event as usual. Receipts MUST have the states `handed` and `acked` only: answering a message creates no receipt, because the reply message is that signal.

#### Scenario: Recipient acknowledges a question
- **WHEN** an addressed session acknowledges a question that another session sent
- **THEN** the sender's live instance can read one `acked` receipt
- **AND** the only event appended is the acknowledgement's own `receipt` event, with no extra event for the sender receipt
- **AND** no wake occurs and no wake budget is charged

#### Scenario: Acknowledgement repeated
- **WHEN** the recipient repeats the acknowledgement
- **THEN** no second receipt exists

#### Scenario: Reply to a message that carries receipts
- **WHEN** a recipient replies to a message whose sender asked for receipts
- **THEN** the reply is an ordinary message
- **AND** no receipt for the original message exists in any state other than `handed` and `acked`

#### Scenario: Reading is not delivering
- **WHEN** the sender's instance reads its receipts, which returns at most 50 undelivered receipts oldest first
- **THEN** the read marks nothing delivered
- **AND** ids that the instance later reports as delivered are marked once, and ids that are not its own are ignored without disclosure

#### Scenario: A stalled read or receipts mark does not delay an instance of another session
- **WHEN** an instance's read (`pending`, `status`, `history`, `events`, or receipts feed) or receipts mark waits on a row lock, and no clock-holding write of the same session (`send`, `rejoin`, `mute`, `end`, `claim`, `result`, or `ack`) waits for that transaction
- **THEN** an event write by an instance of another session, such as the settlement of its delivery attempt, completes without waiting for that transaction
- **AND** the write is recorded while the stalled transaction is still open
- **AND** concurrent reads of the same instance share its instance row lock instead of blocking one another

### Requirement: The feed route reports the mute flag of its session
`GET /v1/instance/receipts/feed` MUST answer the sender's undelivered receipts with the `muted` flag of the sender's own session, always present and read in the same transaction as the rows, so that a reader needs no separate `status` request for it. `GET /v1/instance/receipts` MUST keep its released answer, which has no `muted`.

#### Scenario: The feed route reports the mute flag
- **WHEN** the sender's instance reads the feed route before its session is muted, and again after
- **THEN** the first answer carries `muted` as `false` and the second as `true`, whether or not the answer has rows
- **AND** the answer needs no `status` request for the flag

#### Scenario: The released route keeps its answer
- **WHEN** the sender's instance reads `GET /v1/instance/receipts`, muted or not
- **THEN** the answer has exactly the keys `instance_id`, `session_id` and `receipts`, and the same rows as the feed route

### Requirement: The mark that goes with the feed has its own route
`POST /v1/instance/receipts/feed/delivered` MUST mark receipts delivered as `POST /v1/instance/receipts/delivered` does, with the same body, owner scope and answer, and the released route MUST keep its answer. The worker MUST read at the feed route and mark at this route, never at a released route, which takes the event clock on a server of an earlier release. That server lacks both new routes and answers NOT_FOUND from its router, so a mark kept across a rollback takes no clock.

#### Scenario: The mark route of the feed marks
- **WHEN** the sender's instance posts receipt ids to the mark route of the feed, and posts them again
- **THEN** each answer lists the ids as `delivered`, and ids that are not the instance's own are ignored without disclosure

#### Scenario: The released mark route keeps its answer
- **WHEN** the sender's instance marks a receipt at `POST /v1/instance/receipts/delivered`
- **THEN** the receipt is marked and the answer has the shape it always had

#### Scenario: A mark kept across a rollback of the server
- **WHEN** a mark is refused, the server is rolled back to a release before the feed, and the worker retries the mark with no new feed read
- **THEN** the worker's request goes to the mark route of the feed and is answered with `NOT_FOUND`
- **AND** the worker sends no request to a released receipts route or to `status`

### Requirement: Receipt policy follows the message kind
The service MUST create sender receipts by default for `question` and `consultation`. For `message` and `reply` it MUST create them only when the sender set `receipts` to true. It MUST NOT create them for `status`, the coordination kinds, room state or a message published without a session.

#### Scenario: Plain message without opt-in
- **WHEN** the recipient acknowledges a `message` that was published without `receipts`
- **THEN** the sender gets no receipt

#### Scenario: Plain message with opt-in
- **WHEN** the recipient acknowledges a `message` published with `receipts` true
- **THEN** exactly one `acked` receipt is created

#### Scenario: Excluded kind with opt-in
- **WHEN** the recipient acknowledges a `status` message published with `receipts` true
- **THEN** the sender gets no receipt

#### Scenario: Operator sender
- **WHEN** an operator publishes a question from the browser and the recipient acknowledges it
- **THEN** no receipt is recorded for it

### Requirement: Failures use one stable envelope and echo no content
The service MUST answer every refusal made before a response starts with `{"error":{"code":C,"message":C}}` where `C` is a stable code, and MUST bound each database operation with a timeout. A database failure MUST answer 503 `DATABASE_UNAVAILABLE` and an unexpected failure 500 `INTERNAL_ERROR`. Error responses MUST NOT contain message bodies, tokens or the connection string.

#### Scenario: Validation refusal
- **WHEN** a request fails schema validation
- **THEN** the service answers 422 `INVALID_REQUEST` without echoing the submitted input

#### Scenario: Database unavailable
- **WHEN** PostgreSQL cannot serve a bounded operation
- **THEN** the API answers 503 `DATABASE_UNAVAILABLE`

#### Scenario: Unexpected failure
- **WHEN** a handler raises an exception that the service did not anticipate
- **THEN** the service answers 500 `INTERNAL_ERROR` with the standard envelope, and the body names nothing
- **AND** the server logs the traceback, which is outside the fixed-field line that handled refusals use

#### Scenario: Unmapped code
- **WHEN** the service refuses with a code that has no assigned status
- **THEN** the HTTP status is 503

### Requirement: A claim records no attempt after its deadline
The service MUST take one deadline per delivery claim when the request reaches its route, before it waits for a pooled connection or connects: the configured lock limit (3 s, the client's socket step) less 0.75 s for the commit, response and transit, read without a query. A claim whose admission ends past it MUST be refused with 503 `DATABASE_UNAVAILABLE` and MUST NOT record its attempt; reconciliation and expiry done before the admission still commit. A delivery result is not bounded by it.

#### Scenario: Lock released after the deadline
- **WHEN** another transaction holds a lock that a claim waits on until after the claim's deadline
- **THEN** the claim is refused with 503 `DATABASE_UNAVAILABLE`, which can arrive after the client's 3-second step
- **AND** no delivery attempt is recorded, and the pending view offers the message again

#### Scenario: Several waits that each fit the lock limit
- **WHEN** a claim waits on several locks in turn, in separate statements or within one statement, each for less than the lock limit, and together until after the deadline
- **THEN** the claim is refused, and no delivery attempt is recorded

#### Scenario: Authentication waits on a lock
- **WHEN** another transaction holds a lock on the principals that the authentication of a claim waits on, and releases it after the claim's deadline but before the lock limit and the client's step
- **THEN** the claim is refused with 503 `DATABASE_UNAVAILABLE` and records no delivery attempt

#### Scenario: Lock released before the deadline
- **WHEN** the lock is released early enough for the claim's admission to end before the deadline
- **THEN** the service grants the claim as usual

#### Scenario: Expiry before a refused admission
- **WHEN** a claim first expires undelivered items past the age limit, and its admission then ends past the deadline
- **THEN** the claim is refused and records no attempt, and the expiry and its receipts commit
- **AND** a later claim of the same messages no longer repeats that expiry and is granted

#### Scenario: A refusal at the deadline runs no further clean-up
- **WHEN** a claim's expiry pass settles its limit of items, another transaction holds the next due item, and the admission then ends past the deadline
- **THEN** the claim is refused without another reconciliation or expiry pass, so it waits on no further lock
- **AND** the items that pass settled stay settled

#### Scenario: A claim slower than its deadline
- **WHEN** an uncontended claim's admission ends after the deadline, as a large batch on a slow database can
- **THEN** the claim is refused, and the client reads it as uncertain
- **AND** nothing is lost: no attempt is recorded, and the pending view offers the messages again

#### Scenario: A result waits past the claim deadline
- **WHEN** a delivery result waits on a lock that is released after the claim deadline and before the client's step ends
- **THEN** the service records the result and answers 200, as it did before the deadline existed

### Requirement: The claim deadline adds no round trip
Taking and checking the claim deadline MUST NOT add a round trip to the database: a claim makes as many round trips with the deadline as without it.

#### Scenario: No round trip added
- **WHEN** the same full batch claim runs with and without the deadline
- **THEN** both make the same number of round trips to the database

### Requirement: Batch claim round trips stay bounded across messages and rooms
A delivery claim MUST authorize every room of its batch in one batched grant and membership check and MUST append its receipt events in one statement, keeping one receipt event per message in message order with contiguous clock positions. For an uncontended clean first admission on an established connection, with no expired-reservation reconciliation or expiry backlog due, a full batch of 16 messages MUST make the same 28 database round trips from one room or 16 rooms.

#### Scenario: Full batch across one room or sixteen rooms
- **WHEN** live instances claim a clean first admission of a full batch of 16 messages, from one room and from 16 rooms, without contention on an established database connection, with no expired-reservation reconciliation or expiry backlog due
- **THEN** both claims make the same bounded number of database round trips: 28 in total, 26 before the 2.25 s claim deadline check
- **AND** each appends one receipt event per message in exact message order with contiguous clock positions

### Requirement: Handled refusals are logged with fixed fields only
The service MUST log a handled refusal with only its code, route, status and exception class. A refusal that follows the start of an event stream MUST also carry a `phase=stream` marker, and its status is the 200 already sent. An `INSTANCE_LIMIT` refusal MUST also carry the principal id and the limit, and no other request content.

#### Scenario: Live-instance refusal names the principal
- **WHEN** a registration is refused with `INSTANCE_LIMIT`
- **THEN** one log line holds the code, route, status and exception class, followed by `principal=<id>` and `limit=<n>`

#### Scenario: Refusal logged with fixed fields
- **WHEN** PostgreSQL cannot serve a bounded operation
- **THEN** the service records only the code, route, status and exception class

#### Scenario: Refusal after the stream started
- **WHEN** a poll of an open event stream is refused or fails on the database
- **THEN** the log line holds the code, route, status 200 and exception class, followed by the marker `phase=stream`

### Requirement: Health and readiness are distinct
The service MUST answer `/healthz` without database access and without waiting for other requests, and MUST answer `/readyz` ready only when the database is reachable, holds the `event_clock` singleton row and records in `schema_migrations` exactly migration versions 1 through the number of shipped migrations with each recorded digest matching the shipped migration or a listed legacy digest for that version. `/readyz` does not check other tables.

#### Scenario: Database down
- **WHEN** PostgreSQL cannot serve a bounded operation
- **THEN** `/readyz` answers 503 `DATABASE_UNAVAILABLE` and `/healthz` still answers `ok`

#### Scenario: Every pooled connection is busy
- **WHEN** more requests than the connection pool holds need the database at once
- **THEN** the excess requests wait up to 1 s for a connection, and a request that gets none answers 503 `DATABASE_UNAVAILABLE`
- **AND** the waiting requests delay neither `/healthz` nor the requests that hold a connection

#### Scenario: Schema mismatch
- **WHEN** the recorded migration versions are not exactly 1 through the number of shipped migrations, or any recorded digest differs from both the shipped migration and its listed legacy digests
- **THEN** `/readyz` refuses with `SCHEMA_MISMATCH`

#### Scenario: Database is not UTF-8
- **WHEN** the encoding of a migrated database is not `UTF8`
- **THEN** `/readyz` refuses with `DATABASE_ENCODING`

#### Scenario: Application tables missing
- **WHEN** the database is reachable but the `event_clock` or `schema_migrations` table does not exist, for example because no migration was ever applied
- **THEN** `/readyz` answers 503 `DATABASE_UNAVAILABLE` and `/healthz` still answers `ok`

#### Scenario: Recovery
- **WHEN** the database becomes reachable again
- **THEN** `/readyz` answers ready without a service restart

### Requirement: Health and readiness routes carry no stored content
Both `/healthz` and `/readyz` MUST be unauthenticated and MUST NOT return stored content.

#### Scenario: Unauthenticated probe
- **WHEN** a caller probes `/healthz` or `/readyz` without credentials
- **THEN** the service answers without requiring authentication and returns no stored content

### Requirement: Migrations are ordered, append-only and verified
The service MUST apply migrations only through an explicit migrate operation, in order, appending after the applied prefix, and MUST record a SHA-256 digest of each applied migration. The migrate operation MUST refuse with `SCHEMA_MISMATCH` when a recorded digest differs from the shipped migration of the same version, except for the reviewed legacy digests it lists, or when more migrations are recorded than shipped.

#### Scenario: Check mode
- **WHEN** an operator runs migrate in check mode
- **THEN** no DDL runs and the output lists the pending migrations with their digests, plus a digest of the pending set while any is pending

#### Scenario: Reviewed apply no longer matches
- **WHEN** an operator applies with a reviewed digest and the pending set no longer matches it
- **THEN** the service refuses with `REVIEW_MISMATCH` and applies nothing

#### Scenario: Recorded digest differs
- **WHEN** an operator runs migrate and a recorded digest differs from the shipped migration of its version and is not a listed legacy digest
- **THEN** the service refuses with `SCHEMA_MISMATCH` and applies nothing

#### Scenario: Database is not UTF-8
- **WHEN** an operator runs migrate, with or without check mode, and the encoding of the database is not `UTF8`
- **THEN** the operation refuses with `DATABASE_ENCODING`, names the encoding and applies nothing

#### Scenario: Legacy digest accepted
- **WHEN** an operator runs migrate and a recorded digest is one of the reviewed legacy digests for its version
- **THEN** the service accepts it, applies any pending migrations and does not rewrite the recorded digest

#### Scenario: Serving never migrates
- **WHEN** the service starts against a database that has some but not all shipped migrations applied
- **THEN** it runs no DDL
- **AND** `/readyz` refuses with `SCHEMA_MISMATCH` until the operator migrates

### Requirement: An apply has its own time limits
A migrate operation that applies MUST use its own statement limit of 10 minutes and the lock limit of a request, and MUST report a reached limit as `MIGRATE_TIMEOUT`.

#### Scenario: Apply reaches a time limit
- **WHEN** a statement or a lock wait of an apply reaches its limit
- **THEN** the operation fails with `MIGRATE_TIMEOUT` and applies nothing

### Requirement: The bearer API contract is a static document
The service MUST provide registration, instance end, participants, cursor history, publication, replies, acknowledgements and the event stream over bearer-authenticated API v1. It MUST NOT serve live interactive documentation. The generated static contract MUST describe only bearer operations and MUST exclude browser routes and assets.

#### Scenario: Live documentation is off
- **WHEN** a caller requests `/docs`, `/redoc` or `/openapi.json` from the running service
- **THEN** the service answers HTTP 404 `NOT_FOUND` and does not serve a document

#### Scenario: Contract scope
- **WHEN** the static contract is generated
- **THEN** every operation in it uses the bearer scheme
- **AND** it contains no browser sign-in route and no UI asset

### Requirement: The service is inert until enabled
The service MUST NOT start a listener or build an application unless the `enabled` setting is true, which is not the default. The disabled state MUST be explicit and MUST NOT fail the invoking process.

#### Scenario: Serve while disabled
- **WHEN** an operator runs serve with `enabled` false
- **THEN** the command writes the line `sessionyard-admin: DISABLED` to standard error, writes nothing to standard output and exits with status 0 without starting a listener
- **AND** when standard error is a service manager's journal stream, the line carries the priority prefix `<6>`

#### Scenario: Application factory while disabled
- **WHEN** code builds the application with `enabled` false
- **THEN** it is refused with `INTEGRATION_DISABLED`
