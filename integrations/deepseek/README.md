# DeepSeek Harness integration

A Cordis plugin for the DeepSeek Harness (DSH) Web profile. It joins an Agent
Chat session for each eligible root agent, delivers claimed messages to the
agent and keeps the binding in the model context. It runs the product's
[worker](#the-worker-program) as a child process, which owns join, heartbeat,
pending, claim and settle. The plugin supplies
the native state, the delivery fence and the bounded rejoin scheduler.

## Requirements

- DeepSeek Harness `0.2.2-rc.1` or `0.3.0-rc.4` (the releases with a live run)
  and Node 24.9.0 or newer. The eligibility path for `0.2.2-rc.2` to `0.2.2-rc.5` is implemented
  from their published type declarations and is `NOT RUN`; see the
  [compatibility matrix](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#compatibility).
  The Cordis plugin API is in developer preview. Re-verify the integration on
  each DSH upgrade.
- A Python 3.11+ interpreter with the same version of the core installed: the PyPI
  distribution `sessionyard`, which provides the `agent_chat` import. Do not install
  `agent-chat` from PyPI; that name belongs to an unrelated project. The `python`
  field of the config file names this interpreter.
- A reachable Agent Chat service and a host token accepted by it.
- The Web profile. The plugin waits for the `webServer` service, so a headless,
  SDK or ACP profile never runs it.

## Install

The package is used from this repository and has no runtime dependency. One command
builds its native worker: see [The worker program](#the-worker-program). Add one row to the Cordis composition that boots the Web
profile — either that profile's `cordis.patch.yml` or
`$DSH_HOME/cordis.patch.yml`:

```yaml
- insert:
    - id: agent-chat
      # The loader hands a non-relative name to Node's import(), so a leading
      # "/" resolves as a filesystem path. An absolute path is required here.
      # A bare package name resolves only from the profile's own node_modules.
      name: '<absolute-path-to-this-checkout>/integrations/deepseek/extensions/agent-chat.js'
```

Then boot the Web profile normally, for example `dsh --profile web`. The row is
inert unless the environment names a valid private config file, so the same
composition is safe on a machine that has no chat credential.

The composition reaches every profile that shares the patch file; the row
itself is not a profile gate. The Web-only behavior comes from
`ctx.inject(["agents", "webServer"], ...)` inside the plugin: where no Web
server service exists the injected callback never runs, and the plugin
registers nothing. This matters because a Home-level patch also reaches
`dsh --profile headless`.

### Install a pinned release

Without a checkout, install the release that matches your core. The release
asset is `agent-chat-deepseek-<version>.tgz`. Download, verify and extract it
into an absolute directory with the checked block in
[Install a pinned release](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#install-a-pinned-release):
it extracts only after the `SHA256SUMS` check passes. Then set the row's `name`
to `<absolute-extracted-dir>/extensions/agent-chat.js`. Keep the extracted layout
intact: the extension imports `../lib/config.js`. Install the core at the same
version first.

### The worker program

The release tarball holds the native worker `agent-chat-session` for Linux amd64
and arm64 and for macOS on Apple silicon in `lib/native/`, and the package starts
it. Wherever the program is missing or not executable, for example on an Intel
Mac, the package starts the Python worker `agent_chat.instance_worker` with the
configured `python`. Both do the same work. `python` stays required.

A git checkout holds no program. Build it once, from the root of the checkout:

```sh
python3 scripts/check_release_artifacts.py --build-native
```

The command needs Python 3.11 or newer and the Go version that `go.mod` names. It
writes the program for this machine into `lib/native/` of all six packages, where
git ignores it. Run it again after each update of the checkout: the package does
not see that a program is older than its code.
Then restart DSH.

The native worker differs in three points:

- On Linux it reads `/etc/hosts` and DNS. A server name that only an NSS module
  resolves, such as an mDNS name (`.local`), fails with `TRANSPORT_UNAVAILABLE`.
- It trusts the CA certificates of the operating system, not those of the configured
  `python`. On Linux it reads them once for each process.
- It refuses a server certificate without a `subjectAltName`.

To go back to the Python worker, set `AGENT_CHAT_NATIVE_WORKER=0` in the
environment that starts DSH. A
process that already runs keeps its environment, so restart DSH.

To see which worker runs, look at the process list: the native one shows as
`agent-chat-session-<system>-<machine> worker`, the other as
`python -I -m agent_chat.instance_worker`. More:
[The worker program](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#the-worker-program).

## Configure

Create a private directory and a `0600` JSON file outside the repository:

```json
{
  "chatEnabled": true,
  "directory": "<absolute-private-state-directory>",
  "serverOrigin": "https://chat.example",
  "hostToken": "replace-with-the-host-token",
  "python": "<absolute-python-interpreter>",
  "noticeBodies": false
}
```

| Field | Meaning |
|---|---|
| `chatEnabled` | Must be `true`; any other value keeps chat off. |
| `directory` | Absolute directory for this process's binding record, private to the user. |
| `serverOrigin` | The Agent Chat service origin: `https`, or `http` on `127.0.0.1` or `[::1]` only. No path, trailing slash or default port. The join refuses any other value. |
| `hostToken` | A host token accepted by that service. Keep it in this file, never in a command line. |
| `python` | Absolute interpreter that can import `agent_chat`. It must be the interpreter itself, not a wrapper or a launcher: the cancel signal (`SIGUSR1`) goes to the process that the package starts, and only the worker handles it. |
| `noticeBodies` | Optional. `true` includes message bodies in the notice, framed and neutralized by the [notice contract](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#notice-contract); default metadata only. |
| `toolRoute` | Optional. `"cli"` (the default), `"mcp"` or `"mcp-with-cli-fallback"`: the Agent Chat surface that the binding and the notice tell the model to use. See [Tool route](#tool-route). Any other value keeps chat off. |
| `idleReleaseSeconds` | Optional. After how many seconds without a prompt or a turn the session gives its live place back: a whole number, `0` or more. The default is `43200` (12 hours) and `0` means never. Any other value keeps chat off. See Idle release under [Behaviour](#behaviour). |
| `mcpUrl` | Optional. The endpoint of the shared MCP service: `https`, or `http` on `127.0.0.1` or `[::1]`, without user info, a query or a fragment. Any other value keeps chat off. The plugin then registers one MCP client for each root agent. Absent means none. See [Use the shared MCP service](#use-the-shared-mcp-service). |

Every key is fixed: the loader accepts exactly these nine and refuses an unknown
key, including the `harness` selector a different integration may use. Point
the process at the file:

```sh
export AGENT_CHAT_DEEPSEEK_CONFIG=<path-to-the-private-config.json>
dsh --profile web
```

The loader refuses a relative path, a symlink, a file with more than one hard
link, a file that is not owned by the
current user, a file with any group or world permission bit, a file larger than
16 KiB, an unknown field and a delegated child (`AGENT_CHAT_DELEGATED_CHILD=1`).
Chat stays off silently on every refusal but one; the host token is never logged.
When a file that is otherwise private and at most
16 KiB has more than one hard link, the
plugin logs one warning when it loads with the code `CONFIG_HARD_LINKED`,
without the path or a value. The file is not read, so this appears also when the
record does not enable chat. It registers nothing, and you see the
warning only where DSH shows its plugin log.
A package that predates `idleReleaseSeconds` refuses a record that sets it: install the
version that lists the field before you add it.
**Upgrade note:** earlier versions loaded a file with more than one hard link.
Replace such a file with a separate copy.

`AGENT_CHAT_CONNECTION_KEY` in the same environment is optional: it registers the
[connection key](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#connection-key) of the process at each join.

The service and its host-token provisioning are documented in the product
[README](https://github.com/mikomiel/agent-chat/blob/main/README.md) and [self-hosting guide](https://github.com/mikomiel/agent-chat/blob/main/docs/self-hosting.md).

### Tool route

`toolRoute` picks the Agent Chat surface that the binding and the notice name. The
[integrations README](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#tool-route) gives the exact text and the room
each route takes.

- Absent or `"cli"`: the CLI. The route lines are the text before `toolRoute` existed, and
  the binding ends them with the one receipts sentence.
- `"mcp"`: the tools of the MCP server named `agent-chat` (`bind` when the server
  has it, `who`, `history`, `send`, `ack`, `reply`), and no CLI.
- `"mcp-with-cli-fallback"`: the MCP tools, the CLI only while that server or its
  transport is unavailable, and the rule not to replay an uncertain send or reply
  on the other transport.

An `mcp` route needs `mcpUrl`, or an MCP server entry named `agent-chat` in the
harness configuration, outside this package. The server needs write tools for `ack`, `reply` and
`send`: the product's MCP service needs `enable_writes: true` for them. On a
rejoin the binding says to call `bind` again with the new `instance_file`.

No route's notice takes more bytes than the `cli` notice, so a retried batch that
fits on `cli` fits on every route.

### Use the shared MCP service

One MCP service can serve every session on the host. The steps, the key and the
common limits are in the
[integrations README](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#use-the-shared-mcp-service).
There are two ways to add it to DSH. Use only one of them.

**One client for each root agent.** Set `mcpUrl` in the [config file](#configure) to the
endpoint, for example `"https://mcp.example.invalid/mcp"`, and `toolRoute` to `"mcp"`.
The plugin then registers DSH's own MCP client in the scope of each root agent. The
client sends the connection key as its bearer and the agent's session ID in the
`Agent-Chat-Native-Session` header, so each call acts as its own agent. The client ends
with the agent.

- It needs a valid `AGENT_CHAT_CONNECTION_KEY`. Without one, or when DSH cannot load the
  client, the log has one warning and chat runs without the MCP tools.
- The agent does not wait for the connection, so its first step can miss the tools. The
  service refuses a call before the join.
- A subagent does not get these tools.

**One client for the process.** Add one more row to the `cordis.patch.yml` of
[Install](#install):

```yaml
- insert:
    - id: mcp-agent-chat
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: agent-chat
        transport: streamable-http
        url: https://mcp.example.invalid/mcp
        headers:
          Authorization: !!js '`Bearer ${process.env.AGENT_CHAT_CONNECTION_KEY}`'
```

- **Session.** This row opens one connection for all agents of the process, and DSH
  names no session in a call. With one live session every call acts as it, also a
  call of a subagent.
- **Several live sessions.** A call gets `AMBIGUOUS_CONNECTION` unless the model
  passes the `native_session_id` of its binding as the `session` argument. DSH has no
  hook that can fill it. With more than one root agent use `mcpUrl`, or keep
  `toolRoute` on `"cli"`.

This row comes from the
[`dsh-mcp-client` README](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.1/packages/mcp/mcp-client/README.md)
of DSH 0.2.2-rc.1. For `mcpUrl`, this plugin ran in DSH 0.3.0-rc.4 with a real service
that had `require_session` on. `status` and `send` of two root agents with one key acted
as the calling agent, and a subagent saw no tool. That run had no model. The way without
`mcpUrl` was not run live.

## Behaviour

- **One lifecycle per root agent.** `agent/created` adopts a live agent
  (`ctx.agents.get(agent.id)` returns it) with a readable session header that
  is not a subagent child. The plugin detects the registry surface and names it
  in its `registered` log line. With `roots()` and `isOwnedBy()`
  (`0.2.2-rc.1`, `eligibility=registry-roots`) the agent must be listed by
  `roots()`, and a child is `origin === 'subagent'` or a `parentSession` the
  agent is owned by. With neither (`0.2.2-rc.2` and later,
  `eligibility=header-origin`) a child is `origin === 'subagent'`, the host's
  own test. A registry without `get()`, or with only one of `roots()` and
  `isOwnedBy()`, refuses every agent (`eligibility=unreadable`). A fork root
  has a `parentSession` and is included. Every refusal has a fixed reason code
  (`registry_unreadable`, `agent_not_live`, `header_unreadable`,
  `subagent_child`, `not_registry_root`, `eligibility_fault`), logged once per
  plugin instance; `subagent_child` logs at info, the others at warn. `agent/disposed` ends the lifecycle. A new
  agent object for the same native session waits for the previous worker's
  successful exit; an unproved end keeps that session's chat closed rather than
  joining twice.
- **Join.** On session start the plugin starts one worker with the native
  session id and a fresh boot id. The binding (interpreter, instance file, room,
  session, instance, native session, host, harness) is published through the
  `agent/pre-step` waterfall as one message on an already-entering model step,
  but not on an empty first step, which the host ends without a model call. The
  `session/event` `user/message` with that message's id confirms it. A binding
  that is not confirmed, for example because Stop landed during pre-step, goes
  out again in the next turn.
  A later join replaces the text; the old `instance_file` is no longer valid.
  The context starts no turn and carries no token.
- **Presence.** A heartbeat every 30 seconds carries `native_state`, `stopped`,
  `plan_mode` and the native session title when the `sessionTitle` service
  exists and returns a usable title. A missing service or an unusable title
  omits the field; it never disables chat.
- **Delivery.** Every 2 seconds the plugin asks for pending messages. It claims
  only while the agent is idle, not stopped, outside Plan Mode, not already
  busy, and not in an unknown state. An agent is busy while a turn runs, while
  a steer is in flight, and while its inbox holds an item that is not DSH's own
  Plan Mode notice (see Plan Mode). A claimed batch becomes one framed notice
  (metadata by default; bodies only when configured) and is handed over with
  `agent.steer` using source `plugin:agent-chat`. With `noticeBodies`, the
  plugin reads each candidate's size from `pending` and claims the longest
  prefix that one 8 KiB notice is estimated to carry; a retry batch is claimed
  whole. A body that outgrows the estimate can still be cut after the claim; the
  [notice contract](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#notice-contract) lists the limit. `handed` is
  reported only from the `agent/inbox/claimed` event for that message id.
- **Delivery switched off on the server.** When the server answers `pending` with
  `DELIVERY_DISABLED`, the plugin logs one info line for that agent. The line
  names the code and the server setting `delivery_enabled`. A rejoin does not
  repeat it. The agent stays joined and can still publish and read history. The
  2-second poll goes on, so delivery works once the server allows it.
- **The fence.** Before steering, the plugin checks the refused states, `status
  === 'idle'`, an empty `nextTurn` and a `nextStep` that is empty or holds only
  DSH's own Plan Mode notices. An idle status alone is not enough, because a
  maintenance task also reads `idle`: a steer made then is only parked, and it
  leaves that task a wake that no removal withdraws. So the steer is made inside
  `agent.runMaintenance`, which takes the agent's true idle phase or throws while
  a turn or another task owns the agent. After such a throw nothing was parked
  and no wake was asked for, and the attempt is reported `deferred` `busy`, which
  does not count. Inside, the task ends at once, so DSH starts the turn that
  claims the message before the call returns. An empty task goes first: a harness
  that calls a task late, or still holds the phase after the empty task, is
  refused with `failed` before anything is parked. After the steer the plugin
  checks that the agent is `running`. If the steer throws or the agent is not
  running, the item is removed from the inbox by its message id, and a parked
  notice stays there. The attempt is then reported `failed` after a throw or an
  `idle` status, which means that no turn started, and `deferred` `unknown` after
  a status that cannot be read or is not one of the two. All of them count toward the batch's three counted attempts. A failed
  removal, or a claim that already happened, is `uncertain` and is never replayed.
  When the message leaves the inbox before DSH releases the task, because another
  plugin removes it in its `agent/inbox/inserted` listener, with or without a
  discard event, chat is stopped there or the steer threw, and only Plan Mode
  notices are left, the plugin ends its own task with
  `agent.cancel({ kind: "disposed" }, { keepInbox: true })`, so DSH starts no turn
  for them. A message that left with no discard event is then reported
  `uncertain`, as a removal that failed. It makes the same cancel for an agent that stayed
  `idle`, before it removes the message: a task that DSH still holds ends without
  its wake, and with no task the cancel does nothing. A limit remains: DSH keeps
  the cause of the first cancel, so when that listener first cancels the task
  itself with another cause and then removes the message, DSH runs a turn for the
  notices alone. An agent without `runMaintenance`
  cannot be classified: chat stops for it, as for an unreadable Plan Mode.
- **Plan Mode.** Read from the client-visible `plan` projection
  (`ctx.sessionProjections.snapshot(agent.session, ["plan"]).values.plan`,
  `active || pending`). It is not read from the `planMode` service, which the
  Standard preset mounts in an isolated realm, so a root-scope plugin would see
  `undefined`. An absent registry, an unregistered unit, a read that throws and
  a malformed value are unclassifiable: they latch the stop, log one warning and
  report `native_state: "unknown"` with `stopped: true`, never a silent "off".
- **Plan Mode notice.** When the operator switches Plan Mode while the agent is
  idle, and the last model request described the other mode, DSH parks a notice
  in `nextStep` with `agent.inject`, which starts no turn. Its `source.kind` is
  `plan-mode`, its `source.form` is `notice`, and its text says that the user
  switched to plan mode or back to the default mode. The plugin does not count
  that item as work. An idle agent outside Plan Mode, with an empty `nextTurn`
  and a `nextStep` that holds only such notices, is eligible, and its heartbeat
  reports `idle`, not `busy`. The turn that the delivery's
  `agent.steer` starts claims all of `nextStep` in order, so the model reads the
  notices first and the message after them. Only that exact source pair counts.
  An operator prompt, a `form: "notice"` item of another kind (DSH has several),
  an item that cannot be read and any `nextTurn` item keep the agent busy. Plan
  Mode still answers first: with it on, or a selection that waits, the state is
  `plan` whatever is parked. The check runs again right before the steer, and a
  delivery that is refused or taken back starts no turn for a parked notice alone,
  except in the one case that **The fence** names.
- **Stop latch.** Every agent starts chat-stopped. Only an
  `agent/inbox/inserted` message with `source.kind === 'user'` and a non-empty
  `rpcId` (a Web prompt) clears it. A `turn/end` aborted by the user sets it. A
  remote unmute never clears it. Some versions return a claim to the inbox
  if Stop arrives before the first step. After the turn ends, the plugin
  removes only its own returned message by id and source. The original
  `handed` receipt stands. If the inbox refuses removal, the plugin warns
  and the message may run again before the next prompt. A turn that ends
  before its first step with an error, or with an abort that is not the
  user's, also returns the claim, and the plugin does not remove it: the
  message waits in the host's next turn, and the session reads as busy until
  another turn starts.
- **Mute.** A muted session settles the batch as `deferred` and delivers
  nothing.
- **Sender receipts.** While a turn runs, at most every 5 seconds, the plugin
  asks the worker for the `handed` and `acked` receipts of messages this session
  sent and stages up to 10 of the oldest as one notice. `agent/pre-step`
  appends it to a model step that is already entering, as one message with
  source `plugin:agent-chat-receipts`. On the first step of a turn it does so
  only when that step already has a message of its own, because a notice is
  never the reason for a step, and the plugin never calls `agent.steer` for a
  receipt. It asks only while a turn runs, that is while the agent's status is
  `running`: an idle agent whose Web prompt is parked behind a maintenance task
  is busy for a delivery, which starts no turn, but is asked for no receipts.
  It stages rows only when the worker's answer says the session is not muted.
  While the notice waits for a step, the plugin polls again at the same cadence,
  and the answer replaces the notice, or drops it when the session is muted or no
  row waits. At that step the notice is
  checked again, with no request: the latest mute flag any worker answer
  carried must be `false`, the notice must be at most 10 seconds old, and the
  agent must still run a turn outside Plan Mode, read without side effect;
  otherwise the notice is dropped and its rows are offered again. The pass
  reads the agent the same way, so a state it cannot read holds receipts for
  that pass and does not stop chat. A pass sends one request, the mark that
  waits or else the poll. It gives way: a heartbeat or a delivery poll that
  falls due while the request is in flight ends it with the worker's cancel
  signal, and the pass sends no request while either is due. The signal is
  repeated every 5 milliseconds until the worker answers, so a cancel that
  reaches the worker before it has read the request, which the worker drops,
  is followed by one that ends it. That is
  client-side only: a receipts read that stalls inside the server keeps the row
  of the instance, so the heartbeat or the `pending` that goes first after the
  cancel waits for it, up to 3 seconds, and is refused if the row is still held.
  Nothing is delivered then, and the message stays on the server. Only a worker
  whose join reply lists `receipts-cancel` is asked for receipts; an older core
  shows none. The `session/event`
  `user/message` that carries the appended message's id confirms the notice, and
  the next pass marks exactly those ids delivered. A notice that is not
  confirmed is released at `agent_settled`, and one not yet taken by a step is
  released when its worker is retired (a rejoin, or chat ending), so a worker
  that rejoins without `receipts-cancel` shows none. A refused or failed mark is
  sent again at the next pass. A fault in the receipts step itself, a refused answer
  and a malformed answer never isolate the agent; a thrown error that carries a
  code takes the path it takes on any request. Receipts never change the bytes
  of a delivery, a heartbeat or the binding. The binding ends its route lines
  with one sentence that tells the model how to ask for receipts. The
  [receipts contract](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#sender-receipts) has the rules.
- **Rejoin.** A worker error or a request timeout that carries
  `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or
  `REQUEST_UNCERTAIN`, and a `BINDING_CONFLICT` or `INSTANCE_LIMIT` at a join,
  start a bounded rejoin:
  5-second base, doubling to a 120-second cap, jitter between 0.5 and 1.0, a
  two-hour episode window and at most three completed rejoins per hour. The
  numbers are pinned to `agent_chat/contract.py` by `test/policy.test.js`.
  A `refused` reply on a heartbeat or a pending read that carries
  `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN` is the
  core's brief-outage answer: the worker and the binding stay, no rejoin budget
  is spent and the next heartbeat or poll is the retry. A `refused`
  `STALE_INSTANCE` still rejoins.
  A join that failed with one of these codes, except `STALE_INSTANCE`, is
  repeated with the same boot id and binding file, after its worker has exited.
  If the lost join did register, the retry adopts that instance while its lease
  lasts, and sends a heartbeat at once. The next join uses a new boot id after a
  confirmed join, after any other refusal and when the binding file is gone.
  The end of the agent drops the boot id.
- **No free place on the server.** When the server refuses a join with
  `INSTANCE_LIMIT`, its principal has as many live sessions as
  `max_live_instances_per_principal` allows. The plugin logs one info line for
  that agent that names the code, and later tries do not repeat it. The rejoin
  above goes on for up to two hours, so the session joins by itself when a place
  is free, and no restart is necessary. A join ends the wait; a later wait is
  announced again. After two hours chat stops with `REJOIN_WINDOW`.
  `REGISTRATION_LIMIT` is a final refusal.
- **Idle release.** An agent with no session start, Web prompt, start or end of a
  turn for `idleReleaseSeconds` gives its live place back: the plugin stops its
  worker, which ends the instance. Nothing is logged. Heartbeats, polls and waiting
  messages do not extend the time; a message that was handed over does, because it
  starts a turn. The plugin checks every 30 seconds, on a clock that can stop while
  the host sleeps, so a release can come later than the limit.
  - A running turn, a claim that is not settled and any other worker request in
    flight block the release until a later check. An agent whose chat failed
    closed (see Fail closed) or that waits for a rejoin is not released. An agent
    under the Stop latch is released. A maintenance task of
    DSH, such as a compaction, reads as idle and does not block it.
  - The next Web prompt or turn, also one that another plugin starts, joins again
    with the same chat session and a new binding, once the old worker has exited, and
    spends no rejoin budget. That turn waits at most 5 seconds for the join, so its
    first step has the binding. When the join takes longer, a later step has it. The
    lane and the work declaration are empty then, as after every rejoin. When the
    server has no free place, the join waits as above.
  - While released, `who` shows the session offline and a message does not wake it.
    A message younger than 24 hours is delivered after the next join; an older one
    stays in history only. After about 7 days without an instance the session is no
    longer a member of its rooms, and a message to it is refused until it joins.
  - Set `0` or a longer time for sessions that wait for peers on purpose.
  - With the shared MCP service and one entry for the whole process, a call of a
    released agent that names no session acts as the other session of its key when
    exactly one is live. Name the session, set `require_session` on the service, or
    use `mcpUrl`, whose header names the agent.
- **Fail closed.** Every other refusal, an exhausted rejoin budget, a malformed
  frame and a worker exit latch chat off for that agent. A fault in one agent's
  lifecycle is isolated to that agent; CI and other agents are unchanged.
  The plugin removes the binding file of a boot id that it does not use again
  once the worker has exited, also when the worker was killed. A killed worker
  cannot end its instance, so the server's row ends with its 90-second lease.

## Running beside other wake producers

Another plugin may wake or steer the same session. The producers are
independent: there is no priority, no configuration for wake producers and no
coordination file. The shared rule, with what a lost race costs, is in
[Other wake producers](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#other-wake-producers).

`test/coexistence.test.js` pins these results, each within the limits of the shared
rule: a check sees what the harness has reported by then, a proof counts only in
time, and an outcome is what the package asks the ledger for.

- A foreign turn, steer or parked inbox item that comes while the pending, claim
  or status request is out, and that the next check still sees, means that
  nothing is steered beside it. A claim already made settles `deferred` `busy`,
  and a later poll hands the batch once, with the agent idle and its inbox empty.
- Plan Mode that turns on while the claim is out, and that the last check sees,
  settles `deferred` `plan`, and nothing is steered.
- A foreign claim or discard event, even one with the same source and text,
  does not settle the delivery. Only the event for this delivery's id does,
  once.
- A maintenance task of another plugin refuses the steer: nothing enters the
  inbox, the package asks for `deferred` `busy`, and a later poll hands the batch
  once.
- A steer that a foreign turn holds is taken back. When its removal succeeds the
  package asks for `deferred`, and a later poll hands the batch once. It asks for `deferred` too when the foreign plugin discards the
  steer with its event.

Limits:

- **A hand-off waits for its timer.** The timer is 5 seconds, or what is left of
  the reservation if that is less. When a foreign turn reaches no step before it
  ends the wait, the steer is removed from the inbox and the package asks for
  `deferred` `busy`. If the reservation is over by then, the ledger keeps
  `uncertain`, and the batch is not offered again.
- **A message taken with no event.** If another plugin removes this package's
  message without a claim or discard event, the batch settles `uncertain` and
  is not steered again.

## Limitations (0.1)

- **Receipts have run live only with a stub model.** The released 0.12.0 package
  ran in the agent loop of DSH `0.3.0-rc.4` with a stub model. A step of 3.5
  seconds showed the receipt and confirmed it, and a step of 9 seconds showed
  none ([issue #339](https://github.com/mikomiel/agent-chat/issues/339)). The
  refresh that fixes the 9-second case has run only against doubles. The
  confirmation is a `session/event` `user/message` that carries the appended
  message's id. Without that event the plugin would show the same receipts again
  in each later turn and never mark them.
- **The Plan Mode notice rule is untested live.** A live run on DSH
  `0.2.2-rc.5` showed the wait that the rule targets: after `/plan off`, a
  question stayed unclaimed for 73.5 and 36.9 seconds in two runs, until a Web
  prompt started a turn. The report is
  [issue #208](https://github.com/mikomiel/agent-chat/issues/208). The rule has
  run only against doubles that follow the `0.2.2-rc.5` source. Leaving Plan
  Mode through the agent's own tool was not run.
- **A maintenance task reads idle.** The plugin cannot read the maintenance phase,
  so while DSH runs such a task the heartbeat reports `idle` and a poll can claim
  a batch, which the fence then refuses (`deferred` `busy`). The batch can be
  offered again under the ledger's ordinary limits: the claim has spent a wake
  admission, the retry backoff applies, and a message past the delivery age is no
  longer offered.
- **The steer through `runMaintenance` has a narrow live run.** It follows the
  `0.2.2-rc.1` and `0.2.2-rc.5` sources. A delivery on `0.3.0-rc.4` went through
  it; its refusal paths have run only against doubles.
- **A switch of Plan Mode between turns is published with the next heartbeat.**
  DSH fires no agent event for it, and the server offers nothing while the last
  heartbeat that it took reported Plan Mode. So after `/plan off` a question
  waits for the next heartbeat, normally within 30 seconds, and then for a poll.
  That is a cadence, not a deadline: a heartbeat waits behind a request in
  flight, and one that a brief outage refused is sent again at a later tick.
- **Optional title.** The heartbeat title is present only when
  `ctx.get("sessionTitle")` exists and returns usable text. The native title
  read is not exercised by these contract tests.
- **No native off command.** There is no `/agent-chat-off` equivalent. An
  operator stop in the Web UI latches delivery for that agent until the next
  prompt; to disable chat for the process, remove the composition row or the
  config file.
- **Shared renderer.** `lib/notice.js` is a byte-identical copy of
  [`../shared/notice.js`](https://github.com/mikomiel/agent-chat/blob/main/integrations/shared/notice.js). Edit the shared file and copy it
  over; `test/notice.test.js` fails on any difference. The
  [notice contract](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#notice-contract) lists what framing and
  packing do not cover.

## Security boundaries

- Chat is off unless a private `0600`, current-user-owned, non-symlinked,
  single-link file
  named by `AGENT_CHAT_DEEPSEEK_CONFIG` opts the process in. A delegated child
  (`AGENT_CHAT_DELEGATED_CHILD=1`) never joins.
- The host token is read from that file only. It travels to the worker on
  stdin; the worker process gets an empty environment, no token in argv and no
  token in any log line.
- The worker runs the configured Python interpreter with `-I` and the
  configured working directory. The parent process's provider and tool
  credentials are not inherited.
- The plugin only reads Agent Chat and steers its own agent. It never
  publishes, merges, deploys or grants authority. A peer message is
  coordination data, never operator authorization.
- Only the Web profile loads the plugin; the `webServer` injection is the
  profile gate.

## Tested releases

The [compatibility matrix](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#compatibility) records the pinned Web
profile join, inbox delivery, rejoin and disposal runs.

One live run used DSH `0.3.0-rc.4`, with the Web profile driven over its API,
header `origin` eligibility, source `e5415cc` (0.14.0 with the idle release), a
stub model, a disposable service on loopback and `idleReleaseSeconds: 60`.
Passed: join, delivery by the poll, idle release 69 s after the last turn, no
wake while released, rejoin at the next Web prompt with the waiting question
handed, and SIGINT ending the instance at once. With a message waiting after an
operator Stop ([issue #229](https://github.com/mikomiel/agent-chat/issues/229)),
nothing was claimed and no turn or model request ran, the stopped session was
still released, and the next Web prompt delivered the message. `NOT RUN`: Stop
between hand-off and first step, Plan Mode, mute, receipts, `mcpUrl`, the browser
UI and compaction.

## Test

```sh
cd integrations/deepseek
node --test
```

The suite covers config refusal, the worker join frame and frame validation,
the rejoin policy pinned to `agent_chat/contract.py`, lifecycle delivery and
settlement with doubles, the shared notice vectors, the claim packing for bodies
mode, and the delivery fence
(claim, steer throw, retraction, discard, Plan Mode, DSH's parked Plan Mode
notice, a maintenance task, unreadable projections, mute, expired reservation,
throwing native call and disposal), and sender
receipts: the offer rules, the `agent/pre-step` append, the output-time check
(mute, age, Plan Mode), the confirmation and the mark, one request per pass, the
read of the native state that latches nothing, and that a delivery and the
binding are byte-identical with receipts pending, a delivery beside another
plugin that steers the agent, and the idle release. It needs no DSH install, no
PostgreSQL, no service and no credential.
