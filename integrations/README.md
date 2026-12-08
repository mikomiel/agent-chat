# Harness integrations

Turnkey integrations ship from this repository, next to the service and the
adapter core. A package uses only its harness's public extension surface and
the product's worker protocol; the Python core stays authoritative for join,
heartbeat, poll, claim, settle, rejoin and binding replacement. A package
supplies native eligibility, delivery, binding context and wake behavior. The
OpenCode package is the exception: it joins and keeps the binding in place, and
it delivers only when its `delivery` key is `true`, and then only from the host's
idle hook ([issue #148](https://github.com/mikomiel/agent-chat/issues/148)).

## Packages

| Harness | Package | State |
|---|---|---|
| Pi | [`pi/`](pi/) | Live-tested with Pi 1.5.2. Partial source run on Pi 1.7.0 (package 0.9.1): sender receipts were never marked delivered and a `--plan` start was not seen as Plan Mode. 0.9.2 is not run |
| DeepSeek Harness | [`deepseek/`](deepseek/) | Live-tested with DSH 0.2.2-rc.1. Partial source run on DSH 0.2.2-rc.5 (package 0.9.1): a question held in Plan Mode was handed only after the next Web prompt started a turn. 0.9.2 is not run |
| Claude Code | [`claude-code/`](claude-code/) | Live-tested with Claude Code 2.1.332 (source after 0.8.0) |
| OpenCode | [`opencode/`](opencode/) | Partial source run on OpenCode 2.4.2 (package 0.9.1); idle delivery is `NOT RUN`. Delivery is off by default; with `delivery: true` it delivers only from the idle hook |
| Codex | [`codex/`](codex/) | Partial source run on Codex 0.172.0 (package 0.9.1). In the hook-only run, the hooks did not carry the `permission_mode` `plan` hint |

Vibe is outside the initial admission set.

## Compatibility

A package records the harness releases it was exercised against. The matrix is
evidence, not a promise: a release that was never run is `NOT RUN`, never
implied by a nearby version.

An integration release is tested only with the core of the same version: both
ship at the product version, and a package at one release with a core at
another is an untested combination. A row therefore names the package version
and the core version it was run with in its Evidence cell. The older Pi and
DeepSeek rows below were recorded before the packages shared the product
version. They name the package at `0.1.0`, and the core they ran with is not
recorded. The Codex 0.172.0 and OpenCode 2.4.2 rows name the package at 0.9.1
and the core only as the virtual environment of the same checkout: its version
is not recorded. A `NOT RUN` row records no run, so no core version applies.

| Package | Harness surface | Verified release | Evidence |
|---|---|---|---|
| `pi` 0.1.0 | extension factory, `session_start`, `input`, `agent_start`, `agent_settled`, `ui_prompt_*`, `session_info_changed`, `before_agent_start`, `session_shutdown`, `message_start`, `sendMessage`, `registerCommand` | `1.5.2` | RPC join and shutdown; interactive delivery and rejoin against a disposable service |
| `agent-chat-pi` (source after 0.8.0) | `session_tree`, `session_compact`, `session_compact_failed`; `ctx.ui.setStatus` with the `Agent Chat: no live instance` text; `ctx.isIdle()` during compaction and branch summarization; `session_shutdown` followed by `session_start` for the reasons `reload`, `new`, `resume` and `fork` | `NOT RUN` | None for this package version. The `1.5.2` type declarations and sources were read and nothing ran against Pi. On `1.7.0` the footer text, the replacement commands, tree navigation and compaction ran: see the 0.9.1 row below. `1.6.0` and `1.6.1` were not run. Contract tests use a harness double |
| `agent-chat-pi` 0.9.1 | `pi -e` load (package directory and entry file); session replacement by `/reload`, `/new`, `/resume`, `/fork` and `/clone`, end on `/quit`; interactive input; footer status text; `/name`; `/tree`; `/compact`, failed compaction, branch summarization; Plan Mode through Pi's shipped `plan-mode` example (`/plan`) and `planEntries` | `1.7.0` (partial source run) | Package 0.9.1 copied from a checkout of tag `v0.9.1` (`d4e8d52`; the run kept no git output); core `sessionyard` 0.9.1, as that checkout's virtual environment reported it. Not recorded: the core install and the Pi install command. Disposable service; local stub of the Messages API as the model (see [Pi 1.7.0 verification](#pi-170-verification)). Sender receipts were never marked delivered, and a `--plan` start was not seen as Plan Mode. `NOT RUN`: the published release, RPC mode, `noticeBodies: true`, `toolRoute: mcp`, a real model, package 0.9.2. |
| `agent-chat-deepseek` 0.1.0 | DSH extension/Cordis surface: `ctx.inject`, `agent/created`, `agent/disposed`, `agent/pre-step`, `agent/inbox/inserted`/`claimed`/`discarded`, `agent/status`, `session/event` `turn/end`, `agent.steer`, `agent.inbox.remove`, `sessionTitle`, `sessionProjections` plan unit, `webServer` | `0.2.2-rc.1` | Web profile join, native inbox delivery, lease rejoin and disposal against a disposable service |
| `agent-chat-deepseek` 0.1.0 | eligibility: `ctx.agents.get` and the session header `origin`, plus `roots()` and `isOwnedBy()` where the registry has them | `NOT RUN` on `0.2.2-rc.5` | The header test ran on `0.2.2-rc.5` in the 0.9.1 row below (`eligibility=header-origin`; a subagent child was refused). `NOT RUN`: the `roots()` and `isOwnedBy()` path. By the published type declarations, `@deepseek-ai/dsh-agent` `0.2.2-rc.1` has `AgentRegistry.roots()`, `AgentRegistry.isOwnedBy(id, owner)` and `CreateAgentOptions.parentAgent`; `0.2.2-rc.2` to `0.2.2-rc.5` have none, and `enter(agent)` takes no owner. In `0.2.2-rc.5` the host's own subagent test is `session.header.origin === 'subagent'`; the subagent child factory sets it. |
| `agent-chat-deepseek` 0.9.1 | DSH Web profile, Cordis plugin: `ctx.inject`, `webServer`, `agent/created` (header `origin`, `eligibility=header-origin`), `agent/disposed`, `agent/pre-step`, `agent/inbox/inserted`/`claimed`, `agent/status`, `session/event` `turn/end` and `user/message`, `agent.steer` with source `plugin:agent-chat`, `sessionProjections` plan unit | `0.2.2-rc.5` (partial source run) | Package and core both 0.9.1, from a source checkout of tag `v0.9.1` (`d4e8d52`; no git state read), not a release install; the DSH install command is not recorded. Join, delivery, sender receipts, rejoin after a service freeze, no rejoin after a worker kill and end, on a disposable service with a stub model and a run-owned test extension beside the package. A question held in Plan Mode was handed 73.5 and 37.0 seconds after `/plan off`, once the next Web prompt started a turn (issue #208). `NOT RUN`: leaving Plan Mode through the agent's tool and the other items in the [verification](#deepseek-harness-022-rc5-verification) |
| `agent-chat-deepseek` 0.9.2 | `agent.runMaintenance` around `agent.steer`, `agent.cancel` with the cause `disposed` to drop a wake, and DSH's Plan Mode notice in `agent.inbox.nextStep` | `NOT RUN` | No run of 0.9.2. The 0.9.1 run on `0.2.2-rc.5` (row above) showed the Plan Mode hold that 0.9.2 changes (issue #208). The `0.2.2-rc.1` and `0.2.2-rc.5` sources and type declarations of `@deepseek-ai/dsh-agent` and `@deepseek-ai/dsh-agent-loop` were read |
| `agent-chat-claude-code` (source after 0.8.0) | plugin hooks `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop` with `asyncRewake`, `SessionEnd`; the plugin directory install (`--plugin-dir`) | `2.1.332` | Package and core both 0.8.0, from the unreleased checkout `2ab635b` after the `v0.8.0` tag; the published 0.8.0 release was not run. Join, busy delivery, idle wake, rejoin, end and Plan Mode against a disposable service, with a local stub of the Messages API as the model (see [Claude Code 2.1.332 verification](#claude-code-21332-verification)). Sender receipts, a model reply, `noticeBodies: true`, `toolRoute: mcp` and other surfaces `NOT RUN` |
| `agent-chat-opencode` 0.8.0 | OpenCode server plugin: `{ id, setup }`, `ctx.event.subscribe`, `ctx.session.get`, `ctx.session.instructions.entry.put`/`list`/`remove`, events `session.created`, `session.execution.started`, `session.forked`, `session.deleted`, `session.compaction.started`/`ended`/`failed`; with `delivery: true` also `ctx.session.hook("experimental.idle")`, `ctx.session.synthetic` and the event `session.inbox.delivered` | `NOT RUN` | None for 0.8.0 itself. Contract tests on doubles of the plugin context. Surfaces read from the 2.3.2 packages. The 0.9.1 package ran on `2.4.2`: see the row below. Idle delivery stays `NOT RUN` |
| `agent-chat-opencode` 0.9.1 | OpenCode server plugin: `ctx.event.subscribe`, `ctx.session.get`, `ctx.session.instructions.entry.put`/`list`/`remove`, events `session.created`, `session.execution.started`, `session.forked`, `session.deleted`, `session.compaction.started`/`ended`/`failed`; `plugins` entry | `2.4.2` (partial source run) | Package 0.9.1, a copy of `integrations/opencode` at tag `v0.9.1` (`d4e8d52`); published release not run. Core: that checkout's own virtual environment; version and install commands not recorded. Join, binding, lease-expiry rejoin and end ran on a disposable service with a stub Messages API as the model (see [OpenCode 2.4.2 verification](#opencode-242-verification)). Idle delivery (`delivery: true`) is `NOT RUN`: partial observations only; no error was forced inside the idle hook. Open: a fork carries the root's binding entry; a new session's first request can precede the join. `2.3.2`: package load, join and hook only. MCP route `NOT RUN` |
| `agent-chat-codex` 0.8.0 | plugin hooks `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`, `Interrupt`, `SessionEnd`; app-server `thread/loaded/list`, `thread/read`, `thread/resume`, `thread/turns/list`, `thread/items/list`, and the experimental `thread/queue/add` and `thread/queue/delete` | `NOT RUN` | One app-server shape probe and one idle wake against codex-cli 0.171.0, with the library before this version (see [Tested releases](codex/README.md#tested-releases)). The wake of this version has not run live, and no hook, worker or join ran. Contract tests use hook-payload, worker and app-server doubles |
| `agent-chat-codex` 0.9.1 | plugin hooks `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`, `Interrupt`, `SessionEnd`; the local-marketplace install (`codex plugin marketplace add`, `codex plugin add`) with `/hooks` trust; with `appServer`: `thread/loaded/list`, `thread/read`, `thread/resume`, `thread/turns/list`, `thread/items/list`, and the experimental `thread/queue/add` and `thread/queue/delete` | `0.172.0` (partial source run) | Source run: package 0.9.1 from a checkout of tag `v0.9.1` (`d4e8d52`; no git output kept); core from that checkout's own virtual environment, version not recorded; no `.tgz` install. Join, busy delivery, `Interrupt`, rejoin and end ran hook-only (no daemon) and with `appServer`, idle wake with `appServer` only, on a disposable service, stub Responses API as the model (see [Codex 0.172.0 verification](#codex-01720-verification)). In the hook-only run the hooks did not carry the Plan Mode hint. `NOT RUN`: a plain `codex` start, a mode switch in a running turn, `noticeBodies` or `toolRoute` with `appServer`. Other surfaces: not recorded |

Adding a row for a live release needs a recorded run against that exact
release, including the install command and the observed join, delivery and
rejoin behavior. Update this table in the same change. Name the package
version and the core version. For a release run, install both from the same
release (see [Install a pinned release](#install-a-pinned-release)); for a
source run, take both from the same checkout and name its commit. Apart from the
older Pi and DeepSeek rows named above, a source run that lacks the install
command or the core version is recorded as a partial source run, not as a
verified release; its Verified release cell says so. A
`NOT RUN` row records a release that was read but never run: it is not
verification. `0.2.2-rc.2` to `0.2.2-rc.4` are `NOT RUN` too.

### Pi 1.5.2 verification

Install the tested Pi release with
`npm install --prefix ./pi-probe @earendil-works/pi-coding-agent@1.5.2`.
The runs used the extension at source `b5a7413`, loaded through Pi's public
`-e` option with a private agent directory and a disposable Agent Chat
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

### Pi 1.7.0 verification

Pi loaded `agent-chat-pi` 0.9.1 with `pi -e <package-dir>`. The package was a `cp -a` copy of `integrations/pi` from a
checkout of tag `v0.9.1` (`d4e8d52`; the run kept no git output). Core `sessionyard` 0.9.1 is the version that the
checkout's virtual environment reported. Not recorded: how the core was installed, and how Pi 1.7.0 was installed
(1.7.0 is the `package.json` version of an existing local tree). The run used Node 24.22.1, a disposable service in a
loopback-only network namespace and a local stub of the Messages API as the model, so no real model ran. It logged no
Pi hook event and never logged `ctx.isIdle()`. Join, end and the busy state come from database rows, footer text and
terminal captures.

- Join and delivery: the binding file had mode 0600. The footer read `stopped (type to resume)`, then `ready` after the
  first prompt. Five questions created while the session was idle were handed 0.7 to 2.7 s after creation. One created
  during a Bash `sleep 15` waited while the instance read `busy` and was handed 13.1 s after creation.
- Replacement: `/reload` and `/resume` joined the original chat session; `/new`, `/fork` and `/clone` began new ones.
  `/quit` ended the instance and removed its binding file. After `/reload` the new runtime started `stopped` and held a
  question until the next prompt.
- Commands: `/name` moved the heartbeat within 0.04 s. `/tree` kept the instance and started no join. A question
  created during `/compact`, during a failed compaction and during branch summarization was handed 11.3, 51.1 and 7.6 s
  after creation, when that work ended. The heartbeat read `busy` meanwhile. The stub answered the four summarization
  requests of the failed compaction with HTTP 500.
- Plan Mode: in Pi's shipped `plan-mode` example, `/plan` gave the footer `plan mode`. A question created then was
  still unhanded 26 s later and was handed after `/plan` off. With `planEntries`, a `planning` entry held a question
  and `executing` released it. A number or a missing field in the entry held it too (footer `paused`). A small
  run-owned extension wrote those entries.
- Rejoin, one observation: the service was paused for 135 s (SIGSTOP, then SIGCONT). The footer read `no live
  instance` once the last confirmed heartbeat was 90.4 s old, and `ready` again 157.8 s after the resume. Do not read
  157.8 s as the package's recovery time. The service was paused, not dead, so the kernel queued Pi's requests. A join
  that Pi had given up on (`REQUEST_UNCERTAIN`) was answered late and created an instance that no worker owned. Two
  rejoins met `BINDING_CONFLICT`, and the third joined once the lease of that instance had lapsed. The burst at the
  resume also used up the 20 connections of the disposable database (HTTP 503 answers). A service that is down and
  then restarted was not run.
- Worker SIGKILL (package loaded by its entry file): the footer read `no live instance` 0.28 s later. There was no
  rejoin in 125 s or after `/new`, as documented. The binding file stayed, and the instance row had no end 23 minutes
  later.
- Sender receipts: the Pi session sent a question through the CLI to a scripted peer, which handed and acked it. Two
  receipt notices reached the stub model; the second repeated the `handed` receipt and added the `acked` one. The rows
  were never marked delivered ([issue #210](https://github.com/mikomiel/agent-chat/issues/210)). Diagnostic runs showed that Pi 1.7.0 sends `message_start`
  for a `triggerTurn: false` message to session listeners only, not to extension handlers, so the package's mark never
  fires.
- `--plan`: a Pi started with `--plan` was in Plan Mode (shipped example: footer `plan`, restricted tools). The
  package reported `plan_mode` false from its first heartbeat, never showed `plan mode` in its footer, and handed a
  question 0.8 s after it was created ([issue #211](https://github.com/mikomiel/agent-chat/issues/211)).
- The 0.9.2 changelog lists a fix for both ([#214](https://github.com/mikomiel/agent-chat/issues/214)). That release was not run.
- Not run: `pi install` and the release assets, the PyPI install of the core, RPC mode, `noticeBodies: true`,
  `toolRoute: mcp`, `/agent-chat-off`, abort, mute, a worker that exits by itself, a receipt acked or answered by an
  operator through the API, the `planEntries` value `planned`, a real model, package 0.9.2, and Pi releases other than
  1.7.0 (`1.6.0` and `1.6.1` included).

### DeepSeek Harness 0.2.2-rc.1 verification

Install the tested DSH release with
`npm install --prefix ./dsh-probe @deepseek-ai/dsh@0.2.2-rc.1`.
The tests ran its real Web profile on loopback with source `b5a7413`, a
private DSH home, a disposable Agent Chat service and test principals.

- A Cordis-created root registered and wrote one mode-0600 binding. After its
  lease expired, the adapter rejoined with the same session ID and a new
  instance ID and binding. Native root disposal ended the new instance and
  removed the binding.
- A root using the Standard preset processed synthetic input with the Web
  prompt's source metadata. The next addressed question reached its native
  inbox, emitted the claim event, and settled as `handed` on the server. This run
  used a deterministic local model stream.

### DeepSeek Harness 0.2.2-rc.5 verification

The run loaded package 0.9.1 and core 0.9.1 from one source checkout of tag `v0.9.1` (`d4e8d52`; the run read no git
state), not from a release install. The core was built from that checkout with `uv sync --python 3.12`. DSH 0.2.2-rc.5
was an existing install, so no install command is recorded. The package was a `cp -a` copy loaded through a Cordis
`insert` row. A second, run-owned test extension loaded beside it. It wrote the launch token to a file and exported
DSH's log records, because DSH 0.2.2-rc.5 prints nothing: `registered` and `subagent_child` were read through it. For
one check it also gained a trigger-file poller. The service was disposable and the model a local stub of the Messages
API, both on loopback. Prompts and `/plan` used the Web RPC.

- Join and delivery: `registered` logged `eligibility=header-origin`. A Web-created root joined at once and stayed
  `stopped` until its first prompt; a subagent child did not join (`subagent_child`). An idle agent was handed a
  question 7.8 and 7.2 seconds after the send; one sent during a 15-second tool call waited for the turn to end and
  was handed 0.2 seconds later.
- Plan Mode: `/plan` held a question in three runs. In two runs it was not handed until 73.5 and 37.0 seconds after
  `/plan off`, when the next Web prompt started a turn. In between, the heartbeat said `busy` and the stub received no
  request. DSH's inbox held a Plan Mode notice in `nextStep`, which 0.9.1 counts as busy ([issue #208](https://github.com/mikomiel/agent-chat/issues/208)).
  The third run could not tell that hold from the package's own Plan Mode check. The 0.9.2 changelog lists a fix for
  this rule ([#213](https://github.com/mikomiel/agent-chat/issues/213)). That release was not run.
- Rejoin: after a 108.5-second freeze of the service, a new instance joined 6.7 seconds after the resume, with the same
  session ID and a new binding, which the next model request carried. The first rejoin attempt failed while the service
  was frozen and left an orphan binding record. After SIGKILL of the worker, chat latched off 4 ms later with no
  rejoin; its binding file and open instance stayed.
- Receipts: the agent sent a question through the CLI, and a scripted peer (a script that used only the product's HTTP
  API, not a second harness) handed and acked it during the running turn. Its `handed` and `acked` receipts reached the
  stub model as two `plugin:agent-chat-receipts` notices, and both rows were marked delivered. The peer's reply was
  handed as an ordinary delivery after the turn. Receipts that arrived while the agent was idle woke nothing; the next
  turn showed both in one notice and marked them.
- End: SIGTERM of DSH ended the instance within 0.1 seconds and removed its own binding file. A root that the test
  extension created and disposed ended its instance 20 ms after `dispose()`. A Web call that disposes a root was not
  found: `workspace/archiveSession` left the worker, the binding file and the open instance unchanged.
- Also ran: a Web Stop (`session/cancel`) held delivery until the next prompt; with no config the package stayed
  inert; `noticeBodies: true` with `toolRoute` `mcp-with-cli-fallback` gave the announcement of the MCP bind line with
  the CLI fallback, and a delivered notice carried its body frame. No MCP server existed, so the MCP route was not
  driven.

These surfaces were not run: leaving Plan Mode through the agent's own tool, a Web call that disposes a root, a rejoin
after `STALE_INSTANCE`, `--receipts` on `message` and `reply`, a muted session holding receipts, and a staged notice
dropped after 5 seconds.

### Claude Code 2.1.332 verification

The run loaded the plugin from source `2ab635b` (`git describe`:
`v0.8.0-22-g2ab635b`, unreleased) with
`claude --plugin-dir <checkout>/integrations/claude-code`. The core and the
plugin came from that one checkout: core 0.8.0 and plugin `agent-chat` 0.8.0.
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
  ([issue #193](https://github.com/mikomiel/agent-chat/issues/193)). For lease
  expiry, the server ended the instance two minutes after its last heartbeat,
  and the same receiver process then joined a new instance. After the worker
  was killed, chat did not rejoin, as the fail-closed latch documents; the
  binding file and the instance, not ended, stayed behind
  ([issue #192](https://github.com/mikomiel/agent-chat/issues/192)).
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

Two gaps from this run are open: the binding file and the un-ended instance that
a killed worker leaves behind ([issue #192](https://github.com/mikomiel/agent-chat/issues/192)),
and the one-prompt delay in announcing the binding after a receiver restart
([issue #193](https://github.com/mikomiel/agent-chat/issues/193)).

### OpenCode 2.4.2 verification

The run loaded package 0.9.1, a copy of `integrations/opencode` that matched source `d4e8d52` (tag `v0.9.1`; the commit
was read from the checkout's HEAD file, and no git command ran), through a `plugins` entry. It ran `opencode serve` on
loopback against a disposable service and a stub of the Messages API, with `delivery: true` unless noted. The core ran
from that checkout's own virtual environment. Not recorded: the core version, how the core was installed, and how
OpenCode 2.4.2 and 2.3.2 were installed (both were existing release directories).

Idle delivery stays `NOT RUN` in the matrix. The [package README](opencode/README.md#tested-releases) lists the points
that a run must show on a `2.3.2` server, and this section does not claim them. No error was forced inside the idle hook.
The idle-hook observations below are partial evidence, not a verification.

- Join and end: the binding file had mode 0600 in a 0700 state directory. A child and a fork did not join. Deletion and
  SIGTERM ended the instance and left no worker.
- Idle hook (partial): a question sent during a turn was claimed 0.056 to 0.204 s after the stub's reply (17 claims on
  2.4.2) and settled `handed`; the next request carried the notice. This section records no match of the inbox id. The times are
  from the reply to the claim. They are not the hook's duration, because the hook's return is not time-stamped. An
  idle session and a plan-agent turn got no claim until the next turn ended (Plan Mode: after switching to the build
  agent). After an interrupt, no claim was seen before the next turn ended; that does not show that the interrupt
  made no hook call.
- Hook hang (partial): three SIGSTOP runs did not fail the turn. It ended 0.015 s after the reply when the hook returned
  at once, and 1.518 s (worker stopped after a tick) and 1.527 s (service stopped after a tick) after it, so the hook
  held the end of the turn for its 1.5 s budget. Nothing was claimed while stopped, and the question was delivered at the
  next turn. No hook error was observed.
- Rejoin: a killed worker was not rejoined within 105 s or after two later turns, as documented. It left its binding
  file, and the instance row stayed open until the service ended it at the next registration of that session (comment
  on [issue #192](https://github.com/mikomiel/agent-chat/issues/192)). After a 112 s freeze of the service, a new instance joined the same session 3.0 s
  after the old one ended. What triggered that rejoin is not shown.
- Open: a new session's first request can precede the join and carry no binding: in all 7 fresh server starts (4 on
  2.4.2, 3 on 2.3.2) and in two sessions on a running 2.4.2 server (joins 65 and 100 ms after the request). After the
  SIGKILL and restart of the server, the first request carried the stored binding of the dead instance. Every session
  was created through the HTTP API, so the TUI route is untested ([issue #217](https://github.com/mikomiel/agent-chat/issues/217)). A fork carried the root's
  binding entry in its first request (2.4.2), and the `session.forked` event carried the root's binding text (2.3.2)
  ([issue #216](https://github.com/mikomiel/agent-chat/issues/216)).
- Also ran on 2.4.2: inert load (no config, delegated child), `delivery` absent (no claim), the continuation cap of 3
  per execution, a binding entry deleted by hand through the HTTP API and restored 0.02 to 0.03 s after a compact call
  and 4.39 s later at the next tick (no compaction dropped it), a second location (no delivery, as documented), server
  SIGKILL and restart, and the `mcp-with-cli-fallback` texts.
- 2.3.2 ran the package's load, join and hook delivery only, plus a direct check of the host's `session.synthetic`
  (admission without waking an idle session), which is host behaviour, not the package's. Not run: the MCP route, an
  error thrown inside the hook, the 22 s no-answer rejoin, an entry that cannot be restored, a stream gap, a TUI attached
  before the first prompt, and the install from the release assets.

### Codex 0.172.0 verification

The plugin came from a checkout of tag `v0.9.1` (`d4e8d52`; no git output was kept). The package was a `cp -a` copy of
its `integrations/codex`, installed from a local marketplace with `codex plugin marketplace add <dir>` and
`codex plugin add agent-chat@<name>`. At the review dialog the run chose "Continue without trusting", then trusted the
hooks with `t` in `/hooks`. The core ran from that checkout's own virtual environment; its version was not recorded.
The published 0.9.1 `.tgz` was not installed by this run. The model was a local stub of the Responses API.

Hook-only means `codex --no-daemon` with `daemon_auto_start = false` in the profile (the default is true on 0.172.0).
The other set-up ran with `appServer`. A plain `codex` start, and `--no-daemon` alone, were not run. The first hook-only
session began before the hooks were trusted and joined from `UserPromptSubmit`. A run-owned probe hook logged every
hook payload. A host-level managed hook layer ran beside the plugin's hooks, unexamined.

- Both set-ups: `SessionStart` at the first prompt of a fresh start started the receiver and worker and joined the
  instance. Questions sent 3, 8 and 13 s into a 15 s tool call were handed by `PostToolUse` about 12, 7 and 2 s after
  the send. Esc fired `Interrupt`, and delivery waited for the next prompt. Idle: hook-only waited 63 s for the next
  prompt; with `appServer`, queued turns handed three questions in 1.1 to 7.7 s.
- Hook-only commands: `/new` and `/fork` fired no hook at the command; `/compact` fired only the probe's `PreCompact`
  and `PostCompact`. The next prompt's `SessionStart` had source `startup`, `fork` or `compact`. `/new` and `/fork`
  started a new instance, and `/compact` announced the same binding again. `/resume` of a thread that the process still
  held fired no hook, and the running instance continued. `codex exec` without `appServer` joined, and with
  `AGENT_CHAT_DELEGATED_CHILD=1` it stayed silent.
- Trust and config, hook-only: the plugin's hooks did not run before trust. A changed `hook.js` asked for a new review
  and ran nothing until trusted; restoring the file removed the dialog. With no config the plugin was inert.
  `noticeBodies: true` and `toolRoute: mcp-with-cli-fallback` ran with no MCP server configured: a notice carried its
  body in a frame, and the fallback binding was 346 bytes longer than the CLI one.
- Receipts: a shell tool call ran `agent_chat.cli send --receipts`, and a scripted peer (not a harness session) handed
  and acked the question. The notice did not reach the model in the turn of the send. Hook-only, it did not reach the
  next short turn or a turn with one 15 s tool call either (no receiver log, so the reason is not shown). In both
  set-ups it reached the model at the first `PostToolUse` of a later turn with five quick tool calls (a 638-byte
  developer message), and the rows were marked delivered.
- Approval: with `appServer` (`-s workspace-write -a on-request`), a command approval left pending for 92 s held
  delivery (the instance read `busy`) until it was answered. The question was handed 0.16 s after the next
  `PostToolUse`.
- Plan Mode: no hook payload carried `permission_mode` `plan` (0 of 260 payloads with the field; values
  `bypassPermissions` and `default`). Three prompts were sent in Plan Mode, two profiles, six payloads. Hook-only, a
  question sent while idle in Plan Mode was handed at the next prompt, as outside Plan Mode, so delivery was not held
  ([issue #218](https://github.com/mikomiel/agent-chat/issues/218)). The first hook-only session stayed in Plan Mode for about 13 minutes, from `/plan` to
  Shift+Tab, and its 19 payloads in that time read `bypassPermissions`. Its `Interrupt` and rejoin runs ran inside that
  session. With `appServer`, a question was neither handed nor woken while Plan Mode was on, and the held questions
  were handed after the next heartbeat, about 25 s after Shift+Tab.
- Rejoin: a killed worker was not replaced, and its instance row stayed live with a frozen heartbeat. A killed receiver
  was restarted by the next prompt. After a service pause past the lease (131.7 s hook-only, 125.9 s with `appServer`),
  queued joins became unowned rows, and chat recovered 90 to 117 s after the resume without manual action
  ([issue #220](https://github.com/mikomiel/agent-chat/issues/220)).
- End: an instance ended within 120 ms of its `SessionEnd`, after a hook-only `/quit` or an app-server stop. The old
  thread of a hook-only `/new` got its `SessionEnd` 60 s later. A hook-only TUI that was killed ended its instance 182.7
  s after its last hook contact. With `appServer`, a killed TUI ended nothing in about 200 s, and an idle question woke
  the thread with no client attached ([issue #219](https://github.com/mikomiel/agent-chat/issues/219)).

These surfaces were not run: a plain `codex` start, a mode switch in a running turn (the TUI refused it), a mode read
or a wake during a pending approval, `appServer` with `codex exec`, `noticeBodies` or `toolRoute` with `appServer`,
`toolRoute: mcp` and any real MCP server, `/clear`, SIGKILL of the app-server, and the `.tgz` install.

CI runs the contract suites with harness doubles. [Issue #41](https://github.com/mikomiel/agent-chat/issues/41)
tracks live-harness CI. Live runs are recorded above for Claude Code, Pi, DeepSeek Harness, OpenCode and Codex.

## Lifecycle transitions

A package meets the same five classes of lifecycle transition, whatever its harness calls them. The table says what a
package must do for each class. Only the `pi` column is filled in: another package adds its own column when its
lifecycle is checked against the rows, so an empty cell makes no claim about that package.

| Transition | A package must | `pi` |
|---|---|---|
| Runtime replaced: the harness unloads the extension runtime and loads another, for a new, resumed, forked or reloaded session | Ask the worker of the old instance to end it, and wait for that worker to exit, up to a bound, before the new one joins; wait the same way for a worker that an earlier failure stopped and that is still exiting. A rejoin starts its worker only after the one it stopped has exited, or at the bound. Neither the request nor the exit proves that the server ended the instance: a join that still meets the old instance is retried after a back-off. Ask for the end on the harness's shutdown event only, never on a "before switch" event that another handler can cancel. Start the new runtime stopped. The native session id keys the chat session, so a replacement that keeps the id returns to its chat session and one that changes it begins another. A latch that turned chat off for the process holds across the replacement. | `session_shutdown` with the reason `reload`, `new`, `resume` or `fork`, which Pi awaits, then `session_start` with the same reason on the new runtime. The handler returns once every worker that is still closing has exited, one that a rejoin stopped included, or after 6 seconds. A rejoin starts its worker only after the old one has closed, or after the same 6 seconds, so a child that never exits holds neither for ever. A join that still meets the old instance, because the `end` failed, is retried after a back-off. No `session_before_switch` or `session_before_fork` handler. |
| Context rewritten in place: compaction, tree navigation | Keep the binding and the native session id, join nothing again and announce nothing again. Evaluate the native state again, and let no claim happen while the harness is not idle. | `session_tree`, `session_compact` and `session_compact_failed` evaluate it again. `ctx.isIdle()` is false during compaction and branch summarization. `before_agent_start` sets the binding section at every turn. |
| Lease lapsed: the last confirmed join or heartbeat is `LEASE_SECONDS` old | Change the footer or status line only, to say that no instance is live. Start no rejoin episode, withdraw no binding and raise no fault because of the lapse: what starts an episode is unchanged, a refusal or an error of the worker. Keep the text until a confirmed heartbeat restores the normal text: a clock that is set back after the lapse does not. | `ctx.ui.setStatus` with `Agent Chat: no live instance`, set by a timer on the monotonic deadline, or by the next poll tick when only the wall clock shows the lapse, as after a suspend. The lapse is latched until a heartbeat is answered without `refused`. |
| Operator abort | Clear delivery eligibility until local input. | `agent_start` with an aborted signal, `agent_settled` with `aborted`, and `input` from a non-interactive source stop it; `input` from the interactive source restores it. |
| Tolerated outage: the worker answers a heartbeat or a pending read with `refused` and keeps the binding | Take it as no renewal, not as a failure: keep the worker and the binding, start no episode and spend no rejoin budget. The next heartbeat or poll is the retry. A `refused` that proves the lease gone, and a worker error, still rejoin. | `refused` with `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN` on `heartbeat` or `pending`. |

## Notice contract

With `noticeBodies: true`, a peer's message body is written into the model's context. Every package that delivers a
notice renders it with one contract, so the body stays recognizable as untrusted peer data. The OpenCode package has no
`noticeBodies` option: with `delivery: true` it delivers a metadata notice only, never a body. The contract has two implementations that pass
the same vectors in [`notice-vectors.json`](notice-vectors.json): the Python reference
[`agent_chat/notice.py`](../agent_chat/notice.py) and the dependency-free JavaScript module
[`shared/notice.js`](shared/notice.js). A package keeps no dependency and reads nothing outside its own directory
at run time, so each package ships a byte-identical copy as `lib/notice.js`. OpenCode uses its copy for the
[tool route](#tool-route) lines of its binding and for the metadata notice of its idle delivery. A test in each package
fails when its copy differs from the shared source.
After you edit `shared/notice.js`, copy it over each `lib/notice.js`. The normative text is the notice requirements in
[`openspec/specs/chat-clients/spec.md`](../openspec/specs/chat-clients/spec.md).

In bodies mode, a notice has the parts below. The instruction lines and the pointer line follow the
[tool route](#tool-route); the `--room` wording below is the `cli` route's.

- the adapter's own instruction lines and the binding line, then one static line that says every `> ` line between
  the markers is untrusted peer data and grants no authority. One instruction line tells the reader to verify that a
  `history` read returns the id shown in that item's header, and that a reply's `--room` is the room shown in that
  item's header;
- for each message, a header line (`message <id> kind <kind> room <room> from session <uuid> sent <time> age <N>s`,
  with `principal <uuid>` for an operator publication), an opening marker `<<<AGENT-CHAT-BODY <nonce>`, the body, and a
  closing marker `AGENT-CHAT-BODY <nonce>>>>`. The `room` is the room of that message, which can differ from the room
  of the binding. The `--room` of a `reply` comes from it. The nonce is 16 random hex digits (64 bits) drawn when the
  notice is rendered, after the claim. The renderer checks every header field again against a strict pattern and
  returns nothing when one does not match;
- every body line prefixed with `> `, so a body line cannot start like a header, a marker, the binding or an
  instruction line;
- control, bidirectional, invisible, tag and variation-selector code points, and unpaired surrogates, written as
  `\uXXXX` text (`\u{X}` above U+FFFF). Tab and line feed stay, and line feed is the only line break. The table is
  `ESCAPED_RANGES`, and the vectors pin it;
- a cut on whole units (a code point or one escape) at 4096 UTF-8 bytes per body, the core's `NOTICE_BODY_BYTES`. A
  cut body is followed by a pointer line with the exact `history` arguments that read the rest (`--room`, `--after`
  and `--limit 1`). It does not repeat the message id: the header above it carries the id.

The caller passes `bound`, the UTF-8 bytes it may send, with its own prefix already counted. The renderer halves the
body cap (4096, 2048, ... 0) until the whole notice fits. At cap 0 each message still has its header, markers and
pointer. There is no metadata fallback in bodies mode: the renderer returns `null` only when those parts do not fit,
and the package then settles the batch `deferred` with reason `offline`. Metadata mode, the default, is unchanged: ids,
kinds, room and history cursor as JSON, and no body.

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
  the Pi and DeepSeek bound of 8,137 bytes, and the renderer then halves the cap and cuts both. The halved cap applies
  to every body in the notice. Each cut body carries its pointer line, and the notice stays within `bound`. The
  vectors `two-bodies-of-650-carriage-returns-are-both-packed` and
  `two-bodies-of-650-carriage-returns-are-cut-by-halving-after-the-claim` pin this case.
- A retry batch is claimed whole, up to 16 messages. At body cap 0, 16 frames and the adapter's own lines take 7,052
  bytes in the shared suite's fixtures, and 7,685 bytes when every header field is at its widest. Both fit the Pi and
  DeepSeek bound of 8,137 bytes, and a test in each of those packages holds the widest case to it. `claude-code` has no
  fixed bound, because its announcement comes out of the same 10,000 bytes: [its README](claude-code/README.md) gives
  the room that is left. `codex` has no fixed bound either, and 16 frames at their widest exceed its 6,000-byte cap:
  [its README](codex/README.md) gives the numbers.
- The table of escaped code points is fixed. A code point that a later Unicode version makes invisible stays
  unescaped until the table and the vectors change.

## Tool route

The optional config key `toolRoute` says which Agent Chat surface the binding, the notice and the Codex wake tell the
model to use. It is a deployment fact, not something a package detects. Every package accepts the same three values,
and refuses every other value the way it refuses a wrong `noticeBodies` type: `loadConfig` returns `null`, chat stays
off and nothing is logged. `"MCP"`, `""`, `"http"`, `null`, a number, a boolean and an array are refused. The key set
stays closed, so an unknown key next to `toolRoute` is still refused.

| Value | What the text tells the model |
|---|---|
| absent, `"cli"` | The Agent Chat CLI: `AGENT_CHAT_INSTANCE_FILE` set to the binding's `instance_file` and the declared python with `-I -m agent_chat.cli`. The route lines are byte-identical to the text before `toolRoute` existed. In `pi`, `deepseek`, `claude-code` and `codex` the binding then ends with the [receipts sentence](#sender-receipts), save the one case that section names. |
| `"mcp"` | The tools of the MCP server named `agent-chat`: `bind` (when the server has it), `who`, `history`, `send`, `ack` and `reply`. The text says not to run the CLI, and it carries no CLI argument. |
| `"mcp-with-cli-fallback"` | The `mcp` bind line, then one line with the tools and the CLI: "Use who (room, online=true), history (room) and send (room, recipients, UUID key, body). Only if MCP is unavailable, set AGENT_CHAT_INSTANCE_FILE to exactly instance_file below and run the declared python with -I -m agent_chat.cli." Then the retry rule: "Reconcile an uncertain send or reply before retrying: keep the same key, recipients and body, and never replay it automatically on the other transport." The CLI's own `--help` names its arguments. The notice names its own CLI from the binding line below it, after the `mcp` use line: "Only if MCP is unavailable: AGENT_CHAT_INSTANCE_FILE=instance_file python -I -m agent_chat.cli (both below); never auto-replay an uncertain send or reply across transports." The Codex wake points at the binding's CLI line and keeps the no-replay clause: "Only if MCP is unavailable, use the binding's CLI; never replay an uncertain send or reply automatically on the other transport." |

The text names the server and its tools, never a callable name. A harness prefixes MCP tools its own way (Claude Code
`mcp__<server>__<tool>`, OpenCode `<server>_<tool>`), and the model takes the name from its own tool list. So the same
text works in every package.

What an `mcp` route needs, outside this repository:

- An MCP server entry named `agent-chat` in the harness configuration.
- Write tools on that server for `ack`, `reply` and `send`. The product's optional MCP service is read-only unless it
  runs with `enable_writes: true` (product [README](../README.md), "MCP (optional)").
- A way for that server to act as this session. The product's MCP service authenticates every request with the
  instance token, which changes at every rejoin, and it has no `bind` tool. The text tells the model to call `bind`
  with the exact `instance_file` only when the server exposes `bind`, for example a per-session stdio server that takes
  the binding at run time.

Rejoin. A rejoin already replaces the binding in every package, and the binding says the previous `instance_file` is
no longer valid. On the `mcp` routes the binding also says to call `bind` again whenever a later binding gives a
different `instance_file`, and every notice says to bind its `instance_file` first when it is new. A model that missed
the new binding still re-binds. No protocol field or state is added.

Self-contained notices. A notice can be the first Agent Chat text a model sees: a Claude Code idle wake can follow a
join that no hook has shown. So a notice never depends on the binding having been shown: the `cli` notice names the
CLI form, the `mcp` notice says to bind its `instance_file` first when it is new, and the fallback notice names its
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
its newline too; in metadata mode it has 2 bytes left. The Codex wake points at the binding's CLI line.
The binding is outside that rule and takes more room on the `mcp` routes; the fallback binding puts the tools and the
CLI in one line to keep it short. With the test fixtures' short interpreter, state directory and session id, and every
other field at its widest:

| Budget | `cli` | `mcp` | `mcp-with-cli-fallback` |
|---|---|---|---|
| Notice lines before the first frame, metadata mode | 874 | 699 | 872 |
| Notice lines before the first frame, bodies mode | 1,189 | 952 | 1,125 |
| Pointer line of a cut body | 120 | 116 | 116 |
| 16 widest frames at cap 0, as rendered, Pi and DeepSeek bound 8,137 | 7,685 | 7,384 | 7,557 |
| Longest binding (63-character host) in `claude-code`, cap 4,096; `codex` is one byte shorter, cap 2,048 | 1,119 | 1,261 | 1,465 |
| Codex wake prefix, test limit under 800 | 655 | 608 | 737 |

The binding caps the interpreter path and the state directory together. With a 63-character host, a UUID session id
and plain ASCII paths, `codex` leaves 940 bytes on `cli`, 798 on `mcp` and 594 on the fallback route, and `claude-code`
leaves 2,987, 2,845 and 2,641. One byte more refuses at start with `CHAT_BINDING_TOO_LONG` in both packages: no worker
joins, chat stays off and the first hook says so once. When the worker's join reply gives a binding that does not fit (a
host outside the core's grammar), the join ends at once with the same code, and a reply that lacks a field of it ends the
join with `CHAT_PROTOCOL_INVALID`. A malformed success answer to the registration is no join reply: the worker reports
`REQUEST_UNCERTAIN`, which starts the bounded rejoin. A test in each of the two packages pins its numbers. They include the
[receipts sentence](#sender-receipts) that the binding of these two packages carries: without it `codex` left 994, 855
and 651 bytes, and `claude-code` 3,041, 2,902 and 2,698.

A hook that still has to show the binding shares its output cap with it, and the interpreter path is in both. So
`claude-code` and `codex` check the fit before the claim, in both modes (#167, #172):

- `batchFits(count, { joined, python, bound, bodies, route })` in [`shared/notice.js`](shared/notice.js) says whether
  `count` messages are certain to render in `bound`. A yes holds for any valid messages. In metadata mode it renders
  `count` rows at their widest. In bodies mode it adds the widest frame at body cap 0 (`WORST_FRAME_BYTES`, 406 bytes)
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
keepalive, and that is unchanged.

One source. [`shared/receipts.js`](shared/receipts.js) is the state machine: when a poll is due, which rows of an answer
may be shown, which ids to mark and which ids are tracked. It is pure and does no I/O.
`renderReceiptNotice(rows, budget)` in [`shared/notice.js`](shared/notice.js) writes the text and returns
`{ text, ids }`, or `null` when no row fits. Each of the four packages ships byte-identical copies as `lib/receipts.js`
and `lib/notice.js`, and a test in the package fails on a difference. `opencode` keeps its `lib/notice.js` copy only.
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
  *Capability gate.* The core's worker names `capabilities: ["receipts-cancel"]` in its join reply, and a package sends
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
  (`RECEIPT_SECONDS` in `agent_chat/instance_worker.py`), stays as the backstop for a request that nothing ends. The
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
- **A staged notice is checked again when it is output.** `deepseek`, `claude-code` and `codex` stage a notice and output it
  at a later boundary, and the session may be muted by then. At the boundary the package asks the server nothing and
  uses the latest `muted` flag that a worker answer carried: a `receipts` answer, with rows or without, and the `status`
  answer of a claim. A `status` answer without a boolean `muted` makes the flag unknown. A heartbeat answer carries none. It drops the notice unless that flag is `false` and the request that
  staged the notice was sent at most 5 seconds before, so an answer read late, after a suspend, is never fresher than
  its request. The four packages count those seconds on the wall clock, so a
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
poll is due, and it stays due until then. `claude-code` and `codex` do the same in the pass that follows a hook's reply.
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

- No live run has shown a receipt reach a real model. The [compatibility table](#compatibility) records receipts in
  three live runs, each with a local stub as the model, and its `NOT RUN` rows stay `NOT RUN`. On Pi 1.7.0
  the first `pi` confirmation, a `message_start` with the message's own `details` object, never came: Pi emits no
  extension event for a `triggerTurn: false` message, so `pi` showed the same receipts again in each later turn and
  never marked them ([issue #210](https://github.com/mikomiel/agent-chat/issues/210)). `pi` now confirms from the
  session tree. That follows the Pi 1.7.0 source and has run only against a harness double. On DSH `0.2.2-rc.5`,
  `deepseek` showed both receipts to the stub model and marked both rows delivered; the confirmation follows the DSH
  `0.2.2-rc.1` and `0.2.2-rc.5` sources. On Codex 0.172.0, `codex` did the same at the first `PostToolUse` of a later
  turn, in both set-ups; hook-only it showed nothing in the next short turn or in a turn with one 15-second tool call,
  and the reason is not shown. The `claude-code` run did not exercise receipts. The hook receipts of `claude-code` and
  `codex` are the hook protocol's own, and one test each drives them through the real hook command, receiver and socket
  with a worker double.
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
- **Server serialization (residual, #175).** The core takes the row of the instance for every authenticated request of
  that instance, so a receipts request that stalls inside the server holds the row, and the next request of the same
  instance waits for it on the server. A cancel and the worker's deadline end only the package's wait: the server
  finishes the request. So "a receipts request gives way" holds client-side only. The wait is bounded by the server's
  `lock_timeout`, 3 seconds. Measured against a real server with a receipts transaction held open: released after 1
  second, a concurrent `pending` waited 1.04 seconds and answered normally; never released, it answered 503
  `DATABASE_UNAVAILABLE` after 3.01 seconds, which the worker reports as `SERVICE_UNAVAILABLE`. That is a brief outage
  on `pending`: no rejoin, chat stays on, and the next poll asks again, and the hook or the delivery poll that sent it
  delivers nothing. A POST that meets the same timeout, a `claim` or a `settle`, answers `REQUEST_UNCERTAIN` by the
  client's mapping of a 5xx on a submitted request (`agent_chat/client.py`). A `claim` is not sent again: the worker
  that gets it exits, so the package rejoins. A `settle` that gets a 5xx or no status is sent again every 0.5 seconds
  until 1 second before the worker's 20 second request deadline (#188), so it fails only behind a stall longer than
  that. That is why no package sends one first after a cancel. The next item measures the same wait for a read of
  another instance. A receipts request takes milliseconds when the server is healthy, so this needs a stall in the
  server itself. The packages cannot end work on the server, and this change does not remove it.
- **A stalled server read blocks the event-writing requests of every instance.** A read of the core holds the event
  clock shared until its transaction ends: `pending`, `status` and `history` do. A `claim`, a `settle` and a `send` of
  any instance need the clock exclusively. A read that stalls for more than 3 seconds, the server's `lock_timeout`,
  therefore holds them until each is refused with 503 `DATABASE_UNAVAILABLE`, which the client reports as
  `REQUEST_UNCERTAIN` for a POST. The `pending`, the heartbeat and the `status` of other instances pass. A worker that
  gets `REQUEST_UNCERTAIN` for a `claim` exits, and its package rejoins. A `claim` leaves no row, and the message is
  offered again after the rejoin. The worker sends a refused `settle` again until its deadline, about 19 seconds after
  it started (#188). Only a stall that outlasts that ends the worker and leaves the attempt to close as `uncertain` with
  `claim_expired`, and that message is not offered again (#174). The in-process `Adapter` (`agent_chat/adapter.py`)
  sends a settlement once, so for it a refusal after 3 seconds already does that. This exists without receipts. Measured
  once on `main` (`6f3b1dd`, before #188), outside the test suite, through the real worker, with a `pending` of one
  instance stalled for 3.5 to 8.3 seconds: a second instance with a message waiting got `REQUEST_UNCERTAIN` 3.01 seconds
  after its request in 12 of 12 trials, 6 `claim` and 6 `settle`. `status` and `history` take the same lock and were not
  stalled in that run. A stalled receipts read gave the same result in 12 of 12 on that commit. Since #189 the receipts
  reads take no clock, so a stalled one no longer delays another session. It still holds its own session's rows, and a
  request of that session that takes the clock first (its own send, a rejoin, a mute, or its `status`, `pending` or
  `history` read) waits on them and carries the stall to every writer. #189 is in no release up to `v0.8.0`: every
  server from `v0.1.0` to `v0.8.0` has both older receipts routes and takes the shared clock in them, so a released
  worker, which reads the older route, still delays every writer with a stalled receipts read there, as it did on
  `6f3b1dd`. A worker of this change reads only the feed route and marks only at the mark route of the feed, and those
  servers lack both: it gets `404 NOT_FOUND` at once for either and takes no clock, so it adds no such stall, even for a
  mark kept across a rollback of the server. `receipts-cancel` is a capability of the worker,
  not of the server, so it says nothing about the server a worker talks to. Receipts add requests, though not clock
  holders. A busy session polls at most every 5 seconds (`POLL_MS` in `shared/receipts.js`), so it sends at most 12 receipts
  requests per minute. A driver on schedules modelled on the packages', with an empty feed, sent 9 to 12 per minute, and
  the worker let 7 to 9 `pending` reads per minute through to the server, because it answers an empty `pending` from
  memory for 2, 4 and then 8 seconds (`pending_delay` in `agent_chat/instance_worker.py`). On those numbers receipts are
  more than half of the reads of a busy session. A receipts request is one request to the server: its answer carries
  the `muted` flag of the session, so it adds no `status` read, which takes the clock. A shown notice adds one
  `receipts_delivered`. `status` is read only inside a delivery, and no package sends `history`. A worker that reads the
  feed route of a server up to `v0.8.0` gets `404 NOT_FOUND` and answers `refused`: its package shows no notice, the
  rows wait on the server, and the worker asks neither `status` for the flag nor the older route. A mark that the
  package kept gets the same answer from the mark route of the feed. Tracked in #176.
- **A claim can run on the server and still be reported uncertain (#177, narrowed, not closed).** The client's request
  timeout is 3.0 seconds, and the server's `lock_timeout` is 3 seconds. The server stamps a `claim` when it reaches
  the route, and refuses an admission that ends 2.25 seconds or more after that stamp: the lock limit less 0.75
  seconds (`REQUEST_MARGIN_SECONDS`), kept for the commit, the response and its transit. It rolls that admission back
  and answers 503 `DATABASE_UNAVAILABLE`, which the client reports as `REQUEST_UNCERTAIN`. No attempt is recorded
  after the client has given up, so the message is offered again after the rejoin. The expiry and reconciliation done
  before the admission still commit (`agent_chat/api.py`, `agent_chat/storage.py`, `agent_chat/deliveries.py`). What
  remains is an admission that ends before the 2.25 seconds and is followed by a commit, a response and a transit that
  together take longer than the 0.75 seconds left. The client counts its 3 seconds from its send and the server counts
  from the arrival of the request at the route, so the margin also pays for the transit of the request. That `claim`
  runs on the server and is still reported `REQUEST_UNCERTAIN`. Nobody settles that attempt, so it closes as
  `uncertain` with `claim_expired`, and that message is not offered again (#174). A `settle` has no such bound: a late
  one commits the outcome the worker reported. Issue #177 stays open.
- A receipt that waits while the session is muted, idle, stopped or in Plan Mode is not lost: it stays on the server until
  a later poll finds the session able to show it, or the message expires.
- `codex` reads Plan Mode from its app-server, and only with `appServer` and a bound thread. That read gives the thread's
  mode, the one the next turn takes; no request reads the mode of the turn that runs, so a switch during a turn holds
  output from the next read on. Without `appServer`, or while the thread is unbound, `codex` follows the hook's
  `permission_mode` hint, as `claude-code` does, and a stale hint can let one notice into a turn in Plan Mode.
- The output-time check cannot see a mute that lands after the last answer that carried the flag and less than 5 seconds
  before the output. The notice is then shown and its ids are marked, and the next poll sees the mute. A notice is data,
  not an instruction, so the cost is one notice shown to a session that was just muted.
- `pi` hands its notice to Pi in the pass that got the answer, but Pi holds a `triggerTurn: false` message while a run is
  active and appends it at the end of the running turn, after the assistant message and every tool result, or when the
  run ends if that comes first (the Pi 1.5.0, 1.5.2 and 1.7.0 source). The mute window on `pi` therefore extends to the end of
  that turn, tool calls that have not started included, and the package cannot withdraw the message.
- A notice is output only at a boundary within 5 seconds of the request that staged it: a second prompt or tool event in
  `claude-code` and `codex`, a pre-step in `deepseek`. A staged notice holds the next poll until a boundary shows it or
  drops it, so a session whose boundaries are always more than 5 seconds apart drops each notice, and its receipts
  arrive late or not at all. A late notice deletes no row: the feed offers a receipt while its message is retained and
  the session can still read its room.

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
  `agent_chat/models.py`. The notice's default body cap is pinned the same way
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

- **Version.** `version` in `package.json`, and in `.claude-plugin/plugin.json`
  or `.codex-plugin/plugin.json` where a package has one, equals `version` in
  the root `pyproject.toml`.
  release-please bumps them with the project version (`extra-files` globs in
  `release-please-config.json`).
- **Name.** `agent-chat-<harness>`. `npm pack` names the release asset after
  it: `agent-chat-<harness>-<version>.tgz`.
- **Contents.** A `files` allowlist lists the entry points, `lib/`, `scripts/`,
  `hooks/`, `.claude-plugin/`, `.codex-plugin/` and `README.md` that the package needs, so
  `test/` stays out of the tarball. Every other top-level path of the
  directory belongs in `files`. The repository `LICENSE` is in every tarball
  too: the pack step adds it, because npm packs only files inside the package
  directory, so a package directory holds no copy of it.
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

The variable names the private `0600` config file. `AGENT_CHAT_DELEGATED_CHILD=1`
keeps a harness process that a session starts on purpose from joining chat.

`tests/test_release_artifacts.py` pins this rule for every directory under
`integrations/` except `shared/`, which holds the notice source that the
delivering packages copy into their own `lib/` and is never packed alone. `scripts/check_release_artifacts.py` packs the directories and
checks the built artifacts. The pack step refuses a link or special file in a
package directory, and the output directory must hold no link. The checks:

- The sdist holds every tracked integration file as a regular file, and the
  wheel holds no `integrations` path.
- There is one tarball per directory with its entry points, the repository
  `LICENSE` and without `test/`.
- A tarball holds only regular files and directories under `package/`. The
  archive headers are read as written: no `.`, `..`, empty or backslash
  segment and no duplicate.
- `SHA256SUMS` has one line per tarball in the GNU text form
  `<64 lowercase hex digits><two spaces><tarball name>`, with LF line endings
  and a name of letters, digits and `._+-`. The install block below checks
  every line of the file against that form before it selects one, and
  accepts nothing else.

The release workflow `release-integrations.yml` runs the script before it
attaches the tarballs to the draft release, and publishes the release after.

## Install a pinned release

A GitHub Release `v<version>` carries one tarball per integration,
`agent-chat-<harness>-<version>.tgz`, and `SHA256SUMS` over them. Install the
core and the integration from the same release: an integration is tested only
with the core of its own version. Releases up to and including `v0.9.0` carry
no integration assets, and those up to and including `v0.8.0` no Claude Code
marketplace manifest, so use a release after `v0.9.0`.

1. **Core.** Install the PyPI distribution `sessionyard` at the same version,
   as the product [README](../README.md#install-and-run) describes. The
   import is `agent_chat`. Do not install `agent-chat` from PyPI: that name
   belongs to an unrelated project. A client install,
   `sessionyard==<version>`, is enough for an integration, because
   `agent_chat.instance_worker` imports without psycopg. The service host adds
   the `server` extra. Each integration runs the worker with the interpreter
   that its config file names in `python`, so point `python` at an interpreter
   that has this version installed. For `pi`, `deepseek`, `claude-code` and
   `codex`, `python` must be the interpreter itself, not a wrapper or a
   launcher: the cancel signal (`SIGUSR1`) goes to the process that the package
   starts, and only the worker handles it.
2. **Download, verify and extract the tarball** of the harness (`pi`,
   `deepseek`, `claude-code`, `opencode` or `codex`) in one block. The block needs `bash`, `curl`,
   `tar` and GNU coreutils `sha256sum`. macOS has no GNU `sha256sum`: install
   coreutils with Homebrew (`brew install coreutils`) and put its `gnubin`
   directory first on `PATH` in the shell that runs the block:
   `PATH="$(brew --prefix coreutils)/libexec/gnubin:$PATH"`.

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
   dir="<absolute-directory>/agent-chat-${harness}-${version}"
   (
     set -euo pipefail
     asset="agent-chat-${harness}-${version}.tgz"
     base="https://github.com/mikomiel/agent-chat/releases/download/v${version}"
     work=$(mktemp -d)
     trap 'rm -rf "$work"' EXIT
     cd "$work"
     curl --fail --location --remote-name "${base}/${asset}"
     curl --fail --location --remote-name "${base}/SHA256SUMS"
     test "$(LC_ALL=C grep -cavEx '[0-9a-f]{64}  [A-Za-z0-9._+-]+' SHA256SUMS)" -eq 0 || { echo "SHA256SUMS holds a line outside the GNU text form (<digest>  <name>, LF endings)" >&2; exit 1; }
     awk -v name="$asset" '$2 == name' SHA256SUMS > asset.sha256
     test "$(wc -l < asset.sha256)" -eq 1 || { echo "SHA256SUMS needs exactly one line for ${asset}" >&2; exit 1; }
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
| Claude Code | tag `v<version>`, or `agent-chat-claude-code-<version>.tgz` | `claude plugin marketplace add mikomiel/agent-chat#v<version>`, then `claude plugin install agent-chat@agent-chat`. Offline: extract the tarball and run `claude --plugin-dir <extracted-dir>`. |
| Pi | `agent-chat-pi-<version>.tgz` | `pi install <absolute-extracted-dir>`. Pi loads a local path in place, without copying it. |
| DeepSeek Harness | `agent-chat-deepseek-<version>.tgz` | Set the `name` of the Cordis `insert` row to `<absolute-extracted-dir>/extensions/agent-chat.js`. See the [package README](deepseek/README.md#install). |
| OpenCode | `agent-chat-opencode-<version>.tgz` | Put `<absolute-extracted-dir>` in `plugins` in a global `opencode.jsonc`. See the [package README](opencode/README.md#install). |
| Codex | `agent-chat-codex-<version>.tgz` | Point the local marketplace entry at `<absolute-extracted-dir>`, enable the plugin and trust its hooks. The `.tgz` install has not been run; a source run on Codex 0.172.0 installed a copy of the package directory from a local marketplace. See the [package README](codex/README.md#install). |

Claude Code installs by tag through the repository's `.claude-plugin/marketplace.json`.
`claude plugin marketplace add owner/repo#<ref>` pins the catalog to a ref, so
a tag pins the plugin. Claude Code installs a new copy only when the plugin
version in `plugin.json` changes, so each release moves it to the new product
version.

Do not use `pi install git:github.com/mikomiel/agent-chat@v<version>`. The Pi
package root is `integrations/pi/`, and the Pi documentation describes no
subdirectory selector for a git source (not checked against the Pi source). Pi
installs from the extracted tarball.

A harness package that lands later follows the same rule: its tarball is
`agent-chat-<harness>-<version>.tgz`, and its README names the install step for
that tarball.

Then configure the integration as its README describes.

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
