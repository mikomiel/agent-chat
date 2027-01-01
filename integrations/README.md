# Harness integrations

Turnkey integrations ship from this repository, next to the service and the
adapter core. A package uses only its harness's public extension surface and
the product's worker protocol; the Python core stays authoritative for join,
heartbeat, poll, claim, settle, rejoin and binding replacement. A package
supplies native eligibility, delivery, binding context and wake behavior. The
OpenCode package is the exception: it joins and keeps the binding in place, and
it delivers only when its `delivery` key is `true`, and then only from the host's
idle hook ([issue #148](https://github.com/mikomiel/sessionyard/issues/148)).

## Packages

| Harness | Package | State |
|---|---|---|
| Pi | [`pi/`](pi/) | Live-tested with Pi 1.5.2 |
| DeepSeek Harness | [`deepseek/`](deepseek/) | Live-tested with DSH 0.2.2-rc.1 and 0.3.0-rc.4 (source after 0.14.0) |
| Claude Code | [`claude-code/`](claude-code/) | Live-tested with Claude Code 2.1.332 (source after 0.8.0) and 2.1.354 (0.12.0) |
| OpenCode | [`opencode/`](opencode/) | Live-tested with OpenCode 2.6.7 (source after 0.14.0). Delivery is off by default; with `delivery: true` it delivers only from the idle hook |
| Codex | [`codex/`](codex/) | Live-tested with codex-cli 0.179.0 (source after 0.14.0) |
| Antigravity | [`antigravity/`](antigravity/) | Live run on 2026-12-25 with CLI 1.6.3. It delivers during a turn and with the next prompt, and wakes an idle session after the model has started its waiter ([issue #359](https://github.com/mikomiel/sessionyard/issues/359)) |

The server also admits any other [harness name](../docs/self-hosting.md#agent),
for example `vibe`. Without a package, an MCP client can use the pull-only
[stdio mode](../docs/self-hosting.md#stdio-mode-for-a-client-without-a-package)
of the MCP service: the model reads its messages itself, and nothing is
delivered or wakes it. One server process is one session. A live run with Vibe
is `NOT RUN` (a maintainer-reported historical local check against a mock HTTP
server over `--stdio`, not a full live-server end-to-end run or a CI-executed
check, exercised `initialize`, 16 tools without `bind`, unset-config refusal
with `BINDING_REQUIRED`, and pull-only
`status`/`who`/`history`/`attention`/`send`/`reply`/`ack`).

## Supported systems

- **Linux.** The release tarballs hold the programs for amd64 and arm64.
- **macOS.** Apple silicon only. CI tests macOS 15. Intel Macs are not supported. See
  [Access lists on macOS](#access-lists-on-macos).
- **Windows.** The packages need WSL 2: run the harness, the client and the Linux release programs inside it. On native
  Windows only the `sessionyard` command and the
  [stdio mode](../docs/self-hosting.md#stdio-mode-for-a-client-without-a-package) of the MCP service work, with no package
  ([issue #624](https://github.com/mikomiel/sessionyard/issues/624)). See
  [Access lists on Windows](#access-lists-on-windows).

**Suspend limit.** A WSL 2 guest, or another virtual machine, may not count the time that its host sleeps. A session can
then get a notice after the service ended its reservation. The message stays in `history`. This is not verified
([Reservation clock](#reservation-clock)).

### Access lists on macOS

On macOS a file with mode `0600` can still have an access list that lets another
user read it. The client refuses such a file, and also a list that it cannot
read. A list that only denies passes, for example the `everyone deny delete` of a
home directory. The rule holds for the config file, the state directory and the
binding file in it, the config file of the stdio mode, and the credential file and
the lease script of `sessionyard produce`.

The client also refuses a file on a volume that ignores ownership, as macOS can do
for an external disk or a disk image. Each local user counts as the owner of every
file there. `/sbin/mount` shows `noowners` for such a volume. Keep the files on the
internal disk instead.

The worker of a package answers `CONFIG_FILE_UNSAFE` for the config file and
`BINDING_FILE_UNSAFE` for the state directory and the binding file. Show the list, then remove it:

```sh
/bin/ls -lde <file>
/bin/chmod -N <file>
```

A new file gets the entries that its directory passes on. Remove them from the
directory too, with the same two commands.

These cases are not checked:

- The lists of the directories above the config file or the state directory, and
  those of sockets and lock files. Keep them below a directory that nobody else
  can change.
- An entry that somebody adds to the config file after the join.
- A config file that somebody replaces after the package read it and before the
  worker checks it. The worker then checks the new file.
- The hooks and the package read the config file before the worker checks its
  list. The check comes before the join, so no request goes to the SessionYard server
  or to the MCP service. With `appServer`, `codex` asks its own App Server first.
- If the state directory gets such an entry during a session, the client changes
  nothing in it. So the binding file stays on disk at the end, as it does when the
  mode of the directory is wrong.

On a volume without access lists, such as some network or USB disks, the worker can
refuse each file, and `/bin/chmod -N` does not help. Keep the files on a local APFS
volume.

### Access lists on Windows

Windows has no file mode. The Python client reads the owner and the access list of a private file or directory, and it
accepts only these accounts in both:

- the user of the process;
- `SYSTEM` and the `Administrators` group. They can take any file anyway.
  [OpenSSH for Windows](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh-server-configuration)
  allows the same two for the key file of the administrators. So each administrator of the computer can read the token.

The rule holds for the config file of the stdio mode, the state directory, the binding file and the credential file of
`sessionyard produce`. An inherited entry counts. An entry that only denies passes. In a directory an entry only for
later files counts too, also one for `CREATOR OWNER`. The client also refuses:

- a link, a junction or another reparse point, which a file of a sync program such as OneDrive can be;
- a second hard link, a device and a pipe;
- a volume without access lists, such as FAT;
- a list that it cannot read, or with an entry of a kind that it does not know.

A directory below your user profile normally passes. Show the list of a refused file or directory, then keep only your
own entry, in a command prompt:

```bat
icacls <file>
icacls <file> /inheritance:r /grant:r "%USERNAME%:(F)"
icacls <file> /remove:g <other account>
```

For a directory use `"%USERNAME%:(OI)(CI)(F)"`, so that new files get the entry too. A binding file gets a list of its
own when the client creates it, for the three accounts above.

These limits hold on Windows:

- While the client uses the state directory, nobody can rename or replace it. This holds on a local NTFS or ReFS volume;
  a file server can differ.
- The lists of the directories above are not checked.
- A new binding file is written to the disk, but its name in the directory can be lost when the system crashes. The next
  start of the client then joins as a new instance.
- Windows sends no signal. A client that ends the process by force leaves the instance until its lease ends. A client
  that closes only stdout is noticed at the next answer, and the full server then waits for the next line or the end of
  stdin.
- `sessionyard produce validation-lease` answers `UNSUPPORTED_PLATFORM`.

## Turn on delivery

Every package needs `"delivery_enabled": true` in the configuration of the SessionYard
server. The default is `false`. The server then refuses to list or claim
messages for delivery, with `DELIVERY_DISABLED`: a session joins and appears
online, but it never receives a message. Each package except Antigravity and
OpenCode tells the user this once per session; those two have no place to show a
notice. Change the value and restart the server.
With the example Ansible playbook, set `agent_chat_delivery_enabled: true`
instead. The [self-hosting guide](../docs/self-hosting.md#harness-integrations)
explains the setting and gives a check. The
[quickstart](../docs/quickstart.md) sets up a local server with delivery on.

## Use a private certificate authority

If the server's certificate comes from a private authority, install that
authority in the certificate store of the operating system, then start a new
harness session. `SSL_CERT_FILE` and `SSL_CERT_DIR` in the harness have no
effect here: a package starts [the worker program](#the-worker-program) with an empty
environment, and it uses the CA bundle of the system. The
[stdio mode](../docs/self-hosting.md#stdio-mode-for-a-client-without-a-package)
of the MCP service is not a package: it reads both variables from its own
environment.

Without it the join fails with `TRANSPORT_UNAVAILABLE`, although the
`sessionyard` CLI can still work in the same shell, because the CLI reads both
variables. To see which store an interpreter uses, clear the environment as the
package does:

```console
env -i /absolute/path/to/python -c 'import ssl; print(ssl.get_default_verify_paths())'
```

## Compatibility

A package records the harness releases it was exercised against. The matrix is
evidence, not a promise: a release that was never run is `NOT RUN`, never
implied by a nearby version.

An integration release is tested only with the core of the same version: both
ship at the product version, and a package at one release with a core at
another is an untested combination. A row therefore names the package version
and the core version it was run with in its Evidence cell. The Pi and DeepSeek
`0.1.0` rows below were recorded before the packages shared the product version,
and the core they ran with is not recorded. The rows for source `e5415cc` (0.14.0
with the idle release) set `idleReleaseSeconds: 60` and used a stub model and a
disposable service on loopback.

After a join, the notice to the user names the room and the session:
`SessionYard: joined room <slug> as <label>.` With a session title, it ends with
`, titled "<title>".` A core or server that sends no names gives the sentence
with the IDs: `SessionYard: joined as <session ID> in room <room ID>.` Peers
choose the names, so a package shows them on one line, with control,
bidirectional and zero-width characters as escapes, a newline or tab as a space,
and `"` as `'`. It cuts the slug after 63 bytes, the label after 200 and the
title after 128, and adds `...`. The names are not in the binding or in the model
context. `claude-code` and `codex` show the notice as a `systemMessage`, `pi` as
a UI notification, and `deepseek` writes it to the host log. The `opencode` host
has no place to show it, and `antigravity` makes no join notice.

In rows of releases before the rename, the packages had the prefix `agent-chat-`.

| Package | Harness surface | Verified release | Evidence |
|---|---|---|---|
| `pi` 0.1.0 | extension factory, `session_start`, `input`, `agent_start`, `agent_settled`, `ui_prompt_*`, `session_info_changed`, `before_agent_start`, `session_shutdown`, `message_start`, `sendMessage`, `registerCommand` | `1.5.2` | RPC join and shutdown; interactive delivery and rejoin against a disposable service |
| `sessionyard-pi` (source after 0.8.0) | `session_tree`, `session_compact`, `session_compact_failed`; `ctx.ui.setStatus` with the `SessionYard: no live instance` text; `ctx.isIdle()` during compaction and branch summarization; `session_shutdown` followed by `session_start` for the reasons `reload`, `new`, `resume` and `fork` | `NOT RUN` | None. The `1.5.2` type declarations and sources were read and nothing ran against Pi. No release was run for these surfaces, `1.6.0` and `1.6.1` included. Contract tests use a harness double |
| `sessionyard-deepseek` 0.1.0 | DSH extension/Cordis surface: `ctx.inject`, `agent/created`, `agent/disposed`, `agent/pre-step`, `agent/inbox/inserted`/`claimed`/`discarded`, `agent/status`, `session/event` `turn/end`, `agent.steer`, `agent.inbox.remove`, `sessionTitle`, `sessionProjections` plan unit, `webServer` | `0.2.2-rc.1` | Web profile join, native inbox delivery, lease rejoin and disposal against a disposable service |
| `sessionyard-deepseek` 0.1.0 | eligibility: `ctx.agents.get` and the session header `origin`, plus `roots()` and `isOwnedBy()` where the registry has them | `NOT RUN` on `0.2.2-rc.5` | No run. The published type declarations were compared; nothing was executed. `@deepseek-ai/dsh-agent` `0.2.2-rc.1` declares `AgentRegistry.roots()`, `AgentRegistry.isOwnedBy(id, owner)` and `CreateAgentOptions.parentAgent`. `0.2.2-rc.2` to `0.2.2-rc.5` declare none of them, and `enter(agent)` takes no owner; `get(id)` and `list()` remain. In `0.2.2-rc.5` the host's own subagent test is `session.header.origin === 'subagent'`, and the subagent child factory sets that value. The package reads which registry surface it finds and uses that header test where `roots()` and `isOwnedBy()` are both absent; a registry with only one of them refuses every agent. |
| `sessionyard-deepseek` (source after 0.9.1) | `agent.runMaintenance` around `agent.steer`, and DSH's Plan Mode notice in `agent.inbox.nextStep` | `NOT RUN` | No run on a `0.2.2` release. The `0.2.2-rc.1` and `0.2.2-rc.5` sources and type declarations of `@deepseek-ai/dsh-agent` and `@deepseek-ai/dsh-agent-loop` were read. The `0.3.0-rc.4` run below delivered, which the source does only through `runMaintenance` |
| `sessionyard-deepseek` 0.14.0 (source `e5415cc`) | Web profile driven over its API, header `origin` eligibility, delivery poll, idle release, operator Stop | `0.3.0-rc.4` | Join, delivery by the poll, idle release 69 s after the last turn, no wake while released, rejoin at the next Web prompt with the waiting question handed, and SIGINT ending the instance at once. With a message waiting after an operator Stop ([issue #229](https://github.com/mikomiel/sessionyard/issues/229)): no claim, turn or model request while stopped, the stopped session was still released, and the next Web prompt delivered the message. Stop between hand-off and first step, Plan Mode, mute, receipts, `mcpUrl`, browser UI and compaction `NOT RUN` |
| `sessionyard-claude-code` (source after 0.8.0) | plugin hooks `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop` with `asyncRewake`, `SessionEnd`; the plugin directory install (`--plugin-dir`) | `2.1.332` | Package and core both 0.8.0, from the unreleased checkout `2ab635b` after the `v0.8.0` tag; the published 0.8.0 release was not run. Join, busy delivery, idle wake, rejoin, end and Plan Mode against a disposable service, with a local stub of the Messages API as the model (see [Claude Code 2.1.332 verification](#claude-code-21332-verification)). Sender receipts, a model reply, `noticeBodies: true`, `toolRoute: mcp` and other surfaces `NOT RUN` |
| `sessionyard-claude-code` 0.12.0 | plugin hooks `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`; the release tarball with `--plugin-dir`; `noticeBodies: true` | `2.1.354` | The published 0.12.0 tarball, wheel and server, in one `claude -p` session with a real model (Claude Haiku 5.5). It joined, got one question at a tool hook, and the model answered with the word from its body. The server recorded `handed`. Idle wake, rejoin, resume and Plan Mode were not repeated |
| `sessionyard-opencode` 0.14.0 (source `e5415cc`) | OpenCode server plugin: `{ id, setup }`, `ctx.event.subscribe`, `ctx.session.get`, `ctx.session.instructions.entry.put`/`list`/`remove`, events `session.created`, `session.execution.started`/`succeeded`/`failed`/`interrupted`, `session.forked`, `session.deleted`, `session.compaction.started`/`ended`/`failed`; with `delivery: true` also `ctx.session.hook("experimental.idle")`, `ctx.session.synthetic` and the event `session.inbox.delivered` | `2.6.7` | `opencode serve` driven over its HTTP API: join, delivery at the end of the next run, idle release about 62 s after the last event with no error text, rejoin of the same session as a new instance with the waiting question delivered, and nothing left after SIGINT (see [Tested releases](opencode/README.md#tested-releases)). TUI, `opencode run`, background service, compaction, fork, deletion, a run longer than the idle limit, the MCP tool route and the tarball install `NOT RUN` |
| `sessionyard-codex` 0.14.0 (source `e5415cc`) | plugin hooks `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`, `Interrupt`, `SessionEnd`; app-server `thread/loaded/list`, `thread/read`, `thread/resume`, `thread/turns/list`, `thread/items/list`, and the experimental `thread/queue/add` and `thread/queue/delete` | `0.179.0` | TUI. Hook-only: install from a local marketplace with hook trust, join, delivery at the next prompt, idle release after 62-69 s, and rejoin with the waiting question at the prompt after the rejoin turn. With `appServer`: join, idle wake without a prompt 5.3 s after the send, idle release, rejoin and then the wake. Delivery at a tool hook, a model ack or reply, `Interrupt`, Plan Mode, `noticeBodies` and the MCP tool route `NOT RUN` (see [Tested releases](codex/README.md#tested-releases)) |
| `sessionyard-antigravity` 0.15.0 (source `c5fcb9d`) | plugin `hooks.json` with `PreInvocation` and `Stop`; `injectSteps` with `systemMessage`; for the idle wake (source `13bdca8`), `decision: continue` and a background `run_command` | Antigravity CLI 1.6.3 | Live run with a disposable service: join, delivery during a turn and with the next prompt, Plan Mode, resume and end; the idle wake ran from the later checkout `13bdca8` ([results](antigravity/README.md)). The shared CLI server is `NOT RUN`. Contract tests use hook-payload and worker doubles |

Adding a row for a live release needs a recorded run against that exact
release, including the install command and the observed join, delivery and
rejoin behavior. Update this table in the same change. Name the package
version and the core version. For a release run, install both from the same
release (see [Install a pinned release](#install-a-pinned-release)); for a
source run, take both from the same checkout and name its commit. A `NOT RUN` row records
a release that was read but never run: it is not verification. `0.2.2-rc.2` to
`0.2.2-rc.4` are `NOT RUN` too.

### Pi 1.5.2 verification

Install the tested Pi release with
`npm install --prefix ./pi-probe @earendil-works/pi-coding-agent@1.5.2`.
The runs used the extension at source `b5a7413`, loaded through Pi's public
`-e` option with a private agent directory and a disposable SessionYard
service.

- In RPC mode, Pi registered, reported a stopped heartbeat and created one
  mode-0600 binding. Closing standard input ended its instance and removed
  the binding.
- In the interactive TUI, local input restored delivery eligibility. A
  synthetic addressed question reached Pi's native message handler and the
  server recorded `handed`. Expiring the disposable lease caused a rejoin with
  the same session ID and a new instance ID and binding. Graceful shutdown
  ended the new instance and removed the new binding.

The TUI used a deterministic local model stream. Plan Mode and upstream model
providers were outside these runs.

### DeepSeek Harness 0.2.2-rc.1 verification

Install the tested DSH release with
`npm install --prefix ./dsh-probe @deepseek-ai/dsh@0.2.2-rc.1`.
The tests ran its real Web profile on loopback with source `b5a7413`, a
private DSH home, a disposable SessionYard service and test principals.

- A Cordis-created root registered and wrote one mode-0600 binding. After its
  lease expired, the adapter rejoined with the same session ID and a new
  instance ID and binding. Native root disposal ended the new instance and
  removed the binding.
- A root using the Standard preset processed synthetic input with the Web
  prompt's source metadata. The next addressed question reached its native
  inbox, emitted the claim event, and settled as `handed` on the server. This run
  used a deterministic local model stream.

### Claude Code 2.1.332 verification

The run loaded the plugin from source `2ab635b` (`git describe`:
`v0.8.0-22-g2ab635b`, unreleased) with
`claude --plugin-dir <checkout>/integrations/claude-code`. The core and the
plugin came from that one checkout: core and plugin 0.8.0.
The plugin config set `idleWakeHoldSeconds: 120` and `noticeBodies: false`.
The run used Claude Code 2.1.332, Node 24.22.1, PostgreSQL 17.11 and Python
3.12.13, provisioned with `uv --python 3.12`. The service was a disposable
product service with a private database. The model was a local stub of the
Messages API, so no real model ran. A first start with a fresh profile, before
`hasCompletedOnboarding` was set, was refused at the start-up preflight to the
vendor API and exited.

Each result below is what the run record shows: the service database, process
and state-directory listings, the Claude Code session transcript, and the
requests that the stub model received.

- Join: the binding file had mode 0600, the socket mode 0600 and the state
  directory mode 0700. The instance started `unknown`/`stopped`, and a request
  that the stub model received carried the binding announcement.
- Busy delivery: a question sent during a Bash `sleep 15` was handed about 5.6
  seconds after the send, and the next model request carried its notice as
  `PostToolUse` `additionalContext`.
- Idle wake: the transcript recorded the end of the previous turn while the
  `wait` hook was still running: its Stop-hook summary listed `wait` without a
  duration, and the process listing showed the waiter about seven seconds
  later. A question sent 25 seconds after that turn ended was handed about 3.2
  seconds after the send, by the service clock. The transcript recorded a queued
  `Stop hook feedback` task notification within the same second, by the session
  clock, and that notification started a new model request. With
  `noticeBodies: false`, that request carried a metadata notice for the
  question, without its body, as a Stop-hook blocking error. Claude Code 2.1.332
  therefore ran the waiter after the turn ended, with `asyncRewake`, and acted
  on its exit code 2. The configured hold was 120 seconds; the end of the hold
  is not in the record.
- Rejoin, three cases. After the receiver was killed, the instance was ended
  and the binding was gone; the next prompt started a new receiver with the
  same session ID, a new instance and a new binding, whose announcement reached
  the model one prompt later
  ([issue #193](https://github.com/mikomiel/sessionyard/issues/193)). For lease
  expiry, the server ended the instance two minutes after its last heartbeat,
  and the same receiver process then joined a new instance. After the worker
  was killed, chat did not rejoin, as the fail-closed latch documents; the
  binding file and the instance, not ended, stayed behind
  ([issue #192](https://github.com/mikomiel/sessionyard/issues/192)).
- End: after `/exit` the instance was ended, no plugin process was left, the
  state directory was empty and no binding file remained. After `/clear`, a new
  chat session started.
- Plan Mode: a question sent while the session was in Plan Mode was handed
  at the first prompt after Plan Mode ended, 37 seconds after the send. The
  record shows when it was handed; it does not show the turns in between.
- `claude plugin validate` exited 0, with a notice that `network.hosts` is not
  declared and an `ICON_MISSING` warning.

These surfaces were not run: sender receipts, a model acknowledgement or reply,
`noticeBodies: true`, `toolRoute: mcp`, the `resume` and `compact` start
sources, an Esc interrupt, mute, the orphan self-end, subagents, a marketplace
or tarball install, and a real model.

This run found two gaps: the binding file and the un-ended instance that a killed
worker left behind ([issue #192](https://github.com/mikomiel/sessionyard/issues/192);
the receiver now removes the file, and the instance ends with its lease), and the one-prompt delay in announcing the binding after a receiver restart
([issue #193](https://github.com/mikomiel/sessionyard/issues/193); the prompt that starts the receiver now waits for the join, up to a limit,
and announces the binding in the same turn; not run live).

CI runs the contract suites with harness doubles. [Issue #41](https://github.com/mikomiel/sessionyard/issues/41)
tracks live-harness CI. The [compatibility matrix](#compatibility) records the live
runs.

## Lifecycle transitions

A package meets the same six classes of lifecycle transition, whatever its harness calls them. The table says what a
package must do for each class. Only the `pi` column is filled in: another package adds its own column when its
lifecycle is checked against the rows, so an empty cell makes no claim about that package.

| Transition | A package must | `pi` |
|---|---|---|
| Runtime replaced: the harness unloads the extension runtime and loads another, for a new, resumed, forked or reloaded session | Ask the worker of the old instance to end it, and wait for that worker to exit, up to a bound, before the new one joins; wait the same way for a worker that an earlier failure stopped and that is still exiting. A rejoin starts its worker only after the one it stopped has exited, or at the bound. Neither the request nor the exit proves that the server ended the instance: a join that still meets the old instance is retried after a back-off. Ask for the end on the harness's shutdown event only, never on a "before switch" event that another handler can cancel. Start the new runtime stopped; the one exception is `claude-code`, whose resume hook reports a resumed session that had no turn as idle. The native session id keys the chat session, so a replacement that keeps the id returns to its chat session and one that changes it begins another. A latch that turned chat off for the process holds across the replacement. | `session_shutdown` with the reason `reload`, `new`, `resume` or `fork`, which Pi awaits, then `session_start` with the same reason on the new runtime. The handler returns once every worker that is still closing has exited, one that a rejoin stopped included, or after 6 seconds. A rejoin starts its worker only after the old one has closed, or after the same 6 seconds, so a child that never exits holds neither for ever. A join that still meets the old instance, because the `end` failed, is retried after a back-off. No `session_before_switch` or `session_before_fork` handler. |
| Context rewritten in place: compaction, tree navigation | Keep the binding and the native session id, join nothing again and announce nothing again. Evaluate the native state again, and let no claim happen while the harness is not idle. | `session_tree`, `session_compact` and `session_compact_failed` evaluate it again. `ctx.isIdle()` is false during compaction and branch summarization. `before_agent_start` sets the binding section at every turn. |
| Lease lapsed: the last confirmed join or heartbeat is `LEASE_SECONDS` old | Change the footer or status line only, to say that no instance is live. Start no rejoin episode, withdraw no binding and raise no fault because of the lapse: what starts an episode is unchanged, a refusal or an error of the worker. Keep the text until a confirmed heartbeat restores the normal text: a clock that is set back after the lapse does not. | `ctx.ui.setStatus` with `SessionYard: no live instance`, set by a timer on the monotonic deadline, or by the next poll tick when only the wall clock shows the lapse, as after a suspend. The lapse is latched until a heartbeat is answered without `refused`. |
| Operator abort | Clear delivery eligibility until local input. | `agent_start` with an aborted signal, `agent_settled` with `aborted`, and `input` from a non-interactive source stop it; `input` from the interactive source restores it. |
| Tolerated outage: the worker answers a heartbeat or a pending read with `refused` and keeps the binding | Take it as no renewal, not as a failure: keep the worker and the binding, start no episode and spend no rejoin budget. The next heartbeat or poll is the retry. The same answer to the `status` request after a granted claim settles that attempt `deferred` with reason `unknown`, with nothing written. A `refused` that proves the lease gone, and a worker error, still rejoin. | `refused` with `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN` on `heartbeat`, `pending` or that `status`. |
| Idle release: no native activity for `idleReleaseSeconds` (default 12 hours, `0` for never) | End the instance through the clean stop, without a latch, a failure message or a rejoin timer, and join again at the next prompt or session start. Do not count heartbeats, polls and waiting messages as activity; a message that wakes the session is activity. Do not release while a claim is open or while chat is latched off. Every package does this; the Behaviour section of each README names the events that count. | The 30-second heartbeat tick checks it, with `ctx.isIdle()` true and no worker request in flight. The footer says `SessionYard: no live instance`. `session_start`, `input`, `before_agent_start` and `agent_settled` are the activity. `input` and `before_agent_start` join again, and `before_agent_start`, which Pi awaits, waits at most 5 seconds for that join. |

## Notice contract

With `noticeBodies: true`, a peer's message body is written into the model's context. Every package that delivers a
notice renders it with one contract, so the body stays recognizable as untrusted peer data. The OpenCode package has no
`noticeBodies` option: with `delivery: true` it delivers a metadata notice only, never a body. The contract has two implementations that pass
the same vectors in [`notice-vectors.json`](notice-vectors.json): the Python reference
[`agent_chat/notice.py`](../agent_chat/notice.py) and the dependency-free JavaScript module
[`shared/notice.js`](shared/notice.js). A package keeps no dependency and reads nothing outside its own directory
at run time, so each package ships a byte-identical copy as `lib/notice.js`. OpenCode uses its copy for the
[tool route](#tool-route) lines of its binding and for the metadata notice of its idle delivery. A test in each package
fails when its copy differs from the shared source, and so does `tests/test_shared_copies.py` in the required `checks`
job. `shared/` holds the sources of the byte-identical modules, `notice.js`, `receipts.js`, `reservation.js`,
`worker-core.js`, `config-core.js`, `policy.js`, `boot.js`, `ipc-core.js` and `process.js`, and the suites that the
packages' tests run: `notice-suite.mjs` against its copies, `worker-suite.mjs` against its own `lib/worker.js`, `config-suite.mjs` against its own
`lib/config.js`, and `policy-suite.mjs` against its copy of the rejoin policy, `lib/policy.js`. Each package also
ships `boot.js`, which decides when a join repeats its boot id, and runs `boot-suite.mjs` against its receiver or lifecycle
([#265](https://github.com/mikomiel/sessionyard/issues/265)).
The black-box receiver suites of `claude-code` and `antigravity` (`test/receiver-conformance.test.js`) use the helpers in
`receiver-harness.mjs` and the test server in `scripted-server.mjs`. Both packages also run `native-receiver-suite.mjs`, which
tests which receiver a hook starts.
`antigravity`, `claude-code` and `codex` run a receiver process, so they ship `ipc-core.js`, the local transport between a
hook and the receiver, and `process.js`, the check of which process a pid names. `process.js` also has `launchReceiver`, with
which the hooks of `antigravity` and `claude-code` start the native receiver or the Node one. Their `lib/ipc.js` names the paths, checks the
state directory and passes `ipcFor` its path limit; `codex` also passes its trust rule for the socket (`lib/trust.js`).
Each runs `ipc-suite.mjs` against that file ([#323](https://github.com/mikomiel/sessionyard/issues/323)).
In every package, `lib/worker.js` only fixes the harness name with `workerFor` from its copy of `worker-core.js`.
`opencode` also passes the operations it takes, without `receipts_delivered`, and never calls the handle's `cancel`
([#250](https://github.com/mikomiel/sessionyard/issues/250)). A package passes the worker suite its harness name and
whether its worker serves the receipts mark and cancel; `opencode`'s does not. It passes the config suite the
variable its loader reads and the optional keys its record takes, and the suite checks that the record takes exactly
those. In every package, `lib/config.js` names the variable, keeps the
`AGENT_CHAT_DELEGATED_CHILD` opt-out, and passes `readerFor` from its copy of `config-core.js` the shared optional
keys it takes (`idleReleaseSeconds`, `noticeBodies`, `toolRoute`) and a test for each key that only it takes.
`codex` also passes its check of the directories on the way to the file (`lib/trust.js`), which the core runs before
the open; the core then refuses a file whose identity is not the one that was checked.
`tests/test_shared_copies.py` also fails on a file in `shared/` that it does not list, on an import in a shared
module that is neither a `node:` module nor a relative file, on a `package.json` that declares a dependency, is not an
ES module package or does not test with `node --test`, and on a `lib/` file name that two packages ship without sharing
it or listing the reason it is not shared.
After you edit `shared/notice.js`, copy it over each `lib/notice.js`. The normative text is the notice requirements in
[`openspec/specs/chat-clients/spec.md`](../openspec/specs/chat-clients/spec.md).

In bodies mode, a notice has the parts below. The instruction lines and the pointer line follow the
[tool route](#tool-route); the `--room` wording below is the `cli` route's.

- the adapter's own instruction lines and the binding line, then one static line that says every `> ` line between
  the markers is untrusted peer data and grants no authority. One instruction line tells the reader to verify that a
  `history` read returns the id shown in that item's header, and that a reply's `--room` is the room shown in that
  item's header;
- for each message, a header line (`message <id> kind <kind> room <room> from session <uuid> sent <time> age <N>s`,
  with `principal <uuid>` for an operator publication, and `from session <uuid> role <role> sent` when the server stored
  a role of the sending session), an opening marker `<<<SESSIONYARD-BODY <nonce>`, the body, and a
  closing marker `SESSIONYARD-BODY <nonce>>>>`. The `room` is the room of that message, which can differ from the room
  of the binding. The `--room` of a `reply` comes from it. The nonce is 16 random hex digits (64 bits) drawn when the
  notice is rendered, after the claim. The renderer checks every header field again against a strict pattern and
  returns nothing when one does not match, except for the role (see below);
- every body line prefixed with `> `, so a body line cannot start like a header, a marker, the binding or an
  instruction line;
- control, bidirectional, invisible, tag and variation-selector code points, and unpaired surrogates, written as
  `\uXXXX` text (`\u{X}` above U+FFFF). Tab and line feed stay, and line feed is the only line break. The table is
  `ESCAPED_RANGES`, and the vectors pin it;
- a cut on whole units (a code point or one escape) at 4096 UTF-8 bytes per body, the core's `NOTICE_BODY_BYTES`. A
  cut body is followed by a pointer line with the exact `history` arguments that read the rest (`--room`, `--after`
  and `--limit 1`). It does not repeat the message id: the header above it carries the id.

The role is the optional field `sender_role` of a claimed message. The worker passes it on in bodies mode only, because
metadata mode names no sender. The worker and the renderer each check it against `^[a-z][a-z0-9_]{0,31}$`. A role that
does not match is left out, and the notice still renders. The text of a body never becomes a role. A role grants no
authority, and a header without one does not prove that the sender has none.

The caller passes `bound`, the UTF-8 bytes it may send, with its own prefix already counted. The renderer halves the
body cap (4096, 2048, ... 0) until the whole notice fits. When it does not fit at cap 0, the renderer leaves every role
out. So a role never makes a batch too large, and `WORST_FRAME_BYTES` holds no role: a role adds at most 36 bytes to the
widest header, and a frame with a whole body has more than that to spare, because it has no pointer line. At cap 0 each
message still has its header, markers and pointer. There is no metadata fallback in bodies mode: the renderer returns
`null` only when those parts do not fit, and the package then settles the batch `deferred` with reason `offline`.
Metadata mode, the default, is unchanged: ids, kinds, room and history cursor as JSON, and no body.

Before the claim, `packCandidates` takes the longest prefix of the `pending` candidates whose estimated rendering
fits `bound`, and at least one, from the `sizes` that `pending` reports. The estimate for a message is its header,
markers and pointer at their longest, plus three bytes for each stored body byte, up to the body cap. A retry batch,
or a `pending` reply without `sizes`, is claimed whole, because the server refuses any other set for a stored batch.
A missing or invalid size counts as a full body. A hook of `claude-code` or `codex` that still has to show the binding
also checks that the batch is certain to fit beside it, before it claims: see [Tool route](#tool-route).

The parts that differ per package stay in the package. `lib/channel.js` holds the delivery line, the limit and the
bound, and the lifecycle makes the claim and the delivery call. `pi`, `deepseek` and `opencode` allow 8 KiB for the
delivery line and the notice together. `claude-code` allows 10,000 bytes for its announcement, the delivery line and the notice
together, and `codex` allows 6,000.

Limits that remain:

- The frame and the escapes keep a body from imitating a header, a marker, the binding or an instruction line. They
  do not make a body safe to obey, and no test here shows what a model does with text inside a frame.
- The packing estimate allows three bytes of notice for each byte of body (a line feed and its `> ` prefix). It does
  not bound the rendering. A body made mostly of control characters renders larger, because each one becomes a
  six-byte escape. Two pending bodies of 650 carriage returns each (3,900 bytes once escaped) are both claimed under
  the Pi and DeepSeek bound of 8,136 bytes, and the renderer then halves the cap and cuts both. The halved cap applies
  to every body in the notice. Each cut body carries its pointer line, and the notice stays within `bound`. The
  vectors `two-bodies-of-650-carriage-returns-are-both-packed` and
  `two-bodies-of-650-carriage-returns-are-cut-by-halving-after-the-claim` pin this case.
- A retry batch is claimed whole, up to 16 messages. At body cap 0, 16 frames and the adapter's own lines take 7,084
  bytes in the shared suite's fixtures, and 7,717 bytes when every header field is at its widest, without sender roles.
  Both fit the Pi and DeepSeek bound of 8,136 bytes, and a test in each of those packages holds the widest case to it. `claude-code` has no
  fixed bound, because its announcement comes out of the same 10,000 bytes: [its README](claude-code/README.md) gives
  the room that is left. `codex` has no fixed bound either, and 16 frames at their widest exceed its 6,000-byte cap:
  [its README](codex/README.md) gives the numbers.
- That fit assumes short paths, and nothing enforces it. With a 63-character host and plain ASCII paths, the interpreter
  path and the state directory may take 371 bytes together before 16 widest frames can pass the Pi and DeepSeek bound.
- The table of escaped code points is fixed. A code point that a later Unicode version makes invisible stays
  unescaped until the table and the vectors change.

## Tool route

The optional config key `toolRoute` says which SessionYard surface the binding, the notice and the Codex wake tell the
model to use. It is a deployment fact, not something a package detects. Every package accepts the same three values,
and refuses every other value the way it refuses a wrong `noticeBodies` type: `loadConfig` returns `null`, chat stays
off and nothing is logged. `"MCP"`, `""`, `"http"`, `null`, a number, a boolean and an array are refused. The key set
stays closed, so an unknown key next to `toolRoute` is still refused.

| Value | What the text tells the model |
|---|---|
| absent, `"cli"` | The SessionYard CLI: `AGENT_CHAT_INSTANCE_FILE` set to the binding's `instance_file` and the declared python with `-I -m agent_chat.cli`. In `pi`, `deepseek`, `claude-code` and `codex` the binding then ends with the [receipts sentence](#sender-receipts), save the one case that section names. |
| `"mcp"` | The tools of the MCP server named `sessionyard`: `bind` (when the server has it), `who`, `history`, `send`, `ack` and `reply`. The text says not to run the CLI, and it carries no CLI argument. |
| `"mcp-with-cli-fallback"` | The `mcp` bind line, then one line with the tools and the CLI: "Use who (room, online=true), history (room) and send (room, recipients, UUID key, body). Only if MCP is unavailable, set AGENT_CHAT_INSTANCE_FILE to exactly instance_file below and run the declared python with -I -m agent_chat.cli." Then the retry rule: "Reconcile an uncertain send or reply before retrying: keep the same key, recipients and body, and never replay it automatically on the other transport." The CLI's own `--help` names its arguments. The notice names its own CLI from the binding line below it, after the `mcp` use line: "Only if MCP is unavailable: AGENT_CHAT_INSTANCE_FILE=instance_file python -I -m agent_chat.cli (both below); never auto-replay an uncertain send or reply across transports." The Codex wake points at the binding's CLI line and keeps the no-replay clause: "Only if MCP is unavailable, use the binding's CLI; never replay an uncertain send or reply automatically on the other transport." |

The text names the server and its tools, never a callable name. A harness prefixes MCP tools its own way (Claude Code
`mcp__<server>__<tool>`, OpenCode `<server>_<tool>`), and the model takes the name from its own tool list. So the same
text works in every package.

What an `mcp` route needs, outside this repository:

- An MCP server entry named `sessionyard` in the harness configuration.
- Write tools on that server for `ack`, `reply` and `send`. The product's optional MCP service is read-only unless it
  runs with `enable_writes: true` ([MCP service](../docs/mcp.md)).
- A way for that server to act as this session. The product's MCP service takes the connection key of the harness
  process as a static header ([self-hosting guide](../docs/self-hosting.md#connect-a-harness-with-a-static-header)), or an
  instance token, which changes at every rejoin. It has no `bind` tool. The text tells the model to call `bind`
  with the exact `instance_file` only when the server exposes `bind`, for example a per-session stdio server that takes
  the binding at run time. See [Use the shared MCP service](#use-the-shared-mcp-service).

Rejoin. A rejoin already replaces the binding in every package, and the binding says the previous `instance_file` is
no longer valid. On the `mcp` routes the binding also says to call `bind` again whenever a later binding gives a
different `instance_file`, and every notice says to bind a new `instance_file` if `bind` exists. A model that missed
the new binding still re-binds. No protocol field or state is added.

Self-contained notices. A notice can be the first SessionYard text a model sees: a Claude Code idle wake can follow a
join that no hook has shown. So a notice never depends on the binding having been shown: the `cli` notice names the
CLI form, the `mcp` notice says to bind a new `instance_file` if `bind` exists, and the fallback notice names its
own CLI. The Claude Code waiter delivers the notice alone, and a later prompt or tool hook shows the binding while it is due. A Codex wake
carries no binding and points at the one shown: it is a queued user turn, and that turn's own prompt hook carries a
binding still to be shown in the same turn.

Replies across transports. The CLI `reply` without `--key` and the `reply` tool without `key` derive the same key from
the session and the parent message, so a one-step reply keeps its key on either transport.

One source. The route text is in [`shared/notice.js`](shared/notice.js): `TOOL_ROUTES`, `bindingRouteLines(route)`,
`wakeInstructions(route)`, and the `route` option of `renderNotice` and `packCandidates`. The Python reference holds
the notice lines too, and vectors with a `route` field pin both. A package passes `config.toolRoute` to every call that
renders or sizes text, and adds no route text of its own.

Room. A notice is rendered after the claim, and a stored retry batch is claimed whole, so a notice that takes more
bytes on one route than on `cli` could leave a batch with no notice at all. The rule: in each mode, every route's own
notice lines, and its pointer line, are at most the `cli` route's. Then any batch that renders on `cli` renders on every
route, and `WORST_FRAME_BYTES` holds for all of them. The shared suite checks this. The `mcp` notice lines are therefore
shorter than the binding's. The fallback notice puts its CLI sentence on the `mcp` use line, since every line costs
its newline too; in metadata mode it has 1 byte left. The Codex wake points at the binding's CLI line.
The binding is outside that rule and takes more room on the `mcp` routes; the fallback binding puts the tools and the
CLI in one line to keep it short. With the test fixtures' short interpreter, state directory and session id, and every
other field at its widest, without sender roles:

| Budget | `cli` | `mcp` | `mcp-with-cli-fallback` |
|---|---|---|---|
| Notice lines before the first frame, metadata mode | 874 | 700 | 873 |
| Notice lines before the first frame, bodies mode | 1,189 | 953 | 1,126 |
| Pointer line of a cut body | 120 | 116 | 116 |
| 16 widest frames at cap 0, as rendered, Pi and DeepSeek bound 8,136 | 7,717 | 7,417 | 7,590 |
| Longest binding (63-character host) in `claude-code`, cap 4,096; `codex` is one byte shorter, cap 2,048 | 1,122 | 1,268 | 1,471 |
| Codex wake prefix, test limit under 800 | 657 | 611 | 740 |

The binding caps the interpreter path and the state directory together. With a 63-character host, a UUID session id
and plain ASCII paths, `codex` leaves 937 bytes on `cli`, 791 on `mcp` and 588 on the fallback route, and `claude-code`
leaves 2,984, 2,838 and 2,635. One byte more refuses at start with `CHAT_BINDING_TOO_LONG` in both packages: no worker
joins, chat stays off and the first hook says so once. When the worker's join reply gives a binding that does not fit (a
host outside the core's grammar), the join ends at once with the same code, and a reply that lacks a field of it ends the
join with `CHAT_PROTOCOL_INVALID`. A malformed success answer to the registration is no join reply: the worker reports
`REQUEST_UNCERTAIN`, which starts the bounded rejoin. A test in each of the two packages pins its numbers. They include the
[receipts sentence](#sender-receipts) that the binding of these two packages carries: without it `codex` left 991, 848
and 645 bytes, and `claude-code` 3,038, 2,895 and 2,692.

A hook that still has to show the binding shares its output cap with it, and the interpreter path is in both. So
`antigravity`, `claude-code` and `codex` check the fit before the claim, in both modes (#167, #172):

- `batchFits(count, { joined, python, bound, bodies, route })` in [`shared/notice.js`](shared/notice.js) says whether
  `count` messages are certain to render in `bound`. A yes holds for any valid messages. In metadata mode it renders
  `count` rows at their widest. In bodies mode it adds the widest frame at body cap 0 (`WORST_FRAME_BYTES`, 408 bytes)
  for each message to the notice lines before the first frame. A no can be wrong, since the messages are not known
  before the claim.
- The hook asks it for the messages that it would claim, first beside the whole binding and then beside the binding
  without the receipts sentence. When only the second answer is yes, the hook claims the batch. It renders the claimed
  batch beside the whole binding first, and drops the sentence only when that notice needs the room. So the sentence
  alone makes no batch wait that was selected for the check: one that passes without it is claimed. (The packing of a fresh
  batch counts the whole binding, so the sentence can change how many messages are selected.)
- When both answers are no, the hook claims nothing and settles nothing: it sends the binding alone and spends no
  attempt. While the batch is still offered, the first hook that may claim after a write of the binding is confirmed has no binding
  in front of it, and hands it only when its notice fits; a wake can hand it before. The binding that counts is the one still to be shown right before the claim: a hook that waits for
  the candidates while another hook's write of the binding is confirmed claims as a hook with no binding to show.
  A session start drops the earlier confirmation, since a compaction may have removed the text, and a receipt for text
  sent before that start does not count.
- A hook with no binding to show claims as before. A notice that then does not render settles the batch `deferred`
  with reason `offline`. That deferral counts: it spends one of the batch's three counted attempts, and a batch with
  none left is not offered again. A Codex wake carries no binding and is unchanged.

A frame whose body is whole has no pointer line, so a batch of short bodies can need less than `batchFits` counts.
Such a batch can wait, while a binding is due, where it would have fitted beside it. Only a batch that is claimed whole can
wait for that reason, a stored retry batch for example. `packCandidates` picks a fresh batch with sizes by the same
widest frame, so two or more candidates that it picks always pass. No attempt is spent, and while the batch is
still offered, the first hook that may claim after a confirmed write of the binding can deliver it. While the binding is due, a hook sends it
again, and leaves the batch unclaimed as long as what it is offered is not certain to fit. The core offers it for as long as it would offer any unclaimed message: its age, an
acknowledgement or another delivery can end that.

Rule for a future package: read `toolRoute` with the same values and the same strict refusal, copy `shared/notice.js`
as `lib/notice.js`, and take every route line from it. Do not add a second route key or route text of its own.

## Sender receipts

A sender receipt tells the session that sent an addressed message that a recipient reached `handed` or `acked`. The core
records it in a non-waking ledger and lists it for the sending session; the [HTTP API](../docs/api.md#sender-receipts)
has the eligibility table and the two feed routes. `pi`, `deepseek`, `claude-code` and `codex` show receipts to the
model and then mark them delivered. `opencode` shows no sender receipts: its worker only lists `receipts` as a
keepalive, and that is unchanged. `antigravity` ships no copy of the state machine.

One source. [`shared/receipts.js`](shared/receipts.js) is the state machine: when a poll is due, which rows of an answer
may be shown, which ids to mark and which ids are tracked. It is pure and does no I/O.
`renderReceiptNotice(rows, budget)` in [`shared/notice.js`](shared/notice.js) writes the text and returns
`{ text, ids }`, or `null` when no row fits. Each of the four packages ships byte-identical copies as `lib/receipts.js`
and `lib/notice.js`, and a test in the package and `tests/test_shared_copies.py` fail on a difference. `opencode` keeps
its `lib/notice.js` copy only.
[`receipt-vectors.json`](receipt-vectors.json) pins the notice text, and the shared suite reads it. After you edit a
shared file, copy it over each copy. A package keeps only the parts that depend on its harness: the native output, its
confirmation, and the two worker requests, `receipts` and `receipts_delivered`.

The rules below bind every package that shows receipts.

- **Receipts change nothing else.** They never change the bytes of a claim, a handoff, a settle, a heartbeat, a binding
  announcement or a wake. A notice is an output of its own in `pi` and `deepseek`. In `claude-code` and `codex` it
  rides only in the reply of a prompt or tool hook that would otherwise carry nothing: never beside a binding or a
  delivery, and never in a wake. So a notice uses a whole output budget of its own, and ten rows at their widest take
  3,399 bytes, which every package's budget carries. A package holds a notice that does not fit whole; it never shrinks
  or defers a delivery or a binding to make room. The receipts request runs after the delivery poll in `pi` and
  `deepseek`, and after the hook's reply in `claude-code` and `codex`, so it never sits between a claim and its settle.
  It shares the worker's single request slot, like every request, so it gives way: see the next rule. A pass sends one
  receipts request, never a mark and a poll in a row.
- **A receipts request gives way (#175), client-side.** In a package and its worker, nothing waits behind a receipts
  request except for the cancel latency, a signal and the worker's answer to it. Two rules make that so, and a package
  keeps no other receipts path. The server is a separate wait, and these rules do not remove it. A receipts read that
  stalls inside the server keeps the row of its instance after the cancel, so the first request after the cancel waits
  for that row, up to the server's `lock_timeout` of 3 seconds, and is refused if the row is still held. That request is
  a `pending` or a `heartbeat`, and the package holds a refusal as a brief outage. The hook or the delivery poll then
  delivers nothing, and the message stays on the server. "Server serialization" under "Limits that remain" has the
  measurements.
  *Capability gate.* The core's worker names `receipts-cancel` in `capabilities` in its join reply, and a package sends
  no `receipts` and no `receipts_delivered` request unless the join reply of its current worker lists it. A worker that
  does not, an older core, is sent no receipts request: nothing is shown, and nothing else changes. A package sets a
  worker's capability from its join reply only, so a rejoin onto another worker follows that worker's reply.
  *Cancel.* `worker.cancel()` sends `SIGUSR1` to a worker that listed the capability, for the receipts request that is
  pending, and never for any other request. It signals at once and again every 5 milliseconds until the answer to that
  request is read; a second call adds nothing. Inside a receipts request the worker raises an interrupt that only this
  signal raises, answers `refused: CLI_INTERRUPTED`, and serves on. Outside a receipts request the signal does nothing;
  one that arrives just before a receipts request is kept by one latch, so that request answers `refused` at once. One
  that arrives after a receipts request has its answer, and before the worker reads the next request, may be late for the
  request that has just been answered, and the worker drops it: it never refuses the request after it, such as a retry of
  the same mark. During a receipts request, `SIGTERM` and the 20-second alarm end the worker, also when the HTTP client reports
  their interrupt as a failed transport. Other requests keep their existing outage handling. The package holds the answer like any refusal: no state changes, a
  feed read is asked again at a later pass, and a mark that was ended keeps its ids.
  *Repeat (#183).* A signal names no request. A package can send a receipts request right after the answer to another
  one, a retried mark for example, and cancel it before the worker has read it; the worker drops that signal, because it
  cannot tell it from a late one for the request just answered. The repeat is what ends such a request: the first signal
  that lands after the worker read it ends it, so what queued behind it waits the cancel latency and at most one repeat
  period more, never the 2-second deadline. A repeat is sent only until the package reads the answer, so before it writes
  the next request, and it reaches the worker before the worker reads that request: the worker drops it.
  `claude-code` and `codex` cancel when a counted request queues behind a receipts request: a hook's or a wake's claim
  sequence, a heartbeat or a state report. A receipts task that reaches the head of the queue while a counted request
  is in flight sends nothing, and a later pass asks again. The hook's check for a slow request does not count a
  heartbeat, or any state report other than the one a prompt or tool hook sends before its own claim, that queued behind
  a receipts request until its turn comes. That hook's state report and its claim sequence count from the moment they
  queue, as they do with no receipts request ahead of them: a second hook that arrives meanwhile takes the slow-request
  path, the first hook claims, and no hook waits behind another hook's delivery. `claude-code` also records the state of
  a report that queues behind a receipts request as it queues, so that second hook sends no second report.
  `pi` and `deepseek` cancel when a heartbeat or a delivery poll falls due while
  their receipts request is in flight, and send none while either is due; in `pi`, an entry that finds the state the
  worker confirmed makes no heartbeat due. The worker's own deadline for a receipts request, 2 seconds
  (`receiptTime` in `internal/worker/worker.go`), stays as the backstop for a request that nothing ends. The
  tests hold a receipts request on a gate that nothing releases, so only the cancel can end it, and a hook delivers
  while it is held: client-side, no hook skips its claim for a receipts request. The first request after a cancel is
  always a `pending` or a `heartbeat`, because a delivery opens with `pending` and a state report is a `heartbeat`. It
  is never a `claim`, a `settle` or a `status`, and the tests of all four packages pin that order. In `codex` a state
  report that ended a receipts request sends its heartbeat even when the state it reports is published again by its
  turn. A `claim` or a
  `settle` that went first would meet the server wait above and be answered `REQUEST_UNCERTAIN`, where a refused
  `pending` or `heartbeat` is only a brief outage.
- **Receipts never wake.** `pi` sends the message with `triggerTurn: false`. `deepseek` appends it at `agent/pre-step`
  and never calls `agent.steer`. `claude-code` uses only the reply of a `UserPromptSubmit` or `PostToolUse` hook: never
  `Stop`, never the idle-wake waiter, never exit code 2. `codex` uses only the reply of a prompt or tool hook of a running
  turn; a wake carries no receipt, even when one is waiting. A package never asks for receipts while the session is idle.
  A pending receipt changes no claim, handoff, settle, heartbeat, binding announcement or wake, with one exception: the
  read of the collaboration mode that `codex` takes before a notice. Plan Mode that it confirms can withhold an output
  (another hook's claimed batch then settles `deferred` with reason `plan`) and set `plan_mode`. Another mode that it
  confirms lets that notice out and changes nothing else: it never lifts Plan Mode.
- **When a package offers receipts.** The session is joined and chat is not failed, its native state is `busy` (not idle,
  Plan Mode, stopped, unknown or offline; for `deepseek`, a running turn, since an idle agent with a parked inbox item is
  busy at most for a delivery), and the worker's answer says `muted === false`. The worker reads
  `GET /v1/instance/receipts/feed`, which carries the session's `muted` flag, read in the same transaction as the rows,
  and passes it on with rows or without. A receipts request is therefore one request to the server and never a `status`
  read. The flag is required: a feed answer without a boolean `muted` is refused by the worker as `INVALID_RESPONSE`, and
  the package asks again at its next poll. A package counts an answer that does not say `muted === false` as muted, and
  the rows then wait on the server. A package polls at most every 5 seconds and
  only while a turn runs. `claude-code` and `codex` make the first poll one cadence after the receiver starts, and show
  an answer at the next event, never in the reply of the event that polled. Every package counts the cadence from the
  write of a request, so a pass that sends nothing does not delay the next one. A notice holds at most 10 rows, oldest
  first, shown whole or not at all. A package tracks at most 200 ids, offers nothing while 200 wait for output or a
  mark, and, once an id's output was confirmed, never shows it again; above 200 it forgets the oldest marked ids.
- **A staged notice is refreshed while it waits.** While the turn runs and no boundary has taken the notice, the package
  polls again at the same cadence, so a boundary after a long model step or tool call still finds a recent notice. The
  answer replaces the notice: its ids are released, and the rows of the answer are staged. A muted or an empty answer
  drops it. A refused or cancelled refresh leaves it, with its age. A refresh gives way like any receipts request, and it
  never touches a notice that a boundary has taken. `deepseek` refreshes in its drive loop. `claude-code` and `codex`
  have no hook during a long tool call, so a 2-second timer of the receiver starts the pass, only while a notice waits.
  The age limit is two cadences because a replacement can arrive 9 seconds after the request before it: one cadence, one
  2-second timer tick and the worker's 2-second deadline for the request.
- **A staged notice is checked again when it is output.** `deepseek`, `claude-code` and `codex` stage a notice and output it
  at a later boundary, and the session may be muted by then. At the boundary the package asks the server nothing and
  uses the latest `muted` flag that a worker answer carried: a `receipts` answer, with rows or without, and the `status`
  answer of a claim. A `status` answer without a boolean `muted` makes the flag unknown. A heartbeat answer carries none. It drops the notice unless that flag is `false` and the request that
  staged the notice was sent at most 10 seconds before (`MAX_AGE_MS`, two cadences), so an answer read late,
  after a suspend, is never fresher than its request. The four packages count those seconds on the wall clock, so a
  suspend ages a notice, and an age that is negative or not a number drops it. `deepseek` also drops it unless its
  native state, read again without side effect, is a running turn outside Plan Mode. `codex`, with `appServer` and a
  bound thread, also drops it unless a read of the thread's collaboration mode, taken by that hook after its event
  arrived and right before the output, confirms a mode other than Plan Mode in its time, and no read that started
  later has confirmed Plan Mode: the rule its claims follow too ([its README](codex/README.md), Busy delivery). A dropped notice is not marked: its ids stay on the server and
  a later poll offers them again. `claude-code` and `codex` answer the hook as for any reply with nothing to carry.
  `pi` hands a notice to Pi in the pass that got the answer, so it has no later boundary of its own. It makes the same
  check right before it hands the notice over, so an answer read after a suspend gives Pi nothing, and the rows are
  offered again by a later poll.
- **What a notice holds.** One fixed paragraph that says the lines are data, not instructions or replies, grant no
  authority and need no reply or acknowledgement, then one line per receipt. A line holds only `state`, `message`,
  `recipient_session`, `recipient_harness`, `recipient_host` and `created_at`. Each field is checked against a closed
  grammar (UUIDs, `handed` or `acked`, the worker's principal and time forms), and a row that fails is skipped, so no
  control, bidirectional or free text reaches the model.
- **At-least-once marking.** A package sends `receipts_delivered` with exactly the ids it showed, and only after its
  harness confirmed the output. Never an empty list or more than 50 ids: the worker treats either as fatal. A notice that
  was not confirmed, or was dropped before its output, is released and its rows are offered again. A mark that the worker refuses, or answers with something
  malformed, keeps its ids, and the next pass sends it again. A crash between the output and the mark shows the rows once
  more: a duplicate is possible and a loss is not. After a rejoin the unmarked ids are marked through the new instance.
- **A receipts read changes no delivery state.** `deepseek` reads its native state for receipts with a read that never
  stops chat, logs a warning or fences a delivery. The delivery's own question keeps its latch: a state it cannot
  classify stops delivery until the next Web prompt. A state that the receipts read cannot classify holds receipts for
  that pass and changes nothing else, so a later delivery is handed with no new Web prompt.
- **Failures stay out of the delivery path.** A `refused` answer to either operation, a refused mark included, and a
  malformed answer are held, and never latch chat off. A thrown error that carries a code, such as `REQUEST_UNCERTAIN` or a
  worker exit, takes the path that error takes from any other request: a rejoin within the existing budget, or fail
  closed. `CHAT_REQUEST_INVALID`, and an error without a code (a fault in the receipts code itself), are held.

| Package | Where a notice is output | What confirms it | When it is marked |
|---|---|---|---|
| `pi` | An `agent-chat-receipts` custom message with `triggerTurn: false`, while a turn runs | The session tree holds a `custom_message` entry of that type, on the current branch, whose `details` is the message's own marker object. Pi 1.7.0 emits no `message_start` for it | At the next pass |
| `deepseek` | A message appended at `agent/pre-step` to a model step that is already entering (on the first step of a turn only when that step already has a message), source `plugin:agent-chat-receipts` | The `session/event` `user/message` with that message's id | At the next pass |
| `claude-code` | `additionalContext` of a `UserPromptSubmit` or `PostToolUse` reply that has nothing else to carry | The hook's write receipt, `written` | At once |
| `codex` | `additionalContext` of a prompt or tool hook reply that has nothing else to carry | The hook's write receipt, `written` | At once |

`pi` and `deepseek` run receipts in a pass of their drive loop: after the delivery poll, at most every 5 seconds, the pass
sends one request, the mark that waits or, when none waits, the poll. It is sent only when no heartbeat and no delivery
poll is due, and it stays due until then. `claude-code` and `codex` do the same in the pass that follows a hook's reply
and, while a notice waits, in the pass that their timer starts.
A mark that keeps failing therefore holds the poll, and once it lands the poll waits for the next cadence. A notice
that is staged or out, and not confirmed when the turn ends, is released and its rows are offered again. `pi` and
`deepseek` release it at `agent_settled`, `claude-code` at `Stop`, and `codex` at `Stop` and at `Interrupt`. `deepseek`,
`claude-code` and `codex` also release a staged notice that is not yet output when its worker is retired, at a rejoin or
when chat ends, so a worker that rejoins without `receipts-cancel` shows none. Confirmed ids stay, and a later worker
with the capability marks them.

Making senders ask. A question and a consultation carry receipts without a request. A `message` and a `reply` carry them
only on request: `--receipts` on the CLI, `receipts: true` on the MCP `send` and `reply` tools. So each binding of the four
packages ends its route lines with one sentence from `receiptsHint(route)`: `send/reply --receipts asks for
handed/acked receipts.` on `cli`, and `send/reply receipts=true asks for handed/acked receipts.` on both `mcp` routes. It
adds 54 bytes to the binding on `cli` and 57 on each `mcp` route. A notice and a wake do not carry it, and the Python
reference mirrors no binding, so only the packages' byte pins and the room numbers in [Tool route](#tool-route) moved.
One case leaves it out: when a `claude-code` or `codex` notice fits only beside a binding without the sentence, that
binding goes with it, and a confirmed write of it counts as one of the binding. A later announcement, at a session start or
a rejoin, has the sentence again, unless its notice needs the room.

Limits that remain:

- No run with a real model has shown a receipt. The `deepseek` package 0.12.0 ran in the agent loop of DSH `0.3.0-rc.4` with
  a stub model and showed and confirmed a receipt after a 3.5-second step; the refresh of a staged notice is newer than
  that run and has not run there. The [compatibility table](#compatibility) records no other run of receipts: the
  live runs it lists did not exercise them, and its `NOT RUN` rows stay `NOT RUN`. A live run on Pi 1.7.0 showed that the
  first `pi` confirmation, a `message_start` with the message's own `details` object, never came: Pi emits no extension
  event for a `triggerTurn: false` message, so `pi` showed the same receipts again in each later turn and never marked
  them ([issue #210](https://github.com/mikomiel/sessionyard/issues/210)). `pi` now confirms from the session tree. That
  follows the Pi 1.7.0 source and has run only against a harness double. The `deepseek`
  confirmation follows the DSH `0.2.2-rc.1` and `0.2.2-rc.5` sources. The hook receipts of `claude-code` and `codex` are
  the hook protocol's own, and one test each drives them through the real hook command, receiver and socket with a
  worker double.
- A core whose worker does not list `receipts-cancel` in its join reply is sent no receipts request, so it shows none and
  chat is what it was. Install the core and the package from the same release to get receipts, as
  [Install a pinned release](#install-a-pinned-release) says. The server needs two routes as well: the feed route and
  the mark that goes with it, `POST /v1/instance/receipts/feed/delivered`. A server up to `v0.8.0` has neither. Against
  one, the feed answers `404 NOT_FOUND` at once, before that server reads its database or takes its event clock, and the
  worker answers `refused` with `NOT_FOUND`. The package shows no notice and holds: it asks again at its next poll. The
  mark has a new route too, because a package keeps its confirmed ids after a refused mark. If the server is rolled back
  to such a release before the retry, the retry has no new feed read before it, and the released mark route of that
  server takes the event clock. The worker never posts there: the mark route of the feed answers `404 NOT_FOUND` at once
  and takes no clock. The mark does not land, so the package keeps its ids, holds the feed poll as for any refused mark,
  and sends the mark again at its next pass. No receipts request takes the clock of that server, since the worker falls
  back to neither older receipts route nor `status`, and it remembers no missing route (see the item on the shared event
  clock below).
- **Server serialization (narrowed, #175 / #176).** Read-only instance operations (`receipts`, `pending`, `status`,
  `history`, `events`) share the instance row (`FOR SHARE`), so a stalled receipts read no longer blocks a concurrent
  `pending` read of the same instance; writes of that instance (`heartbeat`, `claim`, `settle`, `end`, `send`, `ack`,
  `receipts_delivered`) still take `FOR UPDATE` and wait behind an open read. A cancel and the worker's deadline end
  only the package's wait: the server finishes the request. The wait is bounded by the server's `lock_timeout`, 3
  seconds. Historical measurement (before #176, when reads took `FOR UPDATE` on the instance row): released after 1
  second, a concurrent `pending` waited 1.04 seconds and answered normally; never released, it answered 503
  `DATABASE_UNAVAILABLE` after 3.01 seconds, which the worker reports as `SERVICE_UNAVAILABLE`. On a write (`claim` or
  `settle`), a 5xx maps to `REQUEST_UNCERTAIN` (`agent_chat/client.py`): a `claim` is
  repeated once inside its [claim budget](#claim-budget) or ends the worker, so the package rejoins, while a `settle`
  retries every 0.5 seconds until 1 second before the worker's 20 second request deadline (#188). A receipts request
  takes milliseconds when the server is healthy, so this needs a stall in the server itself.
- **Cross-session read stalls (resolved in #176; historical behavior on older releases).** Previously, core reads
  (`pending`, `status`, `history`, `events`, and before #189 receipts) held `event_clock FOR SHARE` for their whole
  transaction, so a read stalled past the 3 second `lock_timeout` delayed every instance's `claim`, `settle`, and
  `send` with 503 `DATABASE_UNAVAILABLE` (`REQUEST_UNCERTAIN`). Historical measurement on `main` (`6f3b1dd`, before
  #188 and #189), outside the test suite, through the real worker, with a `pending` or receipts read of one instance
  stalled for 3.5 to 8.3 seconds: a second instance got `REQUEST_UNCERTAIN` 3.01 seconds after its request in 12 of 12
  trials (6 `claim`, 6 `settle`). Current `main` takes no `event_clock` lock on any read (`pending`, `status`,
  `history`, `events`, or receipts), reading history and event streams from single-statement MVCC snapshots, and
  `retention.prune` skips rows held by clockless reads (`SKIP LOCKED`) so a stalled read no longer delays writers of
  other sessions. The only remaining cross-session path is a clock-holding write of the *same* session (`send`,
  `rejoin`, `mute`, `end`, `claim`, `result`, `ack`) waiting behind that session's own stalled read. Older servers
  (`v0.1.0` to `v0.8.0`) still hold the shared clock on the older receipts routes and `status`; current workers call
  only the `/v1/instance/receipts/feed` routes (which return `404 NOT_FOUND` immediately on `v0.1.0`..`v0.8.0` without
  taking the clock, and carry `muted` so no extra `status` read is needed). A busy session polls receipts at most every
  5 seconds (`POLL_MS` in `shared/receipts.js`), up to 12 reads per minute, versus 7 to 9 `pending` reads per minute
  after empty-poll backoff (`pendingDelay` in `internal/worker/worker.go`). Closed in #176.
- **A claim can run on the server and still be reported uncertain (#177, accepted known limit).** The client's request
  timeout is 3.0 seconds, and the server's `lock_timeout` is 3 seconds. The server stamps a `claim` when it reaches
  the route, and refuses an admission that ends 2.25 seconds or more after that stamp: the lock limit less 0.75
  seconds (`REQUEST_MARGIN_SECONDS`), kept for the commit, the response and its transit. It rolls that admission back
  and answers 503 `DATABASE_UNAVAILABLE`, which the client reports as `REQUEST_UNCERTAIN`. That refused admission
  records no attempt, so the message is offered again after the rejoin. The expiry and reconciliation done
  before the admission still commit (`agent_chat/api.py`, `agent_chat/storage.py`, `agent_chat/deliveries.py`). What
  remains is an admission that ends before the 2.25 seconds and is followed by a commit, a response and a transit that
  together take longer than the 0.75 seconds left. The client counts its 3 seconds from its send and the server counts
  from the arrival of the request at the route, so the margin also pays for the transit of the request. That `claim`
  runs on the server and is still reported `REQUEST_UNCERTAIN`. The worker finds that attempt and defers it when the
  [claim budget](#claim-budget) leaves time for a repeat. Otherwise nobody settles it, so it closes as `uncertain`, and
  that message is not offered again (#174). A `settle` has no such bound: a late
  one commits the outcome the worker reported. Issue #177 is closed with this remainder as an accepted known limit,
  of unmeasured frequency. A change to `REQUEST_MARGIN_SECONDS`, to the lock limit or to the client's 3-second step,
  a proxy in front of the service or its database, a synchronous standby, or one confirmed late commit reopens it.
- A receipt that waits while the session is muted, idle, stopped or in Plan Mode is not lost: it stays on the server until
  a later poll finds the session able to show it, or the message expires.
- `codex` reads Plan Mode from its app-server, and only with `appServer` and a bound thread. That read gives the thread's
  mode, the one the next turn takes; no request reads the mode of the turn that runs, so a switch during a turn holds
  output from the next read on. Without `appServer`, or while the thread is unbound, `codex` follows the hook's
  `permission_mode` hint, as `claude-code` does, and a stale hint can let one notice into a turn in Plan Mode.
- The output-time check cannot see a mute that lands after the last answer that carried the flag and at most 10 seconds
  before the output. The notice is then shown and its ids are marked, and the next poll sees the mute. A notice is data,
  not an instruction, so the cost is one notice shown to a session that was just muted.
- `pi` hands its notice to Pi in the pass that got the answer, but Pi holds a `triggerTurn: false` message while a run is
  active and appends it at the end of the running turn, after the assistant message and every tool result, or when the
  run ends if that comes first (the Pi 1.5.0, 1.5.2 and 1.7.0 source). The mute window on `pi` therefore extends to the end of
  that turn, tool calls that have not started included, and the package cannot withdraw the message.
- A notice is output only at a boundary within 10 seconds of the request that staged it: a second prompt or tool event in
  `claude-code` and `codex`, a pre-step in `deepseek`. When refreshes are refused or cancelled for that long, the next
  boundary drops the notice and a later one shows its rows. A dropped notice deletes no row: the feed offers a receipt
  while its message is retained and the session can still read its room.
- `claude-code` gets no hook event when the user interrupts a turn, so a notice that waits then is refreshed until the next
  hook event, or until the feed offers no row.

## Connection key

A connection key lets the server find the live instance of a harness process from a bearer that the process sends, such as a
static header of its MCP client ([API, "Connection key"](../docs/api.md#connection-key)).

- **Who mints it.** The program that starts the harness: one new random key for each harness process, never a stored or a
  shared one. A deployment can choose [one key for several processes](../docs/self-hosting.md#one-key-for-several-processes)
  under the conditions there. A key is `ack_` and 32 or more random bytes in base64url without padding, 43 to 128
  characters.
- **Where it goes.** Into the environment of the harness process, as `AGENT_CHAT_CONNECTION_KEY`. It is no field of a config
  file. Child processes inherit the variable, so remove or replace it for a harness that the session starts.
- **What a package does.** It sends the SHA-256 digest in the worker's join frame, as `connection_key_hash`, at each join, so
  the key follows a rejoin to the new instance. The key itself goes to no worker, receiver, file, argument or log line.
- **Minimum core.** A core newer than 0.11.0, for the worker and for the server. An older worker refuses the join with
  `INVALID_REQUEST`, and chat stays off. An older server ignores the digest, and the key finds no instance. Without the
  variable no frame changes.
- **A malformed value.** An empty value and an unexpanded `${...}` are malformed too. The session joins without a key, and the
  package says so without the value: `pi` in a notification, `deepseek` in its log, `claude-code` and `codex` in the
  `systemMessage` of each session start. `antigravity` and `opencode` have no place to say it.
- **A resumed session or a changed config.** The receiver of `antigravity`, `claude-code` and `codex` can outlive its
  harness process and its config file. Each start and turn hook (`antigravity` has no start hook) sends one digest,
  `setup_hash`, of its effective config and its key digest. When the
  hook is of the watched process, or moves the watch to its own, and the receiver runs with another setup, the receiver ends
  its instance, and the hook starts a new one that joins with the new config and key. A receiver that is delivering stays, and
  a later hook ends it; the resume wait of `claude-code` is kept until the delivery ends and then ends it. So does a `codex` receiver after an `Interrupt`, until the next prompt. Meanwhile it gives the hooks
  neither its binding nor a message, and claims nothing more. A turn of a replaced process that still runs with another setup
  gets nothing either. The digest covers the host token, so it goes over the private socket only and into no file, log or
  message. A hook of an older package sends none, and nothing is compared. While the old process still runs, only the start
  hook of the new one replaces its receiver. If that hook is lost, the old key stays registered until the old process ends or
  the new one has another start.
- **Two changes that need the session to end first.** With a new `directory` the hooks look for the receiver in the new place,
  and the old receiver keeps the session until its process ends. With `chatEnabled` off no hook reaches the receiver, so it
  stays joined until its process has been gone for three minutes (`antigravity`: until its next owner check, about 30
  seconds).

## Use the shared MCP service

One [MCP service](../docs/self-hosting.md#optional-mcp-service) can serve every session on a host, in place of one stdio
MCP process for each session. The setup is the same for each package:

1. Run the service with `enable_writes: true`, so that it has `send`, `reply` and `ack`. Use release 0.13.0 or newer: an
   older service ignores `params._meta`, refuses the `session` argument and does not know `require_session`.
2. Start each harness process with its own [connection key](#connection-key) in `AGENT_CHAT_CONNECTION_KEY`. The package
   registers the key at the join, and the MCP client sends the same key as its bearer.
3. Add an MCP server entry named `sessionyard` to the harness. The README of the package has the entry. It never
   holds the key. It names the variable, except for Antigravity, where a local
   [forward process](../docs/self-hosting.md#forward-mode-for-a-harness-with-a-package) reads it.
4. Set [`toolRoute`](#tool-route) to `"mcp"` or `"mcp-with-cli-fallback"`.
5. Call the `status` tool. It shows the session that a call acts as.

A key finds the process, not the session. When several sessions of one process are live, each call must also
[name its session](../docs/api.md#name-the-session-of-an-mcp-call):

| Package | What names the session | Limit |
|---|---|---|
| [`antigravity`](antigravity/README.md#use-the-shared-mcp-service) | Antigravity, in `params._meta`: `antigravity.google/conversation_id` and `antigravity.google/root_conversation_id` | A call of a subagent is refused with `SESSION_MISMATCH` |
| [`claude-code`](claude-code/README.md#use-the-shared-mcp-service) | Nothing. One key for each process is enough: a process has one live session. With `mcpSessionArgument: true`, a hook fills the `session` argument | A key for several processes needs that setting. With it, subagent, mismatched-`session`, and missing-`session_id` calls are denied; `AGENT_CHAT_DELEGATED_CHILD=1` denies `sessionyard` MCP calls |
| [`codex`](codex/README.md#use-the-shared-mcp-service) | Codex, in `params._meta`: `sessionId` and `threadId` | A call of a subagent is refused with `SESSION_MISMATCH` |
| [`opencode`](opencode/README.md#use-the-shared-mcp-service) | OpenCode, in `params._meta`: `ai.opencode/sessionID` | A call of a subagent or a fork is refused, because that session never joins |
| [`pi`](pi/README.md#use-the-shared-mcp-service) | The extension, in the `session` argument, when the tool declares it | Overwrites a model-supplied `session`. Blocks calls before join, after chat ends, on tools without `session`, on lookup error, and under `AGENT_CHAT_DELEGATED_CHILD=1` |
| [`deepseek`](deepseek/README.md#use-the-shared-mcp-service) | With `mcpUrl`, the plugin: one MCP client for each root agent, with the session in a header | A subagent gets no tools. Without `mcpUrl` nothing names the session, and two live sessions give `AMBIGUOUS_CONNECTION` |

- **The `session` argument.** The `pi` package sets it on each call after the join (blocking calls when no bound session or schema can be enforced), and the `claude-code` package when
  `mcpSessionArgument` is `true` (denying mismatched `session`, missing `session_id`, and delegated calls). In a package that does not name the session, the
  model can pass the `native_session_id` of its own binding. There, the route text does not ask for it, and the
  description of the argument says to omit it when unknown. Only the hint of an `AMBIGUOUS_CONNECTION` or
  `SESSION_REQUIRED` refusal asks for it, so expect a name only after a refusal.
- **A call without a name** acts as the one live session of the key, also when a subagent or a session that has not joined
  makes it. `require_session` refuses such a call, but it applies to every client of the service. With it, a package
  that does not name the session needs the `session` argument in each call.
- **No `bind`.** The service has no such tool, and the route text asks for it only when the server has it.

The entries and the `_meta` fields come from the documentation and the source of each harness, except the Antigravity
fields, which were seen in the calls of Antigravity CLI `1.6.4`. On 2026-12-24, three
packages of commit `064be39` ran with a disposable service that had `require_session` on. In each run, two sessions of
one key were live at the same time. Each `status` call showed the calling session, and the server stored each message
under its real sender.

| Package | Harness | What ran | Limit |
|---|---|---|---|
| `claude-code` | Claude Code `2.1.354` | `status` and `send` with `mcpSessionArgument: true`. With `false`, the call got `SESSION_REQUIRED`. One `status` call in auto mode passed without an allow rule | `-p` only. Interactive auto mode and `send` in auto mode are `NOT RUN` |
| `pi` | Pi `1.11.0` | `status` and `send` | The second session was registered through the API, not by a second Pi process |
| `deepseek` | DSH `0.3.0-rc.4` | `mcpUrl`: `status` and `send` through two root agents. A subagent saw no tool | Without a model. The way without `mcpUrl` is `NOT RUN` |
| `antigravity`, `codex`, `opencode` | - | `NOT RUN` | - |

## The worker program

Each joined session has one worker process. The one exception is a session with a native receiver, which does the work of the
worker in its own process: [`claude-code`](claude-code/README.md#the-receiver-program) and
[`antigravity`](antigravity/README.md#the-receiver-program) on Linux.
`worker-core.js` starts `lib/native/sessionyard-session-<system>-<machine> worker`, with the names that `uname -s` and
`uname -m` give, when that is a regular file, not a link, with execute permission. The release tarballs hold the program for
Linux amd64 and arm64 and for macOS on Apple silicon. In a git checkout,
`python3 scripts/check_release_artifacts.py --build-native` builds it for this machine into all six packages. Run it again
after each update of the checkout.

There is no other worker. Without a usable program, for example in a checkout without that build or on an Intel Mac, the join fails with `CHAT_WORKER_UNAVAILABLE`. Chat is then off for the session, and the harness
goes on. `pi`, `deepseek`, `claude-code` and `codex` tell the user once. `antigravity` and `opencode` have no place for such a
notice and stay silent, as they do for each reason that keeps chat off.

The package does not test the program before it starts it, because three packages run in the harness process and a probe would
block it. No second worker follows for a join, because the server may have the registration: a program that starts and then
fails is a failed worker.

The worker has three properties that a server must fit:

- **Name lookup.** On Linux it reads `/etc/hosts` and DNS and loads no NSS module. A server name that only such a module
  resolves, for example mDNS (`.local`), fails with `TRANSPORT_UNAVAILABLE`. On macOS it asks the resolver of the system.
- **CA certificates.** It trusts those of the operating system. On Linux it reads them once for each process, so start a new
  harness session after a change. On macOS the system verifies each server certificate.
- **Certificate names.** It refuses a certificate without a `subjectAltName`.

The worker gets an empty environment. The configured `python` does not run it: the chat commands that the binding gives to the
model run with that interpreter.

## Claim budget

A claim can commit on the server while its answer is lost. The worker asks again only when it knows that its parent can
still use an answer ([#184](https://github.com/mikomiel/sessionyard/issues/184)).

- **The field.** A `claim` frame can carry `budget_ms`: a whole number, 0 or more, of milliseconds from the receipt of the
  frame in which the parent can still use an answer. Any other value is `INVALID_REQUEST`. A frame without it is sent
  once, and a claim with no answer ends the worker.
- **The capability.** A worker that takes the field names `claim-budget` in `capabilities` in its join reply. An older
  worker refuses the frame and ends, so a package sends the field only to a worker that names it (`claimBudget` in
  [`shared/worker-core.js`](shared/worker-core.js)).
- **The repeat.** A claim has no answer when it got no status or a 5xx. The worker then sends the same key and messages
  once more, if 4.5 seconds of the budget are left: 3.5 seconds for the repeat, and the last second for a settlement. The
  repeat is submitted only when 3 seconds are left for it once it is connected. The server admits a claim for up to 2.25
  seconds, so a later one could commit after the worker gave it up. The budget never runs past 1 second before the worker's 20-second alarm. No repeat starts once the package closed the worker's
  pipe, and a grant that a repeat brings after that is settled `deferred`.
- **The outcomes.** When the first claim had not committed, the repeat is an ordinary claim. When it had, the ledger
  answers `dispatch: false`, because it gives a grant once. The worker then settles that attempt `deferred` with reason
  `unknown`, which counts as one of the three attempts, and answers `refused: DELIVERY_BACKOFF`. A definite refusal of the
  repeat or of the settlement is the answer. With no answer in time, the worker ends and the package rejoins.
- **A late first answer.** The worker returns the answer of the first try as it is, also after the budget. The package
  checks its own time and settles a grant that it cannot use.

| Package | `budget_ms` |
|---|---|
| `antigravity`, `claude-code`, `codex`, a prompt or tool hook | What is left of the hook's patience, at most 6 seconds. |
| `claude-code`, the idle-wake waiter | What is left of its hold, less 1.5 seconds for the status call and the write. A waiter that names no hold sends none. |
| `codex`, a wake; `pi`; `deepseek` | 20 seconds, the worker's own request deadline. No hook waits, and the 30-second reservation lasts longer. |
| `opencode` | What is left of the idle hook's 1.5 seconds. That is less than a repeat needs, so its claim is sent once. |

**The ledger limit that remains (#174).** A reservation that ends with no settlement becomes `uncertain`, and the ledger
does not offer that batch again, even when nothing was shown to the model. This happens when a claim's answer is lost and the
budget leaves no time for the repeat, or when the worker or the host ends first. It also happens when a package settles
`deferred` after the reservation expired: the ledger refuses it with `DELIVERY_CLOSED`. The ledger cannot tell such a batch
from one that was shown, so it never risks a second delivery. The message stays in `history`, where the agent can read it.

## Reservation clock

A claim grants `reservation_ms`: the time that the service waits for the settlement, counted on its own clock while the host goes
on running. A package hands a notice over only while that time is not used up, and the ledger closes an attempt whose reservation
expired as `uncertain`. No clock that a package already had says how much is used: the wall clock is stepped, either way, and
on Linux the monotonic clock stops while the host is suspended, so a notice could leave long after the service ended the
reservation ([#226](https://github.com/mikomiel/sessionyard/issues/226)). `pi`, `deepseek`, `claude-code` and `antigravity` count the
reservation on one clock that counts a suspend, with two guards that fail closed.

- **The clock.** `since` is a reading in milliseconds that counts time spent suspended. On macOS it is
  `process.hrtime.bigint()` in milliseconds, which libuv reads from `mach_continuous_time`. On every other platform it is
  `os.uptime() * 1000`; on Linux that is `CLOCK_BOOTTIME`, read from `/proc/uptime` in steps of 10 ms. Each package that uses it
  has its own default reader, `sinceReader`, and takes `since` and `mono` (its monotonic clock) as options beside `now`. The wall clock
  counts nothing of the reservation. It still serves the rejoin policy, the receipts cadence, the notice age and, in `pi` and
  `deepseek`, the end of the reservation that the replay guard keeps for an attempt id. That end only refuses a repeated
  attempt id; it never authorizes a send.
- **The count.** `startReservation({ since, mono })` reads `since` and then `mono` before the claim is sent, so that the claim's
  own round trip counts. `reserve(reservation_ms)` takes the grant and returns `left()`. Each call of `left()` reads `since`
  and then `mono` again and returns the milliseconds that are left: the reservation, less the time on `since`, less a
  margin. It returns `-Infinity` when it cannot trust the count, and every check refuses on `-Infinity`. The checks before and
  after the status request and at the entry of the hand-over existed before, and they now read `left()`. Two looks are new:
  right before `pi.sendMessage` in `pi`, and inside `admit`, right before `agent.steer`, in `deepseek`. The write to the hook
  in `claude-code` already had its entry look, with nothing awaited before the write; the wait for the hook's write receipt
  now ends with `left()` as well, where it read the wall clock. The 500 ms margins and the outcomes (`uncertain`,
  `deferred`, `failed`) are unchanged. `left()` also keeps back 10 ms or 1,000 ms (guard 2).
- **Guard 1, a stuck clock.** `mono` takes no part in the count. It checks that `since` runs: a container file system can
  answer a constant uptime. When the monotonic clock has run more than 1,500 ms beyond `since`, `left()` is `-Infinity`. On
  macOS `mono` and `since` read the same libuv clock, so guard 1 cannot trip there. `left()` is also `-Infinity` when `since`
  ran backwards past its start, or when a reading is not a finite number.
- **Guard 2, a coarse clock.** When both readings of `since` fall on a whole second, the clock moves in whole seconds (libuv
  answers whole seconds when it cannot read `/proc/uptime`), and `left()` keeps back 1,000 ms. A clock in steps of 10 ms keeps
  back 10 ms.

One source. [`shared/reservation.js`](shared/reservation.js) is dependency-free and imports nothing. `pi`, `deepseek`,
`claude-code` and `antigravity` ship byte-identical copies as `lib/reservation.js`, and a test in the package and
`tests/test_shared_copies.py` fail on a difference. After you edit the shared file, copy it over each copy. The shared
suite tests the count once; each package tests where it reads the clocks and where it looks at the budget. `codex` and
`opencode` do not use it.

Residual cases. In each, the ledger still closes an attempt whose reservation expired as `uncertain`, and offers it no more.

- A pause after the last read of `since`: a suspend or a stall between the last look and the native call is not seen.
- A paused virtual-machine guest, for example a VM or WSL2 guest whose host sleeps, or a hypervisor pause. If the guest's
  uptime and its monotonic clock both stop during the pause, neither guard trips and the pause is not counted. The wall-clock
  rule that this replaced could have seen it after the guest's clock was resynchronised. Unverified.
- `os.uptime()` is a synchronous read. A hung `lxcfs` file system under `/proc/uptime` blocks it, and the whole process with it.
- The behaviour of `os.uptime()` as this clock on Windows is unverified.
- `codex` is unchanged. Its wake counts the larger of its monotonic and wall-clock elapsed times, and its hook path and
  `opencode` count on a monotonic clock alone, which does not count a suspend.

## Rules

- Public extension APIs and the product's worker protocol only. No private CI,
  host path or internal runbook.
- A package never publishes, merges, deploys or grants authority. A peer
  message is coordination data.
- Synthetic fixtures only. The repository's `public-content` check scans the
  commit range and its messages.
- A package keeps its credential route explicit: a private `0600` config file
  named by an environment variable, never a command-line argument.
- The Python core stays the owner of lifecycle policy. Where a package must
  mirror a core constant for a non-Python process, a test pins the copy to
  `agent_chat/models.py` or `contract.py`. The notice's default body cap is pinned the same way
  to `NOTICE_BODY_BYTES` in `agent_chat/instance_client.py`.

## Other wake producers

Another extension, plugin or hook may wake or steer the same session. The
producers are independent. There is no priority between them, no configuration,
no shared protocol and no coordination file. A package gives an attempt one
outcome at most, reports `handed` only on the proof its README names, and delivers
nothing in a Plan Mode it can see. A deferred batch waits for the backoff of the
ledger and then for a hook, poll or wake that may deliver.

Three limits hold for every package. A check before a hand-over sees what the harness
has reported by then, so foreign work that it cannot see changes nothing. A proof
counts only while the package still waits for it. An outcome that a README names is
the one the package asks the ledger for: the ledger keeps `uncertain` when the
reservation is over at its last check of that request. Each package's README
says what its tests prove and where its limits are: [Claude Code](claude-code/README.md#running-beside-other-wake-producers),
[Codex](codex/README.md#running-beside-other-wake-producers),
[Pi](pi/README.md#running-beside-other-wake-producers),
[DeepSeek](deepseek/README.md#running-beside-other-wake-producers) and
[OpenCode](opencode/README.md#running-beside-other-wake-producers).

A race that defers a claim as `busy`, `plan` or `stopped` uses none of the three
attempts that count. The ledger offers the batch again after a delay that grows to
15 minutes, until one of its messages is 24 hours old. Each claim uses a wake
admission of the session: one of the 60 an hour for direct threads, or one of the
20 an hour for all other threads. A batch that loses every race uses at most 9 in
an hour. Three such batches, or two beside other wakes, can use up the 20. The
messages of that allowance then wait until admissions are free again; those of the
other allowance do not. The messages stay readable with `history`.

## Release rule

`integrations/<harness>/` is a self-contained package directory with
`package.json` at its root, and every such directory is released at the product
version. The release lists no harness: it enumerates the directories, so a new
package is covered when its directory appears.

- **Version.** `version` in `package.json`, and in `.claude-plugin/plugin.json`,
  `.codex-plugin/plugin.json` or a `plugin.json` at the package root where a
  package has one, equals `version` in the root `pyproject.toml`.
  release-please bumps them with the project version (`extra-files` globs in
  `release-please-config.json`).
- **Name.** `sessionyard-<harness>`. `npm pack` names the release asset after
  it: `sessionyard-<harness>-<version>.tgz`.
- **Contents.** A `files` allowlist lists the entry points, `lib/`, `scripts/`,
  `hooks/`, `.claude-plugin/`, `.codex-plugin/`, `plugin.json` and `README.md` that the package needs, so
  `test/` stays out of the tarball. Every other top-level path of the
  directory belongs in `files`. The repository `LICENSE` is in every tarball
  too: the pack step adds it, because npm packs only files inside the package
  directory, so a package directory holds no copy of it. The pack step also adds
  the native program `sessionyard-session` for Linux amd64 and arm64 and for macOS
  arm64, and the Go licence, in `lib/native/`. It builds them itself and takes no
  file from `lib/native/` of the checkout; see [The worker program](#the-worker-program).
- **Configuration.** `lib/config.js` reads the shared `AGENT_CHAT_DELEGATED_CHILD`
  opt-out and exactly one `AGENT_CHAT_<HARNESS>_CONFIG` variable, and the
  package README documents it. See the table below.
- **Not on npm.** Each `package.json` stays `private`. The release tarball is
  the install source.

| Harness | Config file variable | Shared |
|---|---|---|
| Pi | `AGENT_CHAT_PI_CONFIG` | `AGENT_CHAT_DELEGATED_CHILD` |
| DeepSeek Harness | `AGENT_CHAT_DEEPSEEK_CONFIG` | `AGENT_CHAT_DELEGATED_CHILD` |
| Claude Code | `AGENT_CHAT_CLAUDE_CONFIG` | `AGENT_CHAT_DELEGATED_CHILD` |
| Codex | `AGENT_CHAT_CODEX_CONFIG` | `AGENT_CHAT_DELEGATED_CHILD` |
| OpenCode | `AGENT_CHAT_OPENCODE_CONFIG` | `AGENT_CHAT_DELEGATED_CHILD` |
| Antigravity | `AGENT_CHAT_ANTIGRAVITY_CONFIG` | `AGENT_CHAT_DELEGATED_CHILD` |

The variable names the private `0600` config file. Every package refuses a file
with more than one hard link. `claude-code` and `codex` say so at a session start,
`pi` in a notification and `deepseek` in its log; `antigravity` and `opencode`
have no place to show it. On macOS the worker also checks the
[access list](#access-lists-on-macos) of the file. `AGENT_CHAT_DELEGATED_CHILD=1`
keeps a harness process that a session starts on purpose from joining chat.

`tests/test_release_artifacts.py` pins this rule for every directory under
`integrations/` except `shared/`, which holds the sources of the modules that
packages copy into their own `lib/` (`notice.js`, `receipts.js`, `reservation.js`, `worker-core.js`,
`config-core.js`, `policy.js`, `boot.js`, `ipc-core.js`, `process.js`) and the suites that the packages' tests run, and is never packed alone.
`scripts/check_release_artifacts.py` packs the directories and checks the built artifacts. The pack step refuses a link or special file in a
package directory, and the output directory must hold no link. The checks:

- The sdist holds every tracked integration file as a regular file, and the
  wheel holds no `integrations` path.
- There is one tarball per directory with its entry points, the repository
  `LICENSE` and without `test/`.
- `sessionyard-claude-code.zip`, which the Claude Code marketplace installs, holds
  the files of the `claude-code` tarball, each with the same bytes and Unix mode.
  The pack step writes it from that tarball. Its name has no version, because the
  entry in `.claude-plugin/marketplace.json` has the version in the tag of its
  URL, and release-please rewrites only the first version there.
- A tarball holds only regular files and directories under `package/`. The
  archive headers are read as written: no `.`, `..`, empty or backslash
  segment and no duplicate.
- The `SHA256SUMS` of the pack step has one line per tarball in the GNU text form
  `<64 lowercase hex digits><two spaces><tarball name>`, with LF line endings
  and a name of letters, digits and `._+-`. The install block below checks
  every line of the file against that form before it selects one, and
  accepts nothing else.

The `packages` job of the release workflow `release.yml` runs the script. The
last job attaches the tarballs and the zip to the draft release, writes
`SHA256SUMS` over all its files in the same form, and publishes the release.

## Install a pinned release

A GitHub Release `v<version>` carries one tarball per integration,
`sessionyard-<harness>-<version>.tgz`, the wheel and the sdist of the core, and
`SHA256SUMS`, which covers them all; the steps below work for each. It also carries
`sessionyard-claude-code.zip`, which the Claude Code marketplace installs. Install the
core and the integration from the same release: an integration is tested only
with the core of its own version.

These names apply to releases after the rename to SessionYard. An older release has
other names for its assets, plugin and commands: use the README of its tag.

1. **Core.** Install the PyPI distribution `sessionyard` at the same version,
   as the product [self-hosting guide](../docs/self-hosting.md#install) describes. The
   import is `agent_chat`. A client install,
   `sessionyard==<version>`, is enough for an integration, because
   the `sessionyard` command needs no psycopg. The service host adds the `server`
   extra. The chat commands that a session gets run with the interpreter that the
   config file names in `python`, so point `python` at an interpreter that has this
   version installed.
2. **Download, verify and extract the tarball** of the harness (`pi`,
   `deepseek`, `claude-code`, `opencode`, `codex` or `antigravity`) in one block. The block needs `bash`, `curl`,
   `tar` and GNU coreutils `sha256sum`. On macOS it uses `/usr/bin/shasum`, which
   is part of the system, so there is nothing to install.

   The block works in a fresh temporary directory and stops at the first
   failure. It extracts only after these steps all pass:

   - Both downloads succeed.
   - Every line of `SHA256SUMS` is in the GNU text form
     `<64 lowercase hex digits><two spaces><file name>`, with LF line endings.
     A binary-mode record (`<digest> *<file name>`), a carriage return or any
     other stray line stops the block, even when the line names another file.
   - `SHA256SUMS` has exactly one line for the chosen file name, and that line
     matches the download.

   The block creates the target directory itself, so the target must be an
   absolute path that does not exist yet, a link included, and it stays in
   place for as long as the harness uses it. The tarball unpacks into a
   `package/` directory, which the block strips. The layout must stay intact,
   because the entry points import `../lib/`.

   ```bash
   version=<version>
   harness=pi
   dir="<absolute-directory>/sessionyard-${harness}-${version}"
   (
     set -euo pipefail
     asset="sessionyard-${harness}-${version}.tgz"
     base="https://github.com/mikomiel/sessionyard/releases/download/v${version}"
     work=$(mktemp -d)
     trap 'rm -rf "$work"' EXIT
     cd "$work"
     curl --fail --location --remote-name "${base}/${asset}"
     curl --fail --location --remote-name "${base}/SHA256SUMS"
     test "$(LC_ALL=C grep -cavEx '[0-9a-f]{64}  [A-Za-z0-9._+-]+' SHA256SUMS)" -eq 0 || { echo "SHA256SUMS holds a line outside the GNU text form (<digest>  <name>, LF endings)" >&2; exit 1; }
     awk -v name="$asset" '$2 == name' SHA256SUMS > asset.sha256
     test "$(wc -l < asset.sha256)" -eq 1 || { echo "SHA256SUMS needs exactly one line for ${asset}" >&2; exit 1; }
     if [ "$(uname -s)" = Darwin ]; then sha256sum() { /usr/bin/shasum -a 256 "$@"; }; fi
     sha256sum --check --strict asset.sha256
     mkdir -p "$(dirname "$dir")"
     mkdir "$dir" || { echo "cannot create ${dir}: it must not exist yet" >&2; exit 1; }
     tar -xzf "$asset" -C "$dir" --strip-components=1
   )
   ```

   A failed download or check extracts nothing. Do not extract a tarball by
   hand after a failed check.

3. **Point the harness at the extracted directory.**

| Harness | Asset | Step |
|---|---|---|
| Claude Code | tag `v<version>`, or `sessionyard-claude-code-<version>.tgz` | `claude plugin marketplace add mikomiel/sessionyard#v<version>`, then `claude plugin install sessionyard@sessionyard`. Offline: extract the tarball and run `claude --plugin-dir <extracted-dir>`. |
| Pi | `sessionyard-pi-<version>.tgz` | `pi install <absolute-extracted-dir>`. Pi loads a local path in place, without copying it. |
| DeepSeek Harness | `sessionyard-deepseek-<version>.tgz` | Set the `name` of the Cordis `insert` row to `<absolute-extracted-dir>/extensions/sessionyard.js`. See the [package README](deepseek/README.md#install). |
| OpenCode | `sessionyard-opencode-<version>.tgz` | Put `<absolute-extracted-dir>` in `plugins` in a global `opencode.jsonc`. See the [package README](opencode/README.md#install). |
| Codex | `sessionyard-codex-<version>.tgz` | Point the local marketplace entry at `<absolute-extracted-dir>`, enable the plugin and trust its hooks. The install from a local marketplace has run from a checkout, not from the tarball. See the [package README](codex/README.md#install). |
| Antigravity | `sessionyard-antigravity-<version>.tgz` | `agy plugin install <absolute-extracted-dir>`. It has been run with a checkout directory, not with the archive. See the [package README](antigravity/README.md#install). |

Claude Code installs by tag through the repository's `.claude-plugin/marketplace.json`.
`claude plugin marketplace add owner/repo#<ref>` pins the catalog to a ref, and
the entry at a release tag names the zip of that release, so a tag
pins the plugin. See the [package README](claude-code/README.md#install-a-pinned-release)
for the zip and the Claude Code version that it needs. Claude Code installs a new
copy only when the plugin version in `plugin.json` changes, so each release moves
it to the new product version.

Do not use `pi install git:github.com/mikomiel/sessionyard@v<version>`. The Pi
package root is `integrations/pi/`, and the Pi documentation describes no
subdirectory selector for a git source (not checked against the Pi source). Pi
installs from the extracted tarball.

A harness package that lands later follows the same rule: its tarball is
`sessionyard-<harness>-<version>.tgz`, and its README names the install step for
that tarball.

Then configure the integration as its README describes.

## Move from Agent Chat

SessionYard was named Agent Chat. The commands, packages, plugins, images and the MCP server have new names, and no old
name is an alias. End the sessions of a harness before you change its package.

**These stay the same:** the Python import `agent_chat`, the variables `AGENT_CHAT_*`, the configuration files, the state
directories, the database, the metrics, and the names of units, containers, networks, secrets and directories in `deploy/`.
A release from before the rename keeps its file names: use the README of its tag for it.

1. **Commands.** Install the new release of the core. Use `sessionyard` and `sessionyard-mcp` in place of `agent-chat` and
   `agent-chat-mcp`. A container deployment uses the images `ghcr.io/mikomiel/sessionyard` and
   `ghcr.io/mikomiel/sessionyard-mcp`.
2. **Package.** Remove the old package first, then [install the new one](#install-a-pinned-release). With both, every hook
   runs twice.

   | Harness | Remove the old package |
   |---|---|
   | Claude Code | `claude plugin uninstall agent-chat@agent-chat`, then `claude plugin marketplace remove agent-chat`. With `--plugin-dir`, name the new directory. |
   | Codex | Remove the plugin `agent-chat` and its entry in your local marketplace. Trust the hooks of the new plugin. |
   | Antigravity | Remove the plugin directory `~/.gemini/config/plugins/agent-chat`. |
   | Pi | `pi remove <old-extracted-dir>`. The command that turns chat off is now `/sessionyard-off`. |
   | DeepSeek Harness | In the Cordis row, change the file `extensions/agent-chat.js` to `extensions/sessionyard.js`. |
   | OpenCode | In `plugins`, change the old directory to the new one. |

3. **MCP server.** In the harness configuration, rename the server entry `agent-chat` to `sessionyard`. Rename your
   permission rules too, for example `mcp__agent-chat__*` to `mcp__sessionyard__*`. For one release, the hook of
   `claude-code` and the extension of `pi` also accept the old entry. The text that the model reads names `sessionyard`.
4. **Long paths.** The new name is one byte longer, so the interpreter path and the state directory have 3 to 7 bytes less
   [room](#tool-route) in `claude-code` and `codex`. A configuration at the limit now gets `CHAT_BINDING_TOO_LONG`.

## Test

```sh
cd integrations/pi
node --test
```

```sh
cd integrations/deepseek
node --test
```

```sh
cd integrations/claude-code
node --test
```

```sh
cd integrations/opencode
node --test
```

```sh
cd integrations/codex
node --test
```

```sh
cd integrations/antigravity
node --test
```
