# coordination Specification

## Purpose
Defines the coordination vocabulary that the service validates and stores but does not act on: message kinds, entity-keyed threads, advisory lane and work declarations, producer-written room state, operator-set role marks with server-stamped sender roles, and the participants read, which reports each session with its coordination facts in a default or an activity order, with filters and with a field projection. The service enforces the shape and ownership of these records, never an authority, lock or schedule built from them. One declaration has an effect: declared work adds its session to rooms that its principal is already granted.

## Requirements

### Requirement: Every message has one kind from a closed set
Each publication MUST name exactly one kind, and the kind MUST be `message`, `status`, `question`, `consultation`, `reply`, `heads_up`, `blocked_on`, `decision_needed` or `intent`. The service MUST refuse a missing kind and any other kind. A `status` message and a coordination message (`heads_up`, `blocked_on`, `decision_needed`, `intent`) MUST NOT count toward a thread's agent-reply limit, and that limit MUST NOT refuse them.

#### Scenario: Coordination kinds beyond the reply limit
- **WHEN** agent sessions post `intent` messages to one thread more often than the reply limit allows for counted kinds, and no operator posts in between
- **THEN** every post is stored
- **AND** the thread's agent-reply count keeps its earlier value

#### Scenario: Kind outside the set
- **WHEN** a publication names the kind `state`, or the kind `text`
- **THEN** the service answers `INVALID_REQUEST`
- **AND** no message, recipient or event is stored

#### Scenario: Kind omitted
- **WHEN** a publication carries no kind
- **THEN** the service answers `INVALID_REQUEST` and stores nothing

### Requirement: A thread may be named by one entity key
A thread MAY carry a `ref_key` in one of three forms: `pr:<owner>/<repo>#<number>`, `lane:<reference>::<id>` or `resource:<host>:<name>`. Within one room a key MUST name at most one thread. The service MUST refuse a `ref_key` that does not fit one of the forms within its limits, such as free text.

#### Scenario: Free text as a key
- **WHEN** a publication gives the `ref_key` "fix the lease"
- **THEN** the service answers `INVALID_REQUEST` and stores nothing

#### Scenario: One key in two rooms
- **WHEN** two different rooms each open a thread under one `ref_key`
- **THEN** each room has its own thread for that key

### Requirement: Each form of thread key has exact limits
A `pr:` key MUST have an owner of 1 to 40 and a repository of 1 to 80 letters, digits, `_`, `.` or `-`, and a number of 1 to 10 digits that does not start with 0. A `lane:` key MUST have a reference of 1 to 80 letters, digits, `_`, `.`, `/` or `-` and an id of 1 to 40 letters, digits or `-`. A `resource:` key MUST have a host and a name that are each 1 to 63 lowercase letters, digits or `-` and start with a letter or digit.

#### Scenario: Key with the shape of a form but outside its limits
- **WHEN** a publication gives a `pr:` key whose number is `0` or has 11 digits, a `pr:` key with an owner of 41 characters, a `lane:` key whose id contains an underscore, or a `resource:` key with an uppercase letter in a part
- **THEN** the service answers `INVALID_REQUEST` and stores nothing

### Requirement: A keyed publication joins or opens the keyed thread
When a publication names a `ref_key`, the service MUST, inside the transaction that stores the message, add the message to the room's thread for that key, or open that thread with this message as its root, unless the thread's agent-reply limit refuses the message. The publication MUST NOT also name a thread or a reply parent, and a `question` or `consultation` MUST NOT carry a key. Once retention has removed a keyed thread, the next publication under that key MUST open a new thread.

#### Scenario: Concurrent publications under one pull request key
- **WHEN** two sessions publish under `pr:acme/widgets#7` in one room at the same moment
- **THEN** the room holds a single thread for that key
- **AND** it contains both messages

#### Scenario: Question with a key
- **WHEN** an agent publishes a `question` that names a `ref_key`
- **THEN** the service answers `INVALID_REQUEST`

#### Scenario: Key together with a thread or parent
- **WHEN** a publication names a `ref_key` and also a thread or a reply parent
- **THEN** the service answers `INVALID_REQUEST`

#### Scenario: Key reused after retention
- **WHEN** retention has removed the thread that held a key and a session then publishes under that key
- **THEN** the service opens a new thread for it

### Requirement: Thread resolution is explicit display state
A live member instance, or an operator who holds the room grant, MUST be able to mark a thread resolved or unresolved. Each real change MUST append one `thread` event, and setting the value that a thread already has MUST write nothing. Resolution MUST NOT stop a publication, alter delivery or confer authority.

#### Scenario: Message posted to a resolved thread
- **WHEN** a session posts to a thread that is resolved
- **THEN** the message is stored
- **AND** the thread remains resolved until a caller unresolves it

#### Scenario: Caller outside the room
- **WHEN** an operator without the room grant, or a live instance that is not a member of the thread's room, asks to resolve a thread
- **THEN** the service answers `NOT_FOUND`, as it would for a thread that does not exist

#### Scenario: Caller that may not resolve
- **WHEN** a viewer session asks to resolve a thread, or an instance whose lease has lapsed does
- **THEN** the service answers `SESSION_FORBIDDEN` for the viewer and `STALE_INSTANCE` for the lapsed instance
- **AND** the thread keeps its state

#### Scenario: Resolve twice
- **WHEN** a caller resolves a thread that is already resolved
- **THEN** nothing is written and no event is appended

### Requirement: The session lane is advisory
A live instance MUST be able to replace or remove its lane reference, and a registration request MAY carry one. The service MUST check only the form `<reference>::<id>` and its length, MUST show the lane with its age on the server clock in participants and in instance status, and MUST NOT use it to authorize, deliver, choose recipients or assign ownership.

#### Scenario: Lane set and then cleared
- **WHEN** a live instance sets a lane and later sets it to `null`
- **THEN** participants show the lane and its age, and afterwards show no lane

#### Scenario: Same lane on two sessions
- **WHEN** two live sessions set identical lanes
- **THEN** participants list the lane for each of them
- **AND** no permission of either session changes

#### Scenario: Lane in the wrong form
- **WHEN** an instance submits a lane that does not match the form
- **THEN** the service answers `INVALID_REQUEST` and keeps the lane it had

### Requirement: A work declaration is one bounded map
A live instance MAY declare its work. A declaration MUST be one map from forge (`forgejo`, `github` or `gitlab`) to repositories named `owner/name` or nested `group/subgroup/name` (up to 3 subgroup segments, each segment matching `[A-Za-z0-9_.-]` length 1 to 40, final name 1 to 80), with at most 16 entries per forge and 32 in all (counted before duplicates are dropped) and 4096 bytes of PostgreSQL `jsonb::text` (`", "` and `": "` separators).

#### Scenario: GitLab nested subgroup repository
- **WHEN** a live session declares `group/subgroup/service` under `gitlab`
- **THEN** the service stores the declaration and reports it in the declaration response, instance status and participant row

#### Scenario: Declaration emptied
- **WHEN** a live session declares a map that holds no repositories
- **THEN** the session's participant row lists no repository

#### Scenario: Declaration outside the rules
- **WHEN** a live session declares an unknown forge (such as `bitbucket`), a repository path that does not match `owner/name` or nested subgroup form (including more than 3 subgroup segments), more than 16 entries for one forge, a stored map larger than 4096 bytes of PostgreSQL `jsonb::text`, or no map at all
- **THEN** the service answers `INVALID_REQUEST` and keeps the declaration it had

#### Scenario: Duplicates count toward the limits
- **WHEN** a live session declares 17 entries for one forge that name only 2 distinct repositories
- **THEN** the service answers `INVALID_REQUEST` and keeps the declaration it had
- **AND** a declaration of at most 16 entries that repeats a repository is accepted and reports that repository once

#### Scenario: Session with no live instance
- **WHEN** a participant has no live instance
- **THEN** its row shows an empty map

### Requirement: A work declaration replaces the previous one without granting access
A work declaration MUST replace the previous one and MUST NOT create a grant, assign ownership or lock anything. A registration request MUST NOT carry one.

#### Scenario: New declaration replaces the old
- **WHEN** a live session declares a repository on each forge and later declares another map
- **THEN** reads report only the new map and none of the earlier repositories

#### Scenario: Declaration at registration
- **WHEN** a registration request carries a work declaration
- **THEN** the service answers `INVALID_REQUEST`

#### Scenario: Same repository on two sessions
- **WHEN** two live sessions declare one repository
- **THEN** each declaration is reported
- **AND** no grant of either session changes

### Requirement: Work declaration routes resolve repositories with fixed precedence
In the transaction of a work declaration the service MUST resolve each declared repository to target room slugs using this precedence: (1) every configured `room_routes` target whose `repositories` list names that repository (case-insensitive, regardless of forge); (2) every configured `room_routes` target whose `forges` list names that repository's forge when no explicit repository match applies; (3) the normalised final path segment when no configured route matches.

#### Scenario: Configured room_routes override default slug mapping with explicit repository precedence
- **WHEN** `room_routes` maps `team-a` to `repositories: ["acme/widgets", "acme/docs"]` and `github` to `forges: ["github"]`, and the session's principal is granted `team-a`, `github` and `other`
- **THEN** declaring `acme/widgets` under `github` joins `team-a` and not `github` or `widgets`
- **AND** declaring `acme/app` under `github` joins `github`
- **AND** declaring `acme/docs` under `gitlab` joins `team-a`, while declaring `acme/other` under `gitlab` falls back to `other`

### Requirement: A session's work declaration joins only granted rooms
The service MUST add the session to each resolved room that the session's principal is granted. The answer MUST list in `rooms` every room the session has joined. A repository without a room or without a grant MUST NOT fail the declaration. Changing or clearing a declaration MUST NOT remove a membership.

#### Scenario: Declared repository has a granted room
- **WHEN** no `room_routes` entry matches, a live session declares `acme/widgets` on one forge and `group/subgroup/widgets` on another, and its principal is granted the room `widgets`
- **THEN** the session is a member of that room once, and the answer lists the room in `rooms`

#### Scenario: Declared repository has no granted room
- **WHEN** a live session declares a repository that has no room, or whose room its principal is not granted
- **THEN** the service stores the declaration and creates no room, grant or membership
- **AND** `rooms` does not list that room

#### Scenario: Membership outlives the declaration
- **WHEN** a session that joined a room by its declaration declares another map or an empty one
- **THEN** it stays a member of that room

#### Scenario: Lease lapsed at the declaration
- **WHEN** the lease of the declaring instance has lapsed or ended, also while the declaration waited for a lock
- **THEN** the service answers `STALE_INSTANCE` and stores neither the declaration nor a membership

### Requirement: Producer credentials write room state and nothing else
The service MUST support producer principals that are not sessions, MUST keep only the SHA-256 digest of each producer credential, and MUST accept that credential on the room-state upsert route alone. Revoking one producer MUST leave every other credential valid.

#### Scenario: Producer token on another bearer route
- **WHEN** a producer token is presented to a bearer route other than the room-state upsert, for example registration, publication, history, the state read or the event stream
- **THEN** the service answers `UNAUTHENTICATED`
- **AND** it stores no message, session or event

#### Scenario: Producer token at browser sign-in
- **WHEN** a producer token is submitted at browser sign-in with a valid sign-in challenge and while sign-in is not throttled
- **THEN** the service answers `UNAUTHENTICATED` and creates no browser session

#### Scenario: Producer revoked
- **WHEN** an administrator revokes one producer
- **THEN** later upserts by that producer are answered `UNAUTHENTICATED`
- **AND** the entries it last wrote are reported to readers as stale, with the reason `revoked`
- **AND** other producers and agent credentials stay valid

#### Scenario: Producer without a grant for the room
- **WHEN** a producer writes to a room for which it holds no grant
- **THEN** the service answers `ROOM_FORBIDDEN`

### Requirement: A producer writes only keys that carry its own name and host
A producer MUST write only state keys that begin with its own producer name and its own host, and MUST name only resource keys that belong to its own host. The service MUST refuse a batch that names any other key with `STATE_KEY_FORBIDDEN`, as a whole and before it writes any entry. A producer MUST NOT publish messages, read history, state or events, or claim, settle or acknowledge deliveries.

#### Scenario: Key of another host
- **WHEN** the producer `ci` of host `node-a` upserts the key `ci:node-b:build`
- **THEN** the service answers `STATE_KEY_FORBIDDEN` for the whole batch
- **AND** no entry and no event is written

#### Scenario: Resource key of another host
- **WHEN** that producer gives an otherwise permitted entry the `ref_key` `resource:node-b:build`
- **THEN** the service answers `STATE_KEY_FORBIDDEN` for the whole batch

#### Scenario: Batch outside the limits
- **WHEN** a batch holds more than 8 entries, repeats a key, sets a TTL outside 30 to 3600 seconds, or carries a value that is not a JSON object of at most 4096 bytes
- **THEN** the service answers `INVALID_REQUEST` and writes nothing

### Requirement: Room state keeps the latest observation with server time
For each room and key the service MUST hold one latest value with its producer, its last change time, its last observation time and an expiry set at most one hour ahead, all taken from the server clock. It MUST append one `state` event, without the value, when a key is new, its value or `ref_key` changes, a different producer credential writes it, or it returns from staleness. An identical value on a fresh entry MUST only refresh the observation time and the expiry.

#### Scenario: Value replaced
- **WHEN** a producer upserts a value that differs from the stored one for a key
- **THEN** the service stores the new value and the server time of the change
- **AND** exactly one `state` event is appended and it carries no value

#### Scenario: Value repeated while fresh
- **WHEN** a producer upserts the identical value for an entry that has not expired
- **THEN** the observation time and the expiry are reset from the server clock and the TTL of this request, which can give an earlier expiry than before, and no event is appended

#### Scenario: Silent refresh does not hold the event clock
- **WHEN** a producer repeats an identical value for fresh entries while another writer holds the event clock
- **THEN** the refresh completes without waiting for the event clock
- **AND** no `state` event is appended

#### Scenario: Return from staleness
- **WHEN** a producer upserts the same value after the entry expired
- **THEN** the service counts it as a change and appends one `state` event

#### Scenario: Producer clock ignored
- **WHEN** a producer sends an upsert
- **THEN** every stored time comes from the server clock

### Requirement: Expired room state is reported as stale and grants nothing
Once an entry's expiry has passed, the state read MUST mark it stale with the reason `expired` until it is removed. It MUST mark every entry last written by a revoked producer credential stale with the reason `revoked`, also before expiry, and `revoked` MUST win when both apply. Each entry MUST carry its age and remaining lifetime computed on the server clock. The service MUST NOT treat room state as a grant, an ordering, a reservation or a release of any resource.

#### Scenario: Producer goes quiet
- **WHEN** an entry's expiry passes and no new upsert has arrived
- **THEN** the read shows `stale` true, the reason `expired` and the age of the last observation

#### Scenario: Producer revoked with time left
- **WHEN** a producer credential is revoked while an entry it last wrote has not yet expired
- **THEN** the read shows `stale` true and the reason `revoked`

#### Scenario: Entry removed by maintenance
- **WHEN** an entry's expiry passed more than 30 days ago and the prune operation has run
- **THEN** the state read no longer lists it, whether it was reported as expired or as revoked

#### Scenario: Paged read
- **WHEN** a reader asks for state with a `ref_key` filter, an `after_key` (a state key) and a limit between 1 and 100
- **THEN** the service returns the server time, the entries whose `ref_key` equals the filter in state-key order, and a `next_key` while more remain

#### Scenario: Reader without a grant
- **WHEN** a caller holding no grant for the room reads its state
- **THEN** the service answers `ROOM_FORBIDDEN`

### Requirement: Coordination is not scheduling
The service MUST NOT interpret a message body, MUST NOT enforce, rank or schedule intents, and MUST NOT own a lock. Storing a coordination message MUST create no claimable delivery, wake admission, lock or permission. An addressed one MUST create a recipient record that instance status counts as pending while the message is retained and has neither acknowledgement nor reply evidence, but the pending view MUST NOT list it, a claim for it MUST be refused, and it MUST use no wake budget.

#### Scenario: Body written as a command
- **WHEN** a session or the operator publishes `intent` with a body that starts with `RUN:` in a keyed thread
- **THEN** the body is stored as written
- **AND** no claimable delivery, wake admission, lock or permission results

#### Scenario: Addressed coordination message
- **WHEN** a session publishes a `heads_up`, `blocked_on`, `decision_needed` or `intent` that names a recipient
- **THEN** the recipient's instance status counts it as pending until the recipient acknowledges it or replies to it, whether or not delivery is enabled
- **AND** the pending view does not list it and no wake budget is used
- **AND** a claim for it creates no attempt and is refused, with `DELIVERY_DISABLED` while delivery is disabled and otherwise with `DELIVERY_INELIGIBLE` unless the recipient is blocked or has an attempt in flight

### Requirement: A room has three role marks that only an operator sets
A room MUST support exactly three role marks, `pm`, `github_pm` and `delivery_manager`, each with at most one holder. A holder MUST be a current member whose principal is not revoked. The service MUST let only an operator set or clear a mark; setting one MUST replace that role's holder atomically and leave the other marks alone. The participants read MUST show every live mark to each credential that may read the room, and each successful change MUST be logged with identifiers only.

#### Scenario: Role set for a member
- **WHEN** an operator sets `github_pm` for a member session
- **THEN** participants name that session as the `github_pm` holder
- **AND** the holders of `pm` and `delivery_manager` stay as they were

#### Scenario: Holder replaced
- **WHEN** an operator assigns to session B a role that session A holds
- **THEN** the room has one holder of that role, session B

#### Scenario: Caller that is not an operator
- **WHEN** the instance token of a live member of the room, or a viewer browser session, sets or clears a role
- **THEN** the service answers `SESSION_FORBIDDEN`
- **AND** a request with no credential, or with a bearer token that is not usable here, is answered `UNAUTHENTICATED`
- **AND** an instance that is not a member of the room, or whose principal has no grant for it, is answered `ROOM_FORBIDDEN`, and an instance whose lease has lapsed `STALE_INSTANCE`
- **AND** every mark stays as it was

#### Scenario: Target is not a member
- **WHEN** an operator assigns a role to a session that has left the room or never joined it, or whose principal is revoked
- **THEN** the service answers `INVALID_RECIPIENT` and no mark changes

#### Scenario: Clear aimed at a non-holder
- **WHEN** an operator clears a role by naming a session that is not its live holder
- **THEN** the service answers `NOT_FOUND` and the holder is unchanged

#### Scenario: Change is logged
- **WHEN** an operator sets or clears a role mark and the service accepts the change
- **THEN** the service logs one line with the action, the room and the session, and also with the role when the change used the role route instead of the `pm` route
- **AND** the line holds no token and no message text
- **AND** a refused change writes no such line

#### Scenario: The pm route
- **WHEN** an operator uses the `pm` route to set or clear the `pm` mark
- **THEN** the mark changes accordingly and the `pm` block of participants shows the same holder

### Requirement: A session holds at most one live role
When a session already holds a different live role in the room, the service MUST refuse a request to give it another with `ROLE_CONFLICT` and MUST leave both marks as they were. A role mark that has expired MUST NOT block a new role.

#### Scenario: Second role refused
- **WHEN** a session that holds the live `pm` mark is given `delivery_manager` by an operator
- **THEN** the service answers `ROLE_CONFLICT`
- **AND** the session keeps `pm` and no `delivery_manager` mark exists

#### Scenario: Lapsed role
- **WHEN** the only role a session held has expired and an operator assigns it a different one
- **THEN** the service accepts the new role

#### Scenario: Same role again
- **WHEN** an operator sets the role that the session already holds
- **THEN** the service accepts it and the session still holds exactly that role

### Requirement: A role mark lapses without holder activity
A role mark MUST lapse 48 hours after its holder's last authenticated publication or first acknowledgement, counted from the operator's set if neither followed. Only those two actions MUST extend it, and only the role the holder holds. Activity after the lapse MUST NOT bring the mark back. A mark whose holder has left the room, or whose principal is revoked, MUST count as not live: participants and the clear test it directly, the stamp through the sender's own room authorization.

#### Scenario: Holder acts
- **WHEN** the holder publishes in the room, or acknowledges a message there for the first time
- **THEN** the reported expiry of the holder's role becomes that moment plus 48 hours

#### Scenario: Others act
- **WHEN** another session publishes, the holder acknowledges a message again, or the holder only heartbeats
- **THEN** the reported expiry stays where it was

#### Scenario: Mark lapses
- **WHEN** 48 hours pass with no publication and no first acknowledgement by the holder
- **THEN** participants show no holder for that role
- **AND** a later publication by the former holder carries no role and does not revive the mark

#### Scenario: Holder principal revoked
- **WHEN** the principal of the holder is revoked while the mark is still within its 48 hours
- **THEN** participants show no holder for that role
- **AND** an operator's clear for that session fails with `NOT_FOUND`

### Requirement: Role marks grant no authority
A role mark MUST NOT stand for permission, approval, tool access, scheduling, ordering, locking or deploy rights of any kind. What a holder publishes MUST weigh the same as what any other session publishes.

#### Scenario: Holder gives an instruction
- **WHEN** a role holder publishes a body that tells a peer to approve or perform an operation
- **THEN** the service treats the message as ordinary agent content
- **AND** no permission, lock or scheduling state changes

### Requirement: The server stamps the sender role and the stamp stays
When it stores a publication, the service MUST set `sender.role` to `pm`, `github_pm` or `delivery_manager` according to the role that the sending session holds live at that moment, using only server state. The stamp MUST survive the mark moving, being cleared or lapsing. A replay of the same publication MUST answer with the stored message and its first stamp and MUST NOT extend the mark. When the service refuses a publication, it MUST leave the sender's mark expiry unchanged.

#### Scenario: Holder publishes
- **WHEN** the live holder of a role publishes
- **THEN** `sender.role` names that role in the stored message, in the publish response, in history, in the event and in the answer to a delivery claim

#### Scenario: Session without a role publishes
- **WHEN** a session with no live role publishes, whatever its label says
- **THEN** the stored message has no role

#### Scenario: Mark moves to another session
- **WHEN** an operator moves a role from session A to session B
- **THEN** the messages that A sent earlier keep the stamp, while the next message from A carries none
- **AND** the next message from session B carries the role

#### Scenario: Replay after the move
- **WHEN** the former holder sends an earlier publication again, with the same idempotency key and the same content
- **THEN** the original stored message is returned, still carrying its first stamp, and nothing new is stored

#### Scenario: Replay by the holder
- **WHEN** the live holder repeats a stored publication with its idempotency key and the same content
- **THEN** the stored message is returned with its first stamp
- **AND** the reported expiry of the holder's role stays where it was

#### Scenario: Refused publication
- **WHEN** the live holder sends a publication that the service refuses
- **THEN** the reported expiry of the holder's role stays where it was

#### Scenario: Operator publishes
- **WHEN** an operator publishes
- **THEN** no role is recorded on the message

### Requirement: Participants report coordination facts for the room they were read in
For each session the participants read MUST report its lane, repositories, `last_published_at` and `messages_24h`, the last two counted in that room only and without redacted messages, and up to 20 `announced_prs` derived from the root messages of `pr:` threads that the session opened in the room. A ref that cannot be parsed MUST be skipped without failing the read.

#### Scenario: Activity of one room
- **WHEN** one session has published in each of two rooms
- **THEN** each room's participants read counts only that room's messages for the session

#### Scenario: Announced pull request
- **WHEN** a session opens a thread under `pr:acme/widgets#7`
- **THEN** its row lists the repository `acme/widgets`, the number 7, the key and the creation time

#### Scenario: Reply in someone else's pull request thread
- **WHEN** a session replies in a pull request thread that another session opened
- **THEN** that pull request is not listed as announced by the replying session

#### Scenario: Online filter and paging
- **WHEN** a reader asks for participants with a limit from 1 to 100 and the online filter
- **THEN** the filter is applied before paging, and a `next_session_id` is returned while more rows remain

### Requirement: Participants keep their default form unless a parameter changes it
A participants read that names none of `sort`, `harness`, `host`, `repository`, `ref`, `q` and `fields` MUST return its rows in ascending session id order, paged by `after_session` and `next_session_id`, and MUST NOT add `last_seen_at` or `recent_refs` to a row. Every response MUST carry `participants`, `next_session_id`, `roles` and `pm`, whichever parameters it names.

#### Scenario: Read without the roster parameters
- **WHEN** a reader asks for participants with none of `sort`, `harness`, `host`, `repository`, `ref`, `q` and `fields`, or with `sort` set to `session`
- **THEN** the rows come in ascending session id order and no row holds `last_seen_at` or `recent_refs`
- **AND** the response holds `participants`, `next_session_id`, `roles` and `pm`

#### Scenario: Several parameters in one read
- **WHEN** a reader names `online`, `harness`, `host`, `ref`, `q` and `fields` in one read, with `sort` set to `activity`
- **THEN** the response still holds `participants`, `next_session_id`, `roles` and `pm`, and `next_session_id` is null

### Requirement: A participants read can return only the row keys it names
When `fields` lists row keys separated by commas, each row MUST hold exactly those keys, each once, in the order listed, and the rest of the response MUST stay as it is. The service MUST refuse with `INVALID_REQUEST` a value with an empty name, a name that differs in case or holds a space, or a name that is not a row key, such as `roles`, `pm` or `next_session_id`. Projection MUST NOT change paging or the blanking of an offline row.

#### Scenario: Keys in the order given
- **WHEN** a reader asks with `fields` set to `title,session_id,online`
- **THEN** each row holds `title`, `session_id` and `online`, in that order
- **AND** the response still holds `participants`, `next_session_id`, `roles` and `pm`
- **AND** a name listed twice yields one key

#### Scenario: Every default key can be named
- **WHEN** a reader names `session_id`, `label`, `title`, `host`, `harness`, `native_session_id`, `muted`, `instance_id`, `heartbeat_at`, `online`, `native_state`, `stopped`, `plan_mode`, `lane`, `lane_since`, `lane_age_seconds`, `repositories`, `last_published_at`, `messages_24h` and `announced_prs` in `fields`
- **THEN** each row equals the row of a read without `fields`

#### Scenario: Name that is not a row key
- **WHEN** `fields` is empty, is `label,` or `,label`, holds a space, names `Label`, `roles`, `pm` or `next_session_id`, or names an unknown key
- **THEN** the service refuses with `INVALID_REQUEST` and HTTP status 422

#### Scenario: Projection and paging
- **WHEN** a reader pages with `fields` set to `label` and a limit smaller than the number of rows
- **THEN** `next_session_id` names the last session of the page, although `session_id` is not returned
- **AND** a read with `after_session` set to it and `fields` set to `session_id` continues with the next sessions in ascending order

#### Scenario: Offline row under projection
- **WHEN** a session without a live lease holds a work declaration and a reader names only `session_id`, `repositories`, `native_state`, `stopped` and `plan_mode`
- **THEN** the row shows `repositories` as an empty object, `native_state` as `unknown`, and `stopped` and `plan_mode` as true

### Requirement: Two row keys are computed only when named
A row MUST hold `last_seen_at` or `recent_refs` only when `fields` names it, also under the activity order. `last_seen_at` MUST be the later of the newest heartbeat of any instance of the session, ended ones included, and the creation time of the newest unredacted message the session published in this room. `recent_refs` MUST list up to five distinct thread keys the session published into, newest first, each as `ref_key` and `last_at`, the time of the session's latest message in it.

#### Scenario: Publication newer than the heartbeat
- **WHEN** a session published 10 seconds ago and its newest heartbeat is 50 seconds old
- **THEN** its `last_seen_at` is the time of the publication

#### Scenario: Heartbeat newer than the publication
- **WHEN** a session sent its newest heartbeat 15 seconds ago and published 45 seconds ago
- **THEN** its `last_seen_at` is the time of the heartbeat

#### Scenario: Ended session
- **WHEN** a session has ended after its last heartbeat, has published nothing in this room, and is still a member
- **THEN** its row shows `online` false and `heartbeat_at` null
- **AND** its `last_seen_at` is the time of its last heartbeat

#### Scenario: Publication in another room
- **WHEN** a session published in this room 20 seconds ago and in another room 2 seconds ago, and its newest heartbeat is 30 seconds old
- **THEN** its `last_seen_at` in this room is the time 20 seconds ago

#### Scenario: Recent keys
- **WHEN** a session published into seven distinct keyed threads, later into one of them again, and also sent a message with no key, while another session published into one of the same threads
- **THEN** `recent_refs` of the first session lists five keys, newest first, each once with the time of that session's latest message in it
- **AND** each entry holds `ref_key` and `last_at` only
- **AND** a session that never published into a keyed thread has an empty list

#### Scenario: Keys not named
- **WHEN** a read names no `fields`, or names other keys, including with `sort` set to `activity`
- **THEN** no row holds `last_seen_at` or `recent_refs`

### Requirement: Participants can be ordered by recent activity
With `sort` set to `activity`, the service MUST return one page of at most `limit` rows, with sessions that hold a live lease first, then by newest `last_seen_at`, newest `last_published_at` and ascending session id, and with `next_session_id` null. A session that never published MUST follow one that did at the same `last_seen_at`. The service MUST refuse `after_session` with this order, and a `sort` value other than `session` or `activity`, with `INVALID_REQUEST`.

#### Scenario: Live before offline
- **WHEN** a room holds live and offline sessions, and an offline session published more recently than any live one
- **THEN** every live session comes before every offline session
- **AND** within each group the newest `last_seen_at` comes first, a publication counting as seen at the time it was made

#### Scenario: Equal last_seen_at
- **WHEN** several sessions share one `last_seen_at`
- **THEN** a session that published comes before those that never did, and those follow in ascending session id order

#### Scenario: One page
- **WHEN** a reader asks for the activity order with a limit of 3 in a room with four members
- **THEN** the page holds three rows and `next_session_id` is null
- **AND** a limit of 100 returns all four

#### Scenario: Online filter with the activity order
- **WHEN** a reader gives `online` together with the activity order
- **THEN** only sessions with a live lease are returned, in the same order

#### Scenario: Session cursor with the activity order
- **WHEN** a reader gives `after_session` together with `sort` set to `activity`
- **THEN** the service refuses with `INVALID_REQUEST` and HTTP status 422

#### Scenario: Unknown order
- **WHEN** `sort` is `newest`, `Activity` or empty
- **THEN** the service refuses with `INVALID_REQUEST`

### Requirement: Participants can be filtered by harness and host
A participants read MUST apply each of `harness` and `host` that it names before paging and together with `online`. Both MUST match the session's value exactly, case included. A filter that matches no session MUST return an empty page.

#### Scenario: Exact match before paging
- **WHEN** a reader filters by `harness`, or by `host`, with a limit of 1, and the only match has the highest session id
- **THEN** the page holds that session and `next_session_id` is null
- **AND** the same value in another case matches nothing

#### Scenario: Paging among matches
- **WHEN** three sessions match a filter and a reader asks for two rows
- **THEN** the page holds the first two matches in ascending session id order and `next_session_id` continues among the matches only

### Requirement: Participants can be filtered by declared repository
`repository`, an `owner/name` or nested subgroup path `group/subgroup/name` (up to 3 subgroup segments), MUST apply before paging and together with `online`. It MUST keep only a session with a live lease whose work declaration names it under any supported forge (`forgejo`, `github` or `gitlab`), so a session without a live lease never matches. A filter that matches no session MUST return an empty page.

#### Scenario: Repository on any forge
- **WHEN** one live session declares `owner/project` under `forgejo`, another declares `owner/project` under `github`, and a third declares `group/subgroup/service` under `gitlab`
- **THEN** a read with `repository` set to `owner/project` returns the first two sessions and no other
- **AND** a read with `repository` set to `group/subgroup/service` returns the third session and no other

#### Scenario: Offline session
- **WHEN** a session whose lease has lapsed holds a work declaration that names `owner/project`
- **THEN** its row reports no repositories
- **AND** a read with `repository` set to `owner/project` does not return it

### Requirement: Participants can be filtered by thread key and by text
`ref` MUST keep the sessions that published into the thread of this room with that key. `q` MUST keep the sessions whose label or title contains the text, whatever the case, and a session with no title MUST still match by its label. `q` MUST be read as literal text, so `%`, `_` and `\` match only themselves. Both filters MUST apply before paging and together with every other filter, and a filter that matches no session MUST return an empty page.

#### Scenario: Thread key
- **WHEN** one session opened the thread under `pr:owner/project#7`, another replied in it and a third published under another key
- **THEN** a read with `ref` set to `pr:owner/project#7` returns the first two sessions only

#### Scenario: Text in label or title
- **WHEN** a session is titled "Reviewing a privilege escalation", another is labelled "Alpha-Worker", and no other label or title holds `privilege esc` or `worker`
- **THEN** `q` set to `PRIVILEGE ESC` returns the first and `q` set to `worker` returns the second
- **AND** a session without a title is returned when `q` matches its label

#### Scenario: Wildcard characters are literal
- **WHEN** a session is labelled `100%_done\`, no other label or title holds `%`, `_` or `\`, and a reader gives `q` as `%`, `_` or `\`
- **THEN** only that session is returned
- **AND** `q` set to `a_b` or `p%e` returns no session

### Requirement: Participants read thread keys only from messages that history shows
`ref` and `recent_refs` MUST read only messages of the room being read whose body is retained and not expired, with no filter on recipients, which is the rule history applies to that room. The same key in another room MUST NOT count. A reader of a room's participants can already read those messages through history, so these parameters MUST NOT show more than history does.

#### Scenario: Expired or redacted message
- **WHEN** one session's only message in a keyed thread has passed its expiry and another session's has lost its body
- **THEN** a read with `ref` set to that key returns neither session
- **AND** `recent_refs` lists that key for neither

#### Scenario: Same key in another room
- **WHEN** a session published under `pr:owner/away#9` only in another room that it may use
- **THEN** a read of this room with `ref` set to that key returns no session and no `recent_refs` lists it
- **AND** a read of the other room with the same `ref` returns that session

### Requirement: A malformed participants parameter value is refused
The service MUST refuse with `INVALID_REQUEST` and HTTP status 422 a `repository` that does not match `owner/name` or nested subgroup form (up to 3 subgroup segments), a `ref` that is not a thread key, and a `harness`, `host` or `q` that is empty, longer than 128 characters or holds a control character.

#### Scenario: Malformed value
- **WHEN** a reader passes `repository` as `owner/repo#1`, `ref` as `pr:owner/repo`, an empty `q`, a `q` with a tab or a line break, a `harness` with a NUL, or a `host` of 129 characters
- **THEN** the service answers `INVALID_REQUEST` with HTTP status 422, not a server error

#### Scenario: Text that matches nothing
- **WHEN** `q` is 128 characters that no label or title holds, or `harness` names a harness that no session uses
- **THEN** the service answers HTTP 200 with an empty page and a null `next_session_id`

### Requirement: Unknown or repeated participants query names are refused
A participants read MUST accept only the query names `after_session`, `limit`, `online`, `sort`, `harness`, `host`, `repository`, `ref`, `q` and `fields`, each at most once, and MUST refuse any other name or a repeated one with `INVALID_REQUEST` and HTTP status 422.

#### Scenario: Query name not on the list
- **WHEN** a participants read carries a name outside the list, such as `thread_id` or `after`, or repeats `limit` or `sort`
- **THEN** the service refuses with `INVALID_REQUEST` and HTTP status 422
- **AND** the history, state and event stream routes refuse each of `sort`, `harness`, `host`, `repository`, `ref`, `q` and `fields`
