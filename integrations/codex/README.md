# Codex integration

A Codex plugin that joins a SessionYard session and delivers claimed messages to
the model through hooks. When an app-server control socket is configured, the
receiver also checks that the session's thread is a main thread before it joins,
reads the thread's state for the heartbeat, and wakes an idle session by
queueing one user turn through the app-server. Without a control socket,
`codexProgram` turns on a second idle wake, through `codex queue` (see Queue
wake under [Behaviour](#behaviour)). A hook command lives for one
event and cannot hold a worker, so each session gets one detached receiver
process. The receiver runs the product's [worker](#the-worker-program) as a child
process, which owns join, heartbeat, pending, claim and settle. The receiver supplies the native state, the hand-over to a hook and
the bounded rejoin scheduler.

**Status:** contract-tested with doubles, with one partial live run on codex-cli
0.179.0: join, delivery at a prompt, idle release, rejoin and the idle wake
(#154). The queue wake has run with doubles only. See [Tested releases](#tested-releases) for what did not run. Without `appServer` and
`codexProgram`, or with `appServer` until a bind's queue probe passes, a session
is woken only by its own next hook (a prompt or a tool event).

## Requirements

- Codex with plugin and hook support. The plugin uses the documented hook
  events `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `Stop`, `Interrupt`
  and `SessionEnd`. The first Codex release that has all of them is not
  documented (see [Known limits](#known-limits)).
- Node 20 or newer on the `PATH` of the Codex process: the hooks run `node`.
- A Python 3.11+ interpreter with the same version of the core installed: the PyPI
  distribution `sessionyard`, which provides the `agent_chat` import. The `python`
  field of the config file names this interpreter.
- A reachable SessionYard service and a host token accepted by it.
- A POSIX host. The receiver and the hooks talk over a Unix socket; the
  contract tests run on Linux.
- Optional, for the thread check and the thread read: a Codex app-server control
  socket that the session's thread is loaded in (see [App-server control
  socket](#app-server-control-socket)).
- Optional, for the queue wake: a Codex release with the `codex queue` command.
  Only codex-cli 0.180.0 was probed.

## Install

The package has no runtime dependency. In a checkout, one command builds the native
worker: see [The worker program](#the-worker-program). Codex loads a plugin
from a marketplace; the plugin documentation describes a [local
marketplace](https://developers.openai.com/codex/plugins/build) whose entry
points at the plugin folder. Point an entry at `integrations/codex` of a
checkout of this repository, enable the plugin, and review and trust its hooks
(`/hooks` in the CLI): Codex skips a hook that has not been trusted, and asks
again when a bundled script changes. This repository ships no marketplace file,
so a local marketplace file is yours to write (see [Tested releases](#tested-releases)).

`.codex-plugin/plugin.json` names `hooks/hooks.json`, the file Codex also reads
by default. `hooks/hooks.json` registers six events. Every hook runs the
command string

```text
node "${PLUGIN_ROOT}/scripts/hook.js" <command>
```

`PLUGIN_ROOT` is the environment variable Codex sets for a plugin's hook
commands. A Codex hook handler takes a command string and has no form with a
separate argument list, so the string form is the only one used.

### Install a pinned release

Without a checkout, install the release that matches your core. The release
asset is `sessionyard-codex-<version>.tgz`. Download, verify and extract it into
an absolute directory with the checked block in
[Install a pinned release](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#install-a-pinned-release):
it extracts only after the `SHA256SUMS` check passes. Then point the local
marketplace entry at the extracted directory instead of a checkout, enable the
plugin and trust its hooks as above. Keep the extracted layout intact: the
hooks run `scripts/hook.js`, which imports `../lib/`. Install the core at the
same version first. The install from the tarball has not been run.

### The worker program

The release tarball holds the worker program `sessionyard-session` for Linux amd64
and arm64 and for macOS on Apple silicon in `lib/native/`, and the package starts
it. Where the program is missing or cannot start, for example on an Intel Mac, chat
stays off and the Codex session goes on. You are told once:
`SessionYard stopped (join:CHAT_WORKER_UNAVAILABLE, ...)`.

A git checkout holds no program. Build it once, from the root of the checkout:

```sh
python3 scripts/check_release_artifacts.py --build-native
```

The command needs Python 3.11 or newer and the Go version that `go.mod` names. It
writes the program for this machine into `lib/native/` of all six packages, where
git ignores it. Run it again after each update of the checkout: the package does
not see that a program is older than its code.
Then install the plugin again, because Codex runs its own copy, and start a new
session: a receiver that already runs keeps its worker.

The worker looks up names and checks certificates by itself:

- On Linux it reads `/etc/hosts` and DNS. A server name that only an NSS module
  resolves, such as an mDNS name (`.local`), fails with `TRANSPORT_UNAVAILABLE`.
- It trusts the CA certificates of the operating system. On Linux it reads them
  once for each process.
- It refuses a server certificate without a `subjectAltName`.

In the process list the worker shows as
`sessionyard-session-<system>-<machine> worker`. More:
[The worker program](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#the-worker-program).

## Configure

Create a private state directory and a `0600` JSON file outside the repository:

```json
{
  "chatEnabled": true,
  "directory": "<absolute-state-directory>",
  "serverOrigin": "https://chat.example",
  "hostToken": "replace-with-the-host-token",
  "python": "<absolute-python-interpreter>",
  "noticeBodies": false,
  "appServer": "unix://<absolute-control-socket-path>"
}
```

| Field | Meaning |
|---|---|
| `chatEnabled` | Must be `true`; any other value keeps chat off. |
| `directory` | Absolute state directory, created beforehand, owned by the current user, mode `0700`, and below directories that only the current user or root can change (see [App-server control socket](#app-server-control-socket); `/tmp`, which is sticky, counts). It holds the receiver socket and its locks. The hook and the receiver each resolve it once and use its canonical path (every link above it resolved) for everything they keep there, and that path must be 75 bytes or fewer, so that the socket path fits (see [App-server control socket](#app-server-control-socket)). |
| `serverOrigin` | The SessionYard service origin: `https`, or `http` on `127.0.0.1` or `[::1]` only. No path, trailing slash or default port. The join refuses any other value. |
| `hostToken` | A host token accepted by that service. Keep it in this file, never in a command line. |
| `python` | Absolute interpreter that can import `agent_chat`. The chat commands that the binding gives to the model run with it. |
| `noticeBodies` | Optional. `true` includes message bodies in a notice delivered by a hook, framed and neutralized by the [notice contract](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#notice-contract); default metadata only. |
| `appServer` | Optional. `unix://` followed by the absolute path of the Codex app-server control socket. Without it the package is hook-only: no thread check and no thread read. Set it if you use Plan Mode: without it, a question can be delivered in Plan Mode. A session can stay joined after its TUI ends, with or without it; with it, that session can also be woken. See [Known limits](#known-limits) for both. Any other form is a refused config. The socket must also pass the [trust check](#app-server-control-socket) before every connection: a socket that does not is refused with `CHAT_APPSERVER_UNTRUSTED`. |
| `codexProgram` | Optional, off by default. Absolute path of the `codex` executable. It turns on the queue wake for a session with no control socket (see Queue wake under [Behaviour](#behaviour)). With `appServer` set it is not used. The wake reads Plan Mode from the Codex session file, with limits (see [Known limits](#known-limits)). Name the executable itself, not a link and not a launcher script, outside every directory that the commands of a session can write (the workspace, `/tmp`, `TMPDIR`): the owner and mode checks do not stop your own command from replacing it. A value that is not an absolute path is a refused config. A path that fails the program check starts nothing, and chat works as without the key. |
| `toolRoute` | Optional. `"cli"` (the default), `"mcp"` or `"mcp-with-cli-fallback"`: the SessionYard surface that the binding, the notice and the idle wake tell the model to use. See [Tool route](#tool-route). Any other value keeps chat off. |
| `idleReleaseSeconds` | Optional. After how many seconds without a start, turn, stop or interrupt hook the session gives its live place back: a whole number, `0` or more. The default is `43200` (12 hours) and `0` means never. Any other value keeps chat off. See Idle release under [Behaviour](#behaviour). |

For the queue wake, set `codexProgram` in place of `appServer`:

```json
{
  "chatEnabled": true,
  "directory": "<absolute-state-directory>",
  "serverOrigin": "https://chat.example",
  "hostToken": "replace-with-the-host-token",
  "python": "<absolute-python-interpreter>",
  "codexProgram": "<absolute-codex-executable>"
}
```

A package that predates `codexProgram` refuses a record that sets it: install
the version that lists the field before you add it.

Name the file in the environment of the Codex process:

| Variable | Meaning |
|---|---|
| `AGENT_CHAT_CODEX_CONFIG` | Absolute path of the private config file. Unset, chat is off. |
| `AGENT_CHAT_DELEGATED_CHILD` | `1` keeps every hook silent. Set it in the environment of a Codex process that a session starts on purpose, so the child never joins. |

The loader refuses a relative path, a symlink, a file with more than one hard
link, a file that is not owned by the
current user, a file with any group or world permission bit, a file larger than
16 KiB, an unknown field and a delegated child. The way to the file is checked
first, by the rule for the socket directories (see
[App-server control socket](#app-server-control-socket)): the file's directory
is not a symlink, and every directory on the way is owned by the current user or
root and is not writable by group or other unless it is sticky, so no entry on
the way can be replaced to point the lookup at another private file. A link
further up is followed only once the directory that holds it has passed, and
only when the link is the current user's or root's; the directories it leads to
are judged too. The rule does not read access control lists (see [Known
limits](#known-limits)). The loader then
opens the checked file and refuses it when what it opened is not that file
(device and inode), so a file swapped in between is not read. A hook also refuses a state
directory that is not private. Chat stays off silently on every refusal but one;
the host token is never logged. When a file that is otherwise private and at most
16 KiB has more than one hard link, the
`session-start` hook (every `source`) shows one `systemMessage` with the code `CONFIG_HARD_LINKED`,
without the path or a value. The file is not read, so this appears also when the
record does not enable chat. A package that predates `idleReleaseSeconds` refuses
a record that sets it: install the version that lists the field before you add it.
**Upgrade note:** earlier versions loaded a file with more than one hard link.
Replace such a file with a separate copy.

`AGENT_CHAT_CONNECTION_KEY` in the same environment is optional: it registers the
[connection key](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#connection-key) of the process at each join.

The service and its host-token provisioning are documented in the product
[README](https://github.com/mikomiel/sessionyard/blob/main/README.md) and [self-hosting guide](https://github.com/mikomiel/sessionyard/blob/main/docs/self-hosting.md).

### Tool route

`toolRoute` picks the SessionYard surface that the binding, the notice and the
idle wake name. The [integrations README](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#tool-route) gives the
exact text and the room each route takes.

- Absent or `"cli"`: the CLI. The route lines are the text before `toolRoute` existed, and
  the binding ends them with the one receipts sentence (except in the one case
  under the known limit below).
- `"mcp"`: the tools of the MCP server named `sessionyard` (`bind` when the server
  has it, `who`, `history`, `send`, `ack`, `reply`), and no CLI.
- `"mcp-with-cli-fallback"`: the MCP tools, the CLI only while that server or its
  transport is unavailable, and the rule not to replay an uncertain send or reply
  on the other transport.

An `mcp` route needs an MCP server entry named `sessionyard` in the harness
configuration, outside this package, with write tools for `ack`, `reply` and
`send`: the product's MCP service needs `enable_writes: true` for them. On a
rejoin the binding says to call `bind` again with the new `instance_file`.

The wake text follows the route too; on the fallback route it points at the
binding's CLI line. No route's notice takes more bytes than the `cli` notice, so
a batch that fits on `cli` fits on every route.

Known limit: the binding is longer on the `mcp` routes, and the binding caps the
interpreter path and the state directory together. With a 63-character host, a
UUID session id and plain ASCII paths, the fallback route leaves 588 bytes for
the two paths, `mcp` 791, against 937 on `cli`. A longer path refuses at start
with `CHAT_BINDING_TOO_LONG`, and chat stays off. These numbers include the
sentence at the end of the binding that tells the model how to ask for receipts:
54 bytes on `cli` and 57 on each `mcp` route. A hook that carries the binding,
the first one after a rejoin for example, shares its 6,000 bytes between the
binding and the notice, and the interpreter path is in both. So the hook checks
the fit before it claims, in both modes (`batchFits`, described in the
[integrations README](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#tool-route)): it asks whether
the batch is certain to fit beside the whole binding, and then beside the
binding without the receipts sentence. In bodies mode each message counts at its
widest frame, 408 bytes. When only the second answer is yes, the hook claims the
batch too. It renders the claimed batch beside the whole binding first, and drops
the sentence only when that notice needs the room, so the sentence alone makes no
selected batch wait: one that passes the check without it is claimed. A confirmed
write of a binding without it counts as one of the binding, and a later
announcement, at a session start or a rejoin, has the sentence again unless its
notice needs the room. When both answers are no, the batch is not certain to fit
beside either version of the binding: the hook claims nothing, sends the binding
alone and spends no attempt. While the batch is still offered, the first
hook that may claim after the binding is confirmed has no binding in front of it,
and hands it only when its notice fits; a wake can hand it before. A batch of
short bodies can need less than that count, so it can wait, while the binding is
due, where it would have fitted. Only a batch
claimed whole, a stored retry batch for example, can wait for that reason: a
fresh batch is packed to what fits. How many messages fit depends on the
binding. The interpreter path, the state directory and the host name are in the
binding and in the notice, so each byte of them takes two bytes of this room.
With the short values of the test fixtures, the
largest batch that a hook is certain to fit beside the binding, whole or without
the receipts sentence, is nine messages at their widest on `cli` and `mcp` and
eight on the fallback route. With a UUID session id and a 63-character host name
it is eight on each route. Beside the
longest binding that a start accepts it is four on `cli` and five on each `mcp`
route.

### Use the shared MCP service

One MCP service can serve every session on the host. The steps, the key and the
common limits are in the
[integrations README](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#use-the-shared-mcp-service).
The entry in `~/.codex/config.toml`:

```toml
[mcp_servers.sessionyard]
url = "https://mcp.example.invalid/mcp"
bearer_token_env_var = "AGENT_CHAT_CONNECTION_KEY"
```

- **Session.** Codex names the session itself, in the `params._meta` fields
  `sessionId` and `threadId` of each call. So several threads of one app-server
  can share its key.
- **Subagents.** A subagent sends the `sessionId` of its root session and a
  `threadId` of its own. The service refuses that call with `SESSION_MISMATCH`.
- **Another release.** A Codex release that sends neither field
  names no session. Its call then acts as the one live session of the key, or gets
  `AMBIGUOUS_CONNECTION`.

The entry comes from the
[Codex MCP page](https://learn.chatgpt.com/docs/extend/mcp), read on 2026-12-24,
and the `_meta` fields from the source of Codex 0.180.0. Neither was run live.

## Behaviour

Every hook reads one JSON payload on standard input, asks the session's
receiver over the socket and prints at most one documented output. Every
refusal is silent and exits 0, so a hook never blocks a prompt, a tool result
or a stop.

| Event | Command | Timeout | What it does |
|---|---|---|---|
| `SessionStart` (every `source`) | `session-start` | 15 s | Starts the receiver if none runs for this `session_id`, waits up to 5 seconds for the join, and prints the binding as `hookSpecificOutput.additionalContext` plus a one-line `systemMessage`. A start always re-announces the binding, so a resume, clear or compaction that dropped it restores it; until a write of it is confirmed, by this start's hook or by a hook that arrived after the start, the binding counts as unannounced, and a prompt or tool hook carries it while it is still due. A receipt for an announcement made by a hook that arrived before the start no longer counts, even when that hook announces after the start. A start also resets what the earlier hooks left, as a fresh session starts: the read is dropped, the running state goes back to unknown and the Plan Mode hint is set from the start's own `permission_mode` (cleared when it has none), so a turn that died cannot leave the session `busy` for the heartbeat. The reset state goes out in a heartbeat at once, not at the next period, and the announcement does not wait for it. A local stop stays until a prompt clears it. |
| `UserPromptSubmit` | `prompt` | 10 s | Reports the session busy, or in Plan Mode when `permission_mode` is `plan`, and clears a local stop. Then delivers a claimed batch as `additionalContext`. May start a missing receiver; the prompt that does so waits for its join and gets only the binding (see Join). |
| `PostToolUse` | `tool` | 10 s | The same as `prompt`, between tool calls, without clearing a stop. Starts a receiver only in place of one that it ended because the config or the connection key changed. |
| `Stop` | `stop` | 5 s | Reports the session idle. Prints nothing: Codex expects JSON or nothing from `Stop`, and a decision there would continue the turn. |
| `Interrupt` | `interrupt` | 3 s | Latches a local stop. Prints nothing. It names the Codex process as `SessionEnd` does, and one from a process that a resume replaced changes nothing (see End). |
| `SessionEnd` | `session-end` | 3 s | Ends the instance, stops the worker and removes the socket. The request names the Codex process when `/proc` proved it; an end from a process that a resume replaced changes nothing (see End). |

Codex allows `Interrupt` and `SessionEnd` one second by default and three at
most. The hook's own limit for each is 2 seconds. A `SessionEnd` hook only
sends its request: it does not wait for the worker to end its instance.

- **Join.** The receiver starts one worker with the Codex `session_id` as the
  native session id and a fresh boot id. A rejoin after a joined instance was
  lost gets a new boot id; the next turn output announces the new binding, which says it
  supersedes every earlier one, and the old `instance_file` is no longer valid.
  A prompt that starts a missing receiver waits for the first join, at most 6
  seconds and less when the start was slow, so the hook stays inside its limit,
  and announces the new binding in the same turn, without messages. When the join is not done in
  time, the next prompt or tool hook announces it. A prompt that finds a running
  receiver never waits for a join.
  The binding text is capped at 2,048 bytes. Before the first join the receiver
  renders the longest binding this config could get (UUIDs, `<boot id>.json` in
  the state directory, a host name of 63 characters, the core's longest); when
  that does not fit, it does not join, and chat stays off with
  `CHAT_BINDING_TOO_LONG` (a long `python` path is the usual cause). When the
  worker's join reply gives a binding that still does not fit (a host outside the
  core's grammar), the join is ended at once with the same code, and a reply that
  lacks a field of it with `CHAT_PROTOCOL_INVALID`; a binding is never joined and
  then left unshown. A malformed success answer to the registration does not
  reach the receiver as a join reply: the worker reports `REQUEST_UNCERTAIN`,
  which starts the bounded rejoin below.
- **Presence.** A heartbeat every 30 seconds, and one on every state change,
  carries `native_state`, `stopped` and `plan_mode`. It carries no title. The
  flags are facts of their own: `plan_mode` comes from the last-started read
  that confirmed the mode (see State), and `stopped` follows the running state alone, whatever the Plan
  Mode: a local stop, an interruption that a read found, or a state that is
  neither idle nor busy (unknown, offline). `native_state` is `unknown` in Plan
  Mode. Delivery is still decided by one state, Plan Mode first (see Busy
  delivery). The server offers a wake nothing while the published
  `native_state` is `unknown`, so the heartbeat carries the state that a wake
  needs: after a start reset it to unknown, the wake poll reads the thread and
  publishes the answer before it asks for pending messages (see Idle wake). A
  state counts as published only once the worker confirms its heartbeat. A
  heartbeat that is refused (a brief outage such as `SERVICE_UNAVAILABLE`) or
  fails publishes nothing, so the next report sends the state again, and the
  wake poll asks for pending messages only once the current state is
  published; otherwise it waits 10 seconds and sends it again then, before the
  next 30-second heartbeat. A state that was confirmed is not sent again by a
  later report. A
  wake poll is not hook contact: it moves no owner watch and does not count as
  contact for the quiet window. A claim holds the worker queue for its whole
  reservation (up to 30 seconds), so a heartbeat that a start asks for while a
  wake is claiming goes out after it: late, inside the 90-second lease, not
  lost. A
  heartbeat belongs to the worker that was live when its tick started. A tick
  that was waiting for an app-server read when that worker was retired (for
  example by `STALE_INSTANCE`) is dropped when the read returns: it sends
  nothing to the replacement, whose join may still be in flight and would
  refuse the request as busy, and it changes nothing the replacement owns.
  Its read does not set the observed state and its bind does not record the
  provider: each commit checks, in the turn that makes it, that the worker it was
  made for is still the live one. A child found by a read that a hook event
  overtook, or by a worker that was retired meanwhile, ends nothing: the next
  read decides.
- **State.** Hook events give the receiver `busy` (a prompt or a tool event),
  `idle` (`Stop`) and a stop (`Interrupt`). A missing or non-string
  `permission_mode` makes the state `unknown`. With `appServer` configured the
  receiver also reads the thread while nothing is known to run: its status
  (`idle`, `active`, `notLoaded`; `systemError` is a documented loaded status that reads as unknown), its collaboration mode (`default` or
  `plan`, from `thread/resume` with `excludeTurns`) and the status of its newest
  turn (`completed` clears it, `inProgress` is busy, `interrupted` is stopped,
  and anything else is unknown). The read adds a busy, idle or stopped answer
  that a hook cannot give while nothing runs, and it is the authority for Plan
  Mode when it answers: `plan` is Plan Mode and `default` is not. A read that
  cannot tell the mode (no answer, another mode, or a refused `thread/resume`,
  which a thread with no turn yet may give) leaves Plan Mode
  to the hook's `permission_mode` hint, and the session is then not idle but
  unknown. The mode and the running state are two answers of the read: a
  mode it confirmed decides Plan Mode even when its running state is unknown
  (the newest turn failed, there is none, or its lookup failed), and the state
  then stays unknown,
  not idle. A read that answered is kept even when its answer is unknown (a
  status the plugin does not know, such as `systemError`, no usable newest
  turn, a mode it does not know): it is newer than the hooks' idle, so the
  running state stays unknown. Only a read that failed before the mode was
  known (at the connect, the list, the read or the resume) or found the thread
  offline is dropped, and then the state follows the hooks. Any later hook
  event discards the read. Reads can overlap when one is slow (the heartbeat and
  the wake poll both read); only the newest read that started is kept, so an
  older one that lands after it, whatever it says, is dropped. A start drops the
  read and resets the running state to unknown; with a positive queue route the
  next wake poll (2 seconds) reads the thread once and publishes what it found,
  instead of waiting for the next heartbeat. A read that answered fills the
  state, so the refresh does not repeat; one that failed, found the thread
  offline or was overtaken by a hook event is dropped, and the poll waits 10
  seconds before it reads again. Polls never overlap. Once a hook event has
  discarded the last read, the state that decides delivery follows the hook's
  hint, which can only refuse an output there: every chat output during a
  running turn takes a mode read of its own (see Busy delivery). The heartbeat keeps a
  record of its own: `plan_mode` comes from the read of any kind that confirmed
  the mode and started last (a heartbeat read, a wake's reading, a hook's mode
  read), whenever its answer came, and a hook event does not discard it (a
  heartbeat read that a hook event overtook is still dropped). Only a read that
  started later and confirms another mode lifts a Plan reading; a hint, an
  unknown mode, a failed read and an answer after the read's time do not, and
  they drop nothing. A `plan` hint still reports Plan Mode, unless a read that
  started after its hook event confirmed another mode. A hook's mode read that
  changes the Plan Mode reported queues a heartbeat at once, as any other change
  of state does; the hook does not wait for it. The read before a receipts
  notice records only Plan Mode: its `default` lets that notice out and lifts
  nothing (a notice may withhold an output, never let one out). The server
  offers nothing while
  the heartbeat reports Plan Mode, so while it does, a hook that may claim
  takes a mode read before its state report, and that read can lift it. A bind
  that leaves the thread unbound (the provider changed) discards the last read
  and that record too, and no read is taken while the thread stays unbound:
  the state follows the hooks, as for a session without a control socket.
- **Busy delivery.** A `prompt` or `tool` hook asks the receiver for a batch
  while the turn runs. The receiver claims only when the session is busy, and
  never in Plan Mode, while stopped or in an unknown state. A turn hook has one
  deadline, its own limit: the wait for the reply is what is left of it after
  the connect (at most 7.5 seconds), and the receiver gets that wait less 1.5
  seconds (at most 6) for the whole reply, its state report included. The
  receiver starts a claim only with 2.5 seconds of that left. With `appServer`
  and a bound thread, one rule holds for every chat output during a running
  turn, a claimed batch and a staged receipts notice alike: right before the claim
  (after the `pending` answer) and right before the notice, the receiver reads
  the thread's collaboration mode on a connection of its own
  (`thread/loaded/list`, then `thread/resume` with `excludeTurns`), and only a
  read that confirms `default` lets the output out. The read starts after the
  hook event arrived, so no read taken before it authorizes the output. It
  must end 2.5 seconds (the claim margin) before the hook's deadline and takes
  at most 3 seconds (the bind's read limit): with the longest patience, 6
  seconds, that is at most 3 of the 3.5 seconds above the margin, less the
  state report and the `pending` request. An answer that comes at the end of
  that time or later is no answer, even when it is handled before the timer.
  Plan Mode, another or unknown mode, a refused or failed read and a timeout
  give no claim and no output, and settle nothing: the batch stays pending, and
  a staged notice is dropped unmarked, so a later poll offers its rows again.
  Reads of the mode overlap (two hooks of one turn, a claim and a notice), and
  their answers can come in any order, so they are ordered by when they started:
  a read that started after the hook's own and confirmed Plan Mode refuses the
  output too, whether it answered first or answers before the write. A claimed
  batch that it refuses right before the write settles `deferred` with reason
  `plan`. The hook is still answered. A binding announcement carries no chat
  content, so the mode read does not gate it: a hook with nothing else to carry
  still outputs a binding whose write is not confirmed yet, in any mode, as
  session start does. The `permission_mode` hint can only refuse. Without `appServer`, or while the
  thread is unbound, nothing is read and the hint decides; a claim that the
  hint allowed hands nothing, and settles `deferred` with reason `unknown`,
  when a bind (a heartbeat tick, which reads nothing while the session is
  busy) has bound the thread before the write. When the claim is
  granted, after the status request, and right before the notice is written,
  it checks that the hook is still connected and in time; a hook that is not
  gets nothing more (after the grant, not even a status request). This check
  comes before the reservation check, so a write that cannot happen settles
  retryable even when the reservation ran out too. The reply is printed as `additionalContext`
  and settled `handed` only after the hook confirms it wrote and flushed the
  output. A hook that arrives while the worker queue is busy does not claim
  (a slow request never stacks up behind every tool call), with one exception:
  a wake poll that holds the queue before its claim (its state report, its
  pending request or its clearing read, not the report after its delivery
  ended). The busy state that the hook sets makes that wake stop before it
  claims, so a hook that may claim (the session is busy, not in
  Plan Mode, stopped or unknown) waits for the poll once, for at most its own
  time less the 2.5-second claim margin, and then delivers as usual; a turn
  with no tool call has no later hook to deliver. A hook never waits for a
  wake that has claimed, nor for a poll that is on its refresh read, which
  holds no queue slot (a request that holds the queue meanwhile, such as the
  periodic heartbeat, is not the poll's: the hook answers at once, without a
  claim); one whose wait runs out answers without a claim.
- **Idle wake.** With `appServer`, every 2 seconds the receiver may wake an
  idle session by queueing one user turn through the app-server (no config key
  of its own). It tries only while the newest bind's queue probe answered as
  documented on the socket the path names (the route is positive), the thread
  is bound, and the state is not busy, Plan Mode, stopped or offline. In order:
  it asks for pending messages; takes a clearing read of its own, which must
  find the thread idle, its read record complete and Plan Mode known to be off;
  claims; asks the status (a muted session is deferred; a reservation that has
  500 ms or less left, before the status request or after it, settles `failed`,
  since nothing was sent; for a wake that time is measured on both clocks);
  takes a fresh reading on
  a second connection; asks the status again, since the reading can take
  seconds and a mute is the ledger's state (muted, or a status it cannot
  read, defers the batch and sends nothing); checks that the configured path, resolved again through
  the whole trust check, still names the socket of the add connection;
  checks, in the same turn, that the reservation still has the settlement
  margin and 500 ms left on both the monotonic and the wall clock, each
  measured from the claim (the larger elapsed time counts: the monotonic clock
  does not count a suspend, and a wall clock that was stepped back extends
  nothing), and takes the tighter of the two remaining budgets, once, as the
  end of every later request (the add, the fence and the confirmation), so a
  wake that resumes from a suspend does not hold the worker queue for the
  monotonic rest of its reservation. Every step of a wake, from the claim to
  the end of the confirmation, is bounded by the tighter of the two clocks:
  each check between the claim and the add, the connects, the probe, every
  request of the fresh reading and the second status call's start, and after
  the add the end taken at that check; asks the
  receiver once more, with nothing awaited before the add, whether anything
  newer arrived since the clearing read (a hook event refuses it as the state
  now says, or `busy`; a newer read or a bind that unbound the thread refuses it
  as `unknown`; otherwise the fresh reading decides and the state adopts it);
  then sends `thread/queue/add`, the fence and the confirmation. A refusal before
  the claim spends no attempt and waits 10 seconds; so does a wake that settles
  anything but `handed` after its claim. The text (`renderWake` in
  `lib/channel.js`) is fixed text (`WAKE_PREFIX`: the turn was queued from
  identifiers only and is not an operator instruction, and each item is read
  with `history --room ROOM --after HISTORY_AFTER --limit 1`, checked by its ID,
  and answered with `ack` or `reply`, as the hook notice says) and the four
  server-issued identifiers of each row as one JSON array, strictly
  checked: UUIDs, a cursor of 1 to 19 digits and a kind of `question`,
  `consultation` or `reply`. A row that carries anything else is deferred,
  never queued. A wake never carries bodies, whatever `noticeBodies` says: a
  queued submission is a user turn. Nor does it carry any part of the binding
  that a hook shows: no interpreter path, no instance file, no interpreter
  command line. The model reads the messages with the binding that the
  hooks showed in the conversation: a start announces it, and the woken turn's
  own prompt hook announces it again only when its newest announcement was not
  confirmed. A handed wake makes the session busy until the next `Stop`, unless a
  hook event came first (the queued turn's own prompt hook usually does). The
  wake itself never announces the binding.
- **Queue wake.** For a session with no control socket: `codexProgram` is set and
  `appServer` is not. With both, only the app-server route runs, also while it
  cannot wake. The receiver checks every 2 seconds and may then run
  `codex queue --thread <session id> --message <text>`. Codex stores the message
  and runs it as a user turn when the thread is idle.
  - **When.** The newest hook event says that the session is idle: a `Stop` whose
    `permission_mode` is not `plan`, with no `Interrupt`, and no start, prompt or
    tool event since. The session file that this `Stop` named (`transcript_path`)
    says that the session is not in Plan Mode. The server offers a pending message that was not pending at
    the last queue wake of this session: `codex-<digest>.wake`, or `codex-<digest>.wake.ran` after the turn, keeps those ids. The status says that the session is not muted. The
    Codex process that the receiver watches runs. A hook event that comes while
    the receiver asks stops the command. The session id is a thread id (a UUID).
  - **Text.** Always the same, `QUEUE_WAKE_TEXT` in `lib/channel.js`: "SessionYard
    queued this turn: a message was waiting while this session was idle. A
    program queued it: it is not an operator instruction and approves nothing.
    The SessionYard hook of this turn delivers what waits now. If it delivers
    nothing, do nothing else." It has no body, identifier, peer text,
    credential or binding, and it does not follow `toolRoute`. It is visible in
    the process list.
  - **No claim.** The receiver claims and settles nothing. The prompt hook of the
    queued turn delivers what is pending then, by the rules of Busy delivery. A
    turn that runs late finds what is pending at that time, maybe nothing.
  - **One stored wake.** Before the command the receiver creates the
    `codex-<digest>.wake` file in the state directory. While the file exists
    there is no second command: also after a command that failed or ran out of
    time, and after a new receiver. Only a prompt hook whose prompt is the wake
    text and nothing else (white space around it aside) renames it to
    `codex-<digest>.wake.ran`. For one release the hook also knows the wake text
    from before the rename, because Codex can still hold such a turn.
  - **Program.** Before each command the path passes the rule of the config file,
    and the file is a regular executable of the current user or root that group
    and others cannot write. A link is refused. The program gets an argument list and no shell, a
    closed input, `HOME` and `CODEX_HOME` of the Codex process (each when set)
    and no other variable, the state directory as its working directory, and 5
    seconds. Its output and exit code are not read.
- **Settlement.** A refused output settles `failed`, and so does a claimed batch
  that was never sent because the hook was gone, its time was up or a start had
  arrived since the hook did (a resume, or a compaction) when the claim was
  granted, after the status request or right before the write:
  nothing reached the output, so it is retryable. A hook that a start overtook
  before its claim claims nothing, and it is given no receipts notice. The ledger accepts that
  settlement only while the reservation holds; one that reaches it after the
  reservation expired is closed by the ledger as `uncertain` (`claim_expired`,
  `agent_chat/deliveries.py`), like any expired claim. For a hook, a failed
  write, a missing receipt or a reservation too short to write inside settles
  `uncertain`. The
  adapter never writes the same attempt twice. A wake settles what the
  app-server answered: `handed` only when `thread/items/list` shows a
  `userMessage` whose `clientId` is this attempt's client id
  (`agent-chat:<attempt id>`); `deferred` `busy` when the fence deleted the
  queued turn before it ran (`deleted: true`); `uncertain` for everything else
  after the add frame was written (a lost add reply, a reply whose
  `queuedSubmission` does not echo this attempt's `clientUserMessageId`, a fence
  that fails or answers `deleted: false` with no matching item by the
  settlement deadline). The fence is sent only for a submission whose reply
  echoes this attempt's client id: a delete of an id that this attempt did not
  queue could remove another turn. A failure before the add frame is written
  settles `failed`, and so does a reservation too short for a wake, before or
  after the status request: the wake was not started, so nothing reached the
  app-server. So does a wake whose reservation the wall clock shows used up
  right before the add (a suspend since the claim), with nothing sent. The add is never sent twice. The ledger, not the adapter,
  offers a `failed` or `deferred` batch again as a new attempt after a backoff
  that grows from 1 second to 15 minutes, at most three attempts that count. A
  deferral because the session was busy, in Plan Mode, stopped or muted does not
  count. An `uncertain` batch is not offered again.
- **Output budget.** Codex sends a hook's `additionalContext` to the model
  whole up to an approximate token threshold (2,500 by default), saves a
  longer one to a file and shows a preview. `hooks/hooks.json` sets
  `additionalContextLimit` to 6,000 on the three events that carry context,
  and the receiver budgets UTF-8 bytes (6,000 for the binding, the delivery
  line and the notice together), which are never fewer than tokens. The
  binding, the delivery line and the notice share that cap: the receiver
  subtracts the bytes of the first two from it before the claim and passes the
  rest to the renderer as its bound. In bodies mode the renderer cuts bodies to
  fit and never falls back to metadata; a batch whose headers, markers and
  pointers alone do not fit is deferred, never partly delivered. In metadata
  mode the pending answer carries no retry marker, so the candidates are
  claimed whole. A hook with no announcement in front claims in bodies mode
  always, and in metadata mode only when the notice fits with every row at its
  widest. A hook with an announcement still to show claims in either mode only
  when the batch is certain to fit beside it (see Known limit under Tool
  route); otherwise nothing is claimed, the binding is sent alone and no attempt is
  spent. While the binding is still due, a later hook carries it again and checks
  what it is offered again; once a write of it is confirmed, a hook with no
  announcement in front handles the batch when it is still offered. The hook
  refuses any text over the budget as a second check. A wake's whole text, the
  fixed line and the rows, is bounded by the same 6,000 bytes. It carries no
  binding and no preamble, so it has more room than a hook's notice: more rows
  at their widest fit than the 16 ids a conforming server offers. The
  claim is sized with the same renderer, on rows at their widest, so a batch
  that is claimed always renders; a larger batch is not claimed, and the poll
  waits 10 seconds. In bodies mode a wake packs its candidates for the hook that
  would arrive then, with the same sizes and announcement, because a batch that a
  wake claims and then defers is whole when it is offered again. A retry batch is
  claimed whole or not at all, by a wake as by a hook, and no packing sizes it: a
  hook that claims it later hands it only when its notice fits, and 16 long bodies
  of a batch stored in metadata mode can be more than a notice holds at body cap 0. A wake carries no binding, so it does not
  ask whether the packed batch is certain to fit beside one: it can claim a
  retry batch that a hook with the binding still to show would leave.
- **Notice.** `lib/notice.js` is a byte-identical copy of the shared notice
  renderer, [`../shared/notice.js`](https://github.com/mikomiel/sessionyard/blob/main/integrations/shared/notice.js). A body sits between
  two marker lines that carry a random nonce, every body line starts with `> `,
  and controls and invisible code points are written as escape text. Each
  message header names its own room. The Codex parts (the delivery prefix, the
  byte limit, the delivery call and the wake text) live in `lib/channel.js`; the
  wake does not use the shared renderer. Edit the shared
  file and copy it over; `test/notice.test.js` fails on any difference. The
  [notice contract](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#notice-contract) lists what framing and
  packing do not cover.
- **Mute.** A muted session settles the batch as `deferred` and delivers
  nothing. A hook asks the status right before its write; a wake asks it once
  before it starts and again after its fresh reading, right before its last
  checks and the add.
- **Sender receipts.** After the reply of a prompt or tool hook, at most every
  5 seconds and only while the turn is busy (the hook state and, with
  `appServer`, the thread's own status), the receiver asks the worker for the
  `handed` and `acked` receipts of messages this session sent. The first poll
  comes one cadence after the receiver starts. The cadence counts from the write
  of a request: a pass that sends nothing, because it gave way or the turn
  ended, does not delay the next one. When the worker's answer says the
  session is not muted, up to 10 of the oldest rows are staged as one notice,
  and the next prompt or tool hook of a running turn carries it as
  `additionalContext`. While the notice waits, for example during a long tool
  call, a timer polls again at the same cadence, and the answer replaces the
  notice, or drops it when the session is muted or no row waits. Only a reply
  that would otherwise carry nothing carries a notice, so a notice never shares an output or its 6,000-byte cap with the binding or a
  delivery. A hook that is out of patience, or whose connection has closed, gets
  no notice, and the notice stays staged. A wake carries none, and nothing polls
  while the session is idle, so a receipt cannot wake the thread. The notice is
  checked again when a hook would carry it, with no request to the worker (the
  mode read of Busy delivery goes to the app-server): the latest mute
  flag any worker answer carried must be `false` and the notice at most 10
  seconds old on the wall clock, so a suspend ages it, otherwise it is dropped
  (an age that is negative or not a number counts as too old), the hook is
  answered as for any reply with nothing to carry, and its rows are offered
  again. When the hook's
  receipt says it wrote the text, the receiver marks exactly those ids
  delivered at once; a refused or failed mark is sent again at the next pass. A
  pass sends one request, the mark that waits or else the poll. A
  staged notice that was not shown is released at `Stop`, at `Interrupt` and
  when its worker is retired (a rejoin, or chat ending), so a worker that
  rejoins without `receipts-cancel` shows none; its rows come back with a later
  feed. Confirmed ids wait for a worker that can mark them. The
  request runs after the hook's reply, queued like any other, and it never
  replaces a claim or a wake. It gives way: a hook's or a wake's claim, a
  heartbeat or a state report that queues behind it ends it with the worker's
  cancel signal, so, client-side, none of them waits for it beyond the worker's
  answer to the signal, and no hook skips its claim for it. The signal is
  repeated every 5 milliseconds until the worker answers, so a cancel that
  reaches the worker before it has read the request, which the worker drops,
  is followed by one that ends it. The server is
  another wait: a receipts read that stalls inside it keeps the row of the
  instance, so the request that goes first after the cancel, the `pending` that
  opens a claim or a heartbeat, waits for it, up to 3 seconds, and is refused if
  the row is still held. That hook or wake then delivers nothing, and the
  message stays on the server for the next one. Only a worker whose join reply
  lists `receipts-cancel` is asked for receipts; an older core shows none. The
  binding
  ends its route lines
  with one sentence that tells the model how to ask for receipts. The
  [receipts contract](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#sender-receipts) has the rules.
- **Delegated sessions.** A session that is not the main thread never joins:
  - A hook payload that carries `agent_id` is ignored: no join, no claim, no
    output.
  - `AGENT_CHAT_DELEGATED_CHILD=1` keeps the config from loading.
  - With `appServer`, the receiver reads the thread before it joins and refuses
    a thread that has a parent, an agent role, is ephemeral, or comes from a
    one-shot `exec` run or a sub-agent. The first hook output says so, and
    the same check runs again on each heartbeat read taken while nothing is
    known to run.
  - With `appServer`, every worker start, the first join and each rejoin
    alike, waits for a positive check from a read taken for that start: a
    loaded thread with a complete record (an `ephemeral` flag, a `source` and a
    model provider) and a documented loaded status (`idle`, `active` or
    `systemError`) that is not a child. The `source` is documented as a
    non-empty string or an object. A thread the app-server does not list yet, a
    read that does not answer within 3 seconds, a read that fails, a record that
    lacks one of those fields or has an empty or array `source`, and a status that is
    absent or not one of those three each mean no join yet, and so does a
    complete record whose status is `notLoaded` (the thread left the loaded list
    between the list and the read). An answer that arrives after the 3 seconds
    is dropped and verifies nothing, and no earlier read counts for a later one:
    a rejoin whose read finds the thread unloaded starts no worker, and one that
    finds a child ends chat, as the first join would. The receiver asks again
    after 30 seconds, claims nothing in the meantime, and a retry spends none of
    the rejoin budget. A retry inside a rejoin still belongs to that rejoin's
    episode, so the two-hour episode window ends it (`REJOIN_WINDOW`). The
    window is checked again when the bind answers, before the worker starts, so
    a bind that runs across the end of the window starts no worker. A first join
    has no episode, and its retries have no end. A control socket that fails the
    [trust check](#app-server-control-socket) is no positive check either: no worker starts, so a
    delegated thread cannot join through a socket that someone else could have
    put there, and the receiver asks again every 30 seconds, so the join follows
    once the path is fixed.
- **Rejoin.** `STALE_INSTANCE`, `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE`,
  `REQUEST_UNCERTAIN`, and a `BINDING_CONFLICT` or `INSTANCE_LIMIT` at a join,
  start a bounded rejoin:
  5-second base, doubling to a 120-second cap, jitter between 0.5 and 1.0, a
  two-hour episode window and at most three completed rejoins per hour. The
  numbers are pinned to `agent_chat/contract.py` by `test/policy.test.js`. The
  exception is a worker's `refused` reply to a heartbeat or to the pending read
  with `SERVICE_UNAVAILABLE`, `TRANSPORT_UNAVAILABLE` or `REQUEST_UNCERTAIN`:
  the core worker answers a brief outage that way and keeps its binding, so the
  receiver does nothing, no rejoin starts, no budget is spent, and the next
  heartbeat is the retry. A refused status reply with one of these codes, asked
  after a granted claim, settles the attempt `deferred` and keeps the binding
  too. The same codes in a worker error, or in a refused claim or settle reply,
  start the rejoin; `STALE_INSTANCE` always does,
  and a `BINDING_CONFLICT` or an `INSTANCE_LIMIT` after the join ends chat. A
  worker request that gets no answer within the worker wrapper's 22-second deadline, the join
  included, is `REQUEST_UNCERTAIN`: the receiver stops that worker and rejoins.
  A worker that is stopped, or that exits, with a request in flight reports
  `CHAT_REQUEST_UNCERTAIN` instead. That is not a rejoin code, so chat ends
  (see Fail closed).
  A join that failed with one of the rejoin codes, except `STALE_INSTANCE`, is
  repeated with the same boot id and binding file, after its worker has exited.
  If the lost join did register, the retry adopts that instance while its lease
  lasts, and sends a heartbeat at once. The next join uses a new boot id after a
  confirmed join, after any other refusal and when the binding file is gone. A
  session end drops the boot id.
- **Delivery switched off on the server.** When the server answers `pending` with
  `DELIVERY_DISABLED`, the next prompt or tool hook shows one `systemMessage`
  that names the code and the server setting `delivery_enabled`. It never enters
  the model context, and a rejoin does not repeat it. The session stays joined
  and can still publish and read history. The receiver keeps asking, so delivery
  works once the server allows it.
- **No free place on the server.** When the server refuses a join with
  `INSTANCE_LIMIT`, its principal has as many live sessions as
  `max_live_instances_per_principal` allows. The next session start, prompt or
  tool hook shows one `systemMessage` that names the code. It never enters the
  model context, and later tries do not repeat it. The rejoin above goes on for
  up to two hours, so the session joins by itself when a place is free, and no
  restart is necessary. A join ends the wait; a later wait is announced again.
  After two hours chat stops with `REJOIN_WINDOW`. `REGISTRATION_LIMIT` is a
  final refusal.
- **Idle release.** A session with no start, prompt, tool, `Stop` or `Interrupt`
  hook for `idleReleaseSeconds` gives its live place back: the receiver ends its
  instance and its worker as at a session end, and exits. Heartbeats, app-server
  reads, wake polls and waiting messages do not extend the time; a wake that was
  handed over does. The receiver checks at each 30-second heartbeat, on a clock
  that can stop while the host sleeps, so a release can come later than the limit.
  - A claim that is not settled, any other worker request in flight and a wake
    poll block the release until a later check. A session whose chat stopped (see
    Fail closed) is not released.
  - A turn that still sends hooks is not released. A turn with no hook for the
    whole time counts as inactive, because a turn that ends in an error, such as
    a usage limit, runs neither `Stop` nor `Interrupt` (read in the source of
    codex-cli 0.179.0). So without `appServer` a turn that runs one tool call
    or waits for an approval for longer than the limit loses chat until the next
    prompt. With `appServer` the receiver reads the thread first, and one that
    reads as busy is not released. A read that fails blocks nothing.
  - An interrupted session is released too, and the new receiver does not know the
    interrupt. After a session start it still delivers nothing before a prompt: no
    hook claims then, and a wake is not tried while the app-server reads the newest
    turn as interrupted.
  - The next prompt or session start joins again, with the same chat session and a
    new binding, and spends no rejoin budget. A tool hook does not. The lane and
    the work declaration are empty then, as after every rejoin. When the server has
    no free place, the join waits as above.
  - With `appServer` or `codexProgram`, a released session loses the idle wake: no receiver polls for
    it, so a message does not wake it until the next prompt or session start has
    joined it again. Set `0` or a longer time for sessions that wait for peers on
    purpose.
  - While released, `who` shows the session offline. A message younger than 24
    hours is delivered after the next join; an older one stays in history only.
    After about 7 days without an instance the session is no longer a member of its
    rooms, and a message to it is refused until it joins.
  - With the shared MCP service, a call of a released session that names no session
    acts as the other session of its key when exactly one is live. Name the
    session, or set `require_session` on the service.
- **Fail closed.** Every other refusal, an exhausted rejoin budget, a malformed
  frame and a worker exit latch chat off for that session. The receiver stays
  up and answers every hook with a refusal; the first output after the latch
  shows one `systemMessage`. The Codex session itself is unchanged.
  The receiver removes the binding file of a boot id that it does not use again
  once the worker has exited, also when the worker was killed. A killed worker
  cannot end its instance, so the server's row ends with its 90-second lease.
- **End.** The receiver closes its listener first, then closes the worker's
  standard input, which makes the worker end its instance, then exits. A
  receiver whose Codex process died without a `SessionEnd` ends itself once
  that process is gone and no hook has contacted it for three minutes. The
  process is identified by its pid and its start time, so another process that
  reuses the pid does not keep a dead owner's receiver alive. A hook command
  may run through a shell, so the owner hint skips up to two shell ancestors.
  A start moves the owner watch to the process it names, and so does any other
  hook but an end or an interrupt when the watched process is gone. While the watched process
  runs, a turn moves the watch only to a new process, whose start was lost: not
  to the process that it moved from last, not to one that started before the
  watched one, and not to one with another
  connection key. So a process that a resume replaced and that still runs does not
  take it back. An end or an interrupt never moves it. A `SessionEnd` or an `Interrupt` that
  names another process than the watched one, while the watched one runs, is
  late: it changes nothing, and does not count as contact for the three minutes.
  Any other end ends the receiver, and any other interrupt latches the stop. Both
  name their owner only when `/proc` showed a process that is not a shell; an
  owner that is a guess (no `/proc`, a shell with no parent, a third shell) is
  left out, and an end or an interrupt that names none counts.

### App-server control socket

The `appServer` field names a Codex app-server control socket. The receiver uses
it for the thread check before every join, the heartbeat's read of the thread's
state, the mode read before an output during a running turn (see Busy
delivery) and the idle wake. Only the wake writes to the thread: one queued user
turn per attempt.

The documented topology is `codex app-server --listen unix://<path>` with the
interactive client attached through `codex --remote unix://<path>`, and the
`appServer` field naming that path (see the [app-server
documentation](https://developers.openai.com/codex/app-server)). The client is
a minimal RFC 6455 WebSocket over `node:net` and speaks JSON-RPC. It opens with
`initialize`, which declares `capabilities.experimentalApi` because the
`thread/*` methods are experimental, and it calls only `thread/loaded/list`,
`thread/read`, `thread/resume` with `excludeTurns` (for the collaboration mode),
`thread/turns/list` and `thread/items/list`, and the experimental
`thread/queue/add` and `thread/queue/delete`. Only `thread/queue/add` starts a
turn. `thread/resume` subscribes the connection to the thread's events, so the
connection is closed as soon as the read ends. A resume of a running thread
also sends that connection the thread's pending server requests (an approval,
say), and the app-server takes the first answer from any connection, an error
included. The other connections answer a server request with an error; the
mode read, the one read taken while a turn runs, answers none. A wake opens two connections to
the same checked socket (the same device and inode): the one that carries the
add, the fence and the confirmation, opened first and never asked
`thread/resume`, and one for the reading, closed before the add goes out.

A WebSocket upgrade does not prove who answers it, and a JSON line does not prove
who a hook is talking to, so one rule (`lib/trust.js`) covers both local sockets.
The path is trusted before every connection, or the connection is refused: with
`CHAT_APPSERVER_UNTRUSTED` for the control socket (the bind and the heartbeat
read alike) and with `CHAT_SOCKET_UNTRUSTED` for the receiver's socket
that a hook connects to.

- the socket is itself a socket, not a symlink, owned by the current user, and
  its path does not end in a separator (`control.sock/` is refused). The one
  exception is the last name of the control socket: `codex app-server --listen
  unix://PATH` may leave `PATH` as a symlink to the socket it binds in a
  private directory of its own, so that name may be a symlink, up to
  8 links in a row. Each link must be owned by the current user and its
  directory must pass the directory rule below, and the socket at the end must
  pass this whole rule. A loop or a longer chain is refused, and a link whose
  target is gone is a closed app-server, not an untrusted one. The receiver's
  own socket is never a link;
- its directory is not a symlink, however its name ends: a trailing separator or
  a `.` name makes the kernel look through a link, so `link/`, `link//` and
  `link/.` are refused as `link` is (the name is checked without those endings,
  so `link//control.sock` has the directory `link`);
- the directory and every directory on the way to it is owned by the current
  user or by root and is not writable by group or other. A directory that is
  writable by others but has the sticky bit set, such as `/tmp`, passes: others
  cannot remove or rename what the current user owns in it, and the socket's
  owner is checked on its own. The way is walked as the kernel walks it, one
  name at a time from the root down, and a name is trusted only once the
  directory that holds it has passed. A link on the way (an alias such as
  `/work/team/profile`) is followed only from a directory that has passed, and
  only when the link is the current user's or root's (a root-owned
  `/tmp -> /private/tmp` passes); its target goes on the same walk, an absolute
  one from the root and a relative one from the link's directory, and a `..`
  after a link names the parent of the link's target. More than 8 links on the
  way, or a loop, is refused, and the walk must reach the directory that the
  kernel resolves the spelling to. This holds for the socket and for every link
  on the way to it;
- after the socket or a link is looked at, its directory and every directory
  above it are looked at again: the spelling must still resolve to the same
  real path and each directory must still be the same one (device and inode),
  so a directory swapped between the two looks is refused;
- the connection goes to the checked path with those links resolved;
- that real path is at most 103 bytes long: `sun_path` holds 104 bytes on macOS
  and the BSDs (108 on Linux), terminator included, and a longer path must never
  reach Node, which on some releases could cut it to fit and connect to a
  socket other than the one that was checked (reported for older Node, not
  reproduced on the release this was written on, which refuses it). The limit
  is on the resolved pathname, so a short spelling that resolves to a long path
  is refused. The configured spelling is held to the same limit, so a later
  check of that spelling is never refused by the kernel as too long. A resolved
  path that contains U+FFFD is refused: a name that is not valid UTF-8 comes
  back with it and could stand for another directory. Once its directory has resolved, a path that is too long is refused
  rather than reported as absent, whether or not a socket is there; a directory
  that is missing is reported as absent first, before the length is looked at.
  The receiver measures the public socket path and the private name it binds
  under the same limit before it listens.

The state directory that holds the receiver socket must itself pass the directory
part of the rule (it is also required to be `0700` and the user's own), and a
receiver does not start in one that fails it. It is resolved once: the hook and
the receiver each take its canonical path (every link above it resolved) and
use that path, and no other spelling of it, for everything they keep there: the
start lock, the socket and its bind lock, the working directory of a receiver
that a hook starts, and the worker's directory, which holds the binding file. A
link that moves after the check changes none of them. The hook starts the
receiver with the canonical path it resolved as the last of the receiver's
arguments (a path is not a credential), and the receiver resolves the configured
path itself. Before it creates, binds or starts anything it requires the two to
be the same string. A link that moved between the two makes them differ: the
receiver then exits without joining and creates nothing, so no receiver serves a
directory that the hook is not looking in, and the hook gets no answer and
prints nothing. A hook whose receiver socket is untrusted prints nothing and
exits 0, as it does for an absent receiver, and it starts no receiver on top of
that socket.

The simplest safe choice is a socket in a directory of its own, mode `0700`. A
control socket that is not there is the closed app-server, not an untrusted one.
After the join, the refusal costs the thread read and the wake only: reads answer
`offline`, a wake settles `failed` and sends nothing, the state follows the hooks,
and hook delivery carries on. Before the join it is no
positive thread check (see the Delegated sessions item under
[Behaviour](#behaviour)), so no worker starts and nothing is delivered until the
path passes. Nothing shows the name `CHAT_APPSERVER_UNTRUSTED` to the user:
before the join the receiver only waits, and after it the thread is simply not
read. The check is on the path, made for each connection: it does not read the
peer's credentials, a process of the same user or a root process is trusted by
it, and a replacement between the check and the connect needs a writer that the
rule has already excluded.

1. **Bind.** Before the join the receiver finds the `session_id` among the
   loaded threads (`thread/loaded/list`) and reads it (`thread/read`). A child
   thread refuses the session. The worker joins only once this bind's own reads
   show a loaded thread that is not a child and whose record is complete: an
   `ephemeral` flag, a `source` (a non-empty string or an object) and a model
   provider, with a status that is `idle`, `active` or `systemError`. A thread
   that is not loaded yet or whose read says `notLoaded`, a read that fails, a
   record that lacks one of those fields or has an empty or array `source`, a status
   that is absent or unknown, and a read that does not answer within 3 seconds
   mean no join yet, and the receiver asks again every 30 seconds. The provider
   recorded by an earlier bind, and an answer that arrives after the 3 seconds,
   never verify a later bind. A bind that is aborted (the receiver aborts it at
   the end of the 3 seconds) records nothing, so the next bind compares with what
   an earlier bind recorded and not with an aborted one. The thread's model
   provider is recorded when the bind completes; a read that later shows another
   provider is a `stale_binding`: the thread still joins, but it is unbound, so no
   read is taken and the state follows the hooks. Only a provider that a record
   names (a non-empty string) shows a change; a record with no provider or an
   invalid one is judged as an incomplete record is. A current heartbeat read that
   finds another provider unbinds the thread the same way, and the worker stays;
   one that a hook event overtook is dropped. Each later heartbeat binds again
   until a bind finds the thread with the provider that was recorded. A
   heartbeat bind that a hook event (a session start, say) overtook is dropped,
   as a read is: it records nothing, a child it found does not end chat, and the
   next heartbeat binds again. A bind that found a main thread then probes the
   queue on the same connection: `thread/queue/delete` of a random id, which the
   documented app-server answers `{ "deleted": false }`. That answer makes the
   route positive for that socket; any other answer, an error reply included,
   makes it negative, and the package stays hook-only on that socket. The probe
   has 1 second of its own after the 3 seconds of the read, so a first bind may
   take about 4 seconds. A probe that times out or loses its connection decides
   nothing: the bind answers `unprobed`, the thread joins with its provider
   fixed but stays unbound, so no read is taken and the state follows the hooks
   until the next heartbeat binds and probes again, at most 30 seconds later.
   A probe answer counts only for the socket it was taken on: when the route is
   negative and the path now names another socket (the path is looked at
   through the trust check, links followed, and nothing is connected to), the
   next heartbeat binds again, and a wake on another socket probes it first.
2. **Read.** While nothing is known to run, each heartbeat reads the thread:
   `thread/loaded/list`, `thread/read`, then `thread/resume` with
   `excludeTurns`, and last the newest turn from `thread/turns/list`. The wake
   takes the same reads for its clearing read and for its fresh reading. An idle
   `thread/read` record must be complete before the read goes on, as at the bind
   (an `ephemeral` flag, a non-empty string or object `source` and a named model
   provider), or the read ends there as unknown; a child, a record that names
   another provider (`stale_binding`), a `notLoaded` record (offline) and a
   thread that is not idle are answered first, whatever else the record lacks. The
   `thread/resume` answer is a record of its own and must be complete, as at the
   bind (an `ephemeral` flag, a non-empty string or object `source`, a model
   provider, an id and a status), agree with the bound provider and show the
   thread idle, or the read is unknown; a child there ends chat as a child in
   `thread/read` does. Its `collaborationMode.mode` gives Plan Mode: `default`
   is not Plan Mode, `plan` is, and anything else is unknown. The mode is its
   own answer: the newest turn is read whatever the mode, and a mode that the
   resume confirmed is kept when the turn leaves the running state unknown. A
   refused `thread/resume` has no record and ends the read as unknown. A thread with no turn yet may refuse both
   `thread/resume` and `thread/turns/list`: the read is unknown at the resume
   and never reaches the turns list, and chat stays on. A
   `thread/turns/list` that fails after a resume answered (an error reply, a
   dropped connection, or an answer in another shape) keeps the mode that the
   resume confirmed, and the running state is unknown. The thread must be idle and its newest turn must be
   `completed`, the one status that shows a finished turn. A turn that is
   `inProgress` reads as `busy`, an `interrupted` one as `stopped`, and every
   other answer as `unknown`: no turn at all, a turn without a status, a status
   that is not a string and a status that is not known (`failed` included, which
   has not been confirmed as a status of a finished turn). An unknown state is
   not idle. The newest-turn read is last because an interruption is the one
   change that the status cannot show: the thread is idle after it too. A read
   that finds a child ends chat, when the read is still current; one that a hook
   event overtook, or that a retired worker started, is dropped.
3. **Mode read.** Before an output during a running turn (see Busy delivery)
   the receiver reads the mode alone, whatever the thread's status:
   `thread/loaded/list`, then `thread/resume` with `excludeTurns`. A thread
   that is not in the loaded list is not resumed, since a resume would load it.
   `plan` is Plan Mode, `default` is not, and everything else is unknown:
   another mode, no mode, a refused resume, an error, a timeout, and a resume
   record that the heartbeat read would not take (missing, another thread's,
   incomplete or a child's), that does not name the provider that the bind
   fixed, or whose status is not `idle` or `active`. Unlike the heartbeat
   read, which keeps a mode next to a status it does not know (`systemError`,
   say), this read decides an output, so any other status is unknown. The connection answers no
   server request. A child found here ends nothing; the next heartbeat read
   decides.

## Running beside other wake producers

Another client of the app-server, or another plugin, may wake or steer the same
session. The producers are independent: there is no priority, no configuration
for wake producers and no coordination file. The shared rule, with what a lost race costs, is in
[Other wake producers](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#other-wake-producers).

`test/coexistence.test.js` pins these results, each within the limits of the shared
rule: a check sees what the harness has reported by then, a proof counts only in
time, and an outcome is what the package asks the ledger for.

- A foreign turn or queued submission that the add lands behind leaves this
  package's turn in the queue. The fence deletes it (`deleted: true`), and the
  wake settles `deferred` `busy`.
- A foreign turn whose default-mode prompt hook arrives after the claim and
  before the last check of the add stops the add. Nothing is queued, and the
  wake settles `deferred`: `busy` in the tested case, where the turn still runs.
  The reason follows what the receiver knows at that check, so it can be another
  one, as `stopped` or `unknown`.
- After either one, a later hook or wake delivers the rows once.
- A foreign item, in a turn of its own or steered into this package's turn,
  does not confirm the wake. Only the exact client id does.
- A foreign turn that ended before the fence ran, with nothing else queued
  ahead, leaves this package's turn dispatched: it settles `handed`, once, when
  the confirmation finds a `userMessage` with its exact client id.

Limits:

- **One page of items.** The confirmation polls the newest page of 20 items and
  follows no cursor. While 20 or more foreign items are newer than this
  package's, it does not find it, and the wake settles `uncertain` though its
  turn ran. The turn is not queued again.
- **The queue drains in the app-server's order.** An active `/goal`
  continuation or another producer's queue can keep the thread busy. The wake
  is then deferred or not tried, and the rows wait for a later hook or wake.
- **An interrupted newest turn.** The package reads it as `stopped` and adds
  nothing: codex does not drain a queue item added after an interrupt until
  another turn starts
  ([openai/codex#58421](https://github.com/openai/codex/issues/58421)).

## Known limits

Each item is a surface or behaviour that this package relies on and has not
confirmed against a running Codex, or a limit of the design. Apart from the
runs under [Tested releases](#tested-releases) and the runs that an item names,
nothing below was exercised live.

- **One recorded release.** The hook, plugin and app-server surfaces were read
  from the public Codex documentation, the app-server source and the protocol
  types of an installed release. One live run used codex-cli 0.179.0. The first
  release with `Interrupt` is not documented.
- **Install flow.** The plugin manifest is `.codex-plugin/plugin.json`, which
  the documentation lists as a supported compatibility fallback; it prefers a
  `plugin.json` at the plugin root. The install from a local marketplace and the
  hook trust review ran on codex-cli 0.179.0. A hook that is not trusted is skipped, and chat stays
  off without a message.
- **The mode of the running turn.** The mode read takes `collaborationMode`
  from `thread/resume`: the thread's mode, which `thread/settings/update` sets
  "for subsequent turns". The protocol types of codex-cli 0.172.0 have no
  request that reads the mode of the turn that runs: `thread/read` carries no
  mode, and `turn/settings/update` cannot change it. So a switch to Plan Mode
  during a turn holds output from the next read on, whether or not the running
  turn changed mode, and a client that keeps the switch to itself until its
  next `turn/start` is not seen until then.
- **Plan Mode without `appServer`.** Without `appServer`, or while the thread is
  unbound, delivery and receipts follow the hook's `permission_mode` hint alone.
  In a live run of package 0.9.1 on codex-cli 0.172.0 the hint never said `plan`
  in Plan Mode. The session is then reported as not in Plan Mode, and a question
  can be delivered in Plan Mode at the next prompt or tool event. Set
  `appServer` for every session that uses Plan Mode. The package keeps the hint,
  which can only refuse an output. Background:
  [#218](https://github.com/mikomiel/sessionyard/issues/218).
- **The queue wake reads Plan Mode from the session file.** The hooks of
  codex-cli 0.180.0 never report Plan Mode: `permission_mode` is `default` or
  `bypassPermissions`. So before each command the receiver reads the newest
  `turn_context` or `thread_settings_applied` record in the last 8 MiB of the
  file. Codex writes the first for each turn, without the mode until the first
  Plan turn, and the second also for a switch with no turn. Plan Mode, another
  mode, no such record or a file that cannot be read starts no command. The
  format is not a stable interface of Codex: it was read in the source at
  `rust-v0.180.0`, not observed in a live run. A release that changes it can stop
  the wake, or let it run in Plan Mode. A switch to Plan Mode after the command,
  or a switch during a turn that a later record of that turn hides, is not seen.
  The queued turn then runs, and its prompt hook can deliver a peer message in
  Plan Mode. Use `appServer` where that must not happen.
- **A stored wake cannot be taken back.** Exit code 0 of `codex queue` means only
  stored. codex-cli 0.180.0 has no command that lists or removes a stored
  message (`codex delete` removes the whole session). A message for a session
  that closed stays stored and runs at the next resume. A mute or an
  `Interrupt` after the command does not take it back: the hook of a muted
  session delivers nothing, but the turn still runs.
- **A failed queue wake blocks the next one.** After a command that failed (a
  wrong `CODEX_HOME`, a session with no saved thread, the time limit), or a
  receiver that was killed at the command, nobody knows whether a message is
  stored. The `.wake` file stays, and the session gets no further queue wake. To
  allow one again, rename `codex-<digest>.wake` in the state directory to
  `codex-<digest>.wake.ran`, as the queued turn does; `<digest>` is the first 16
  hex characters of the SHA-256 of the session id. Do not delete the file: it
  names the messages of that wake. The next new message then wakes again. A
  message that was stored after all runs too.
- **No queue wake without a `Stop`.** After a start or a resume the state is
  unknown until a turn ends. After an `Interrupt` there is none until a prompt
  and its `Stop`.
- **The queue wake is not verified live.** A probe of codex-cli 0.180.0 ran the
  command by hand: an idle TUI started the turn 2 to 7 seconds later, a message
  queued during a turn ran as its own turn after it, a message for a closed
  session ran at its resume, and a `UserPromptSubmit` hook fired on the queued
  turns. This package did not run against it. Not run: the command with only
  `HOME` and `CODEX_HOME`, a plugin's hook on a queued turn, and whether its
  `prompt` is exactly the wake text. If it is not, the `.wake` file is never
  renamed and a session gets one queue wake.
- **A session can outlive its TUI.** codex-cli 0.179.0 has `daemon_auto_start`
  on by default: the TUI starts an app-server daemon that outlives `/quit`. In a
  live run the session then stayed joined, with and without `appServer`, until
  the idle release ended it or the daemon stopped (offline within 8 s of a
  SIGTERM to the daemon). That the receiver's owner is the daemon and not the
  TUI is inferred from the source, not proven. With `appServer`, a question to
  the idle session can still wake it, and the app-server then runs a model turn
  with nobody attached; so can a queue wake with
  `codexProgram`. Two remedies: start `codex --disable daemon_auto_start`
  (in the run, `/quit` then ended the session within 6 s), or set a shorter
  `idleReleaseSeconds`. The flag does not stop an app-server that you start
  yourself. To end chat now, stop the daemon or app-server, which ends chat for
  all its threads. To stop only the deliveries and wakes of one session, mute
  it: run the CLI command `mute` with that session's binding, or use the mute
  button in the web UI. A muted session stays joined. The idle release ends the
  instance of a session that no hook and no wake reaches for
  `idleReleaseSeconds`.
  Background: [#219](https://github.com/mikomiel/sessionyard/issues/219).
- **A mode read while a turn runs.** The read resumes a running thread, which
  subscribes its connection and sends it the thread's pending server requests.
  The connection answers none of them and is closed after the answer, which
  leaves them to the session's own client. One local run against codex-cli
  0.172.0, with a stub model provider on the loopback interface and no Codex
  session client or plugin hook, observed this (`lib/appserver.js` driven by a
  script):
  - during a running turn, and inside a sync `UserPromptSubmit` hook of the
    thread's first prompt that slept 3 seconds, each mode read answered in 7
    to 10 ms;
  - a `thread/settings/update` to `plan` during a running turn made the next
    read answer Plan Mode at once, and the turn ran on to its end;
  - with a command approval pending, a resume sent that approval to the new
    connection. After the mode read closed, the session's client accepted the
    approval and the command ran. A connection that answered it with an error
    settled it instead: the command was rejected with "approval request
    failed";
  - before the thread's first turn the resume was refused (-32600 "no rollout
    found"), and the read was unknown. At the first prompt hook it answered.

  A second run, which bound the thread first, as the receiver does, took the
  read with its record checks (origin, `ephemeral`, the bound provider): idle
  after a turn and during a running turn, the resume record carried `id`,
  `status` (`idle`, then `active`), `source` (`vscode`, the origin of a thread
  that an app-server client starts), `ephemeral` false and the bound
  `modelProvider`, and each read answered `default` in 7 to 9 ms. Not
  observed: whether the TUI calls `thread/settings/update` when Plan Mode is
  switched, and whether the turn that runs takes the switch. Each output
  during a running turn costs one more connection (`initialize`,
  `thread/loaded/list`, `thread/resume`); a hook with nothing to output opens
  none, except while the heartbeat reports Plan Mode. A read that hangs costs
  each such hook up to 3 seconds; nothing backs off. A Plan reading that is
  still held at `Stop` stays published until the next heartbeat read, so an
  idle wake can wait up to 30 seconds for it instead of 2.
- **`thread/resume` as a read.** The Plan Mode read uses `thread/resume` with
  `excludeTurns`, which subscribes the connection to the thread; the receiver
  closes the connection straight after the answer. A thread with no turn yet
  refuses it, and a release whose answer lacks the origin, the `ephemeral` flag
  or the model provider is an incomplete record. Each of those leaves the
  reading unknown.
- **The idle wake is not tuned.** It ran on codex-cli 0.179.0 (see [Tested
  releases](#tested-releases)). Its numbers are not tuned to the timing of the
  earlier 0.171.0 probe: a wake starts only with 500 ms of its
  reservation left after a 1-second settlement margin, and the confirmation
  polls `thread/items/list` every 250 ms until 300 ms before that margin. Live,
  the item showed 583 ms after the add, so a wake near the end of its
  reservation can settle `uncertain` for a turn that ran. That is safe (an
  `uncertain` batch is not offered again), not lost.
- **A thread before its first user message is never woken.** Before the first
  user message codex-cli 0.171.0 answers `thread/resume` and
  `thread/turns/list` with -32600 and `thread/items/list` with -32601, so the
  reading is unknown and the wake is refused. A wake is never a thread's first
  message.
- **A release without `thread/items/list`.** The confirmation needs
  `thread/items/list`. A release that refuses it (-32601) makes every
  dispatched wake `uncertain`, never `handed`, and nothing is sent again.
- **A mute right before the write or the add.** A mute that the ledger commits
  after the last status reply is not seen: for a hook, between that reply and
  the write to its output; for a wake, between that reply and the add frame.
  Both gaps are a local request and a few synchronous checks, milliseconds.
  The status request has no timer of its own (the worker serves one request
  at a time): a status reply that is itself slower than the rest of the
  reservation, with no suspend, can still make the settlement late, for a
  hook's single status call as for a wake's; the clock checks bound
  everything else.
- **A suspend during a hook's claim.** Only the wake checks the wall clock
  against a claim. The hook path measures its reservation and its deadline on
  the monotonic clock alone, which on Linux does not count time spent suspended, so a hook
  whose host was suspended after its claim can still write after the server's
  reservation expired; the ledger closes an attempt whose reservation expired
  as `uncertain` (`claim_expired`, `agent_chat/deliveries.py`).
- **A suspend while a request is outstanding.** Node timers, like the
  monotonic clock, do not count time spent suspended. A wake's two-clock
  budget is taken when each request starts, so a request that is outstanding
  across a suspend can still wait out its timer after the resume when the
  app-server or the worker stalls. The wake then sends no add, but it can settle
  after the reservation expired, and the ledger closes the attempt as
  `uncertain`. A hook's requests behave the same way. Tracked in
  [#160](https://github.com/mikomiel/sessionyard/issues/160).
- **The wake holds the worker queue.** A claim holds the worker queue for up to
  its 30-second reservation, so a heartbeat that a start asks for during a wake
  goes out after it (inside the 90-second lease).
- **An Interrupt during a wake.** An Interrupt between the clearing read and
  the add is seen (the hook event refuses the add); one after the add frame
  cannot stop the queued turn, and a wake never clears a local stop.
- **A resume while the old process still runs.** When the new process's start
  hook is lost, a hook of the old process that is already waiting can still hand
  its batch to the old context. A start hook in the old process, such as one
  after a compaction, takes the owner watch back, so the old process's end then
  closes the receiver and the new process's interrupt is ignored. A process that
  started before the watched one (a session resumed in a long-running
  app-server) gets the watch from its start hook only, while the watched one
  runs. Where `/proc` cannot be read, an end and an interrupt from the old
  process name no owner and still count. The running state is one for the session, so a
  turn or a `Stop` in the old process still sets it. A turn hook of the old process that
  arrives after the new process's start can still take a batch or a receipts notice; the
  messages then go to the old context only.
- **A receiver of an older package keeps its config.** The next start, prompt or
  tool hook replaces a receiver that runs with another config. While a delivery
  still runs, or after an `Interrupt` until the next prompt, it stays, shows such
  a hook nothing and claims nothing more; a later hook replaces it. Messages wait
  until then. A receiver of an older package does not do that: it keeps its
  config, and the control socket in it, until it ends. End the session before
  you change `directory` or turn `chatEnabled` off: no hook reaches the running
  receiver after such a change.
- **Codex as PID 1.** A pid of 1 is never taken as a live owner. When Codex, or
  the app-server that runs the hooks, is a container's entrypoint, the receiver
  ends after three minutes without a hook, though Codex still runs. An idle
  session or a long tool call then leaves chat until the next prompt or session
  start. Run the container with an init process (`docker run --init`).
  Background: [#158](https://github.com/mikomiel/sessionyard/issues/158).
- **A delegate's hooks.** Codex gives a subagent's hooks the parent session
  id. Whether `UserPromptSubmit` and `PostToolUse` inside a subagent carry
  `agent_id` is not confirmed. Without `appServer` only `agent_id` and
  `AGENT_CHAT_DELEGATED_CHILD` protect against a delegate. The thread read
  adds a layer only for a child that reports its own thread id; a delegate that
  reports the parent's id is read as the parent.
- **Forked threads.** The documentation says a fork keeps the root session id.
  The package assumes the hook `session_id` is the id of the thread to read, so
  a fork is judged by the root thread's state.
- **A control socket for a local session.** Whether an interactive session that
  is not attached through `--remote` exposes a control socket is not
  confirmed. Without one there is no thread check and no thread read: the state
  follows the hooks.
- **The thread record fields.** The join check needs `ephemeral` as a boolean,
  `source` as a non-empty string or an object, a status of `idle`, `active` or
  `systemError`, and the model provider. They were read from the generated
  protocol types, not from a live record. A release that omits one of them, or
  reports another status, leaves the receiver at no join, and chat stays off.
- **The WebSocket upgrade path.** The upgrade path `/rpc` is accepted by the
  public server source, not confirmed against a release. The `thread/*`
  methods are experimental, so `initialize` declares `experimentalApi`; a
  release that refuses that capability fails the connection, and with it the
  bind (no join), the read (offline) and the wake (`failed`).
- **The socket check is a path check.** `CHAT_APPSERVER_UNTRUSTED` and
  `CHAT_SOCKET_UNTRUSTED` rest on `lstat` of the socket and of every directory
  above it, taken before each connection. It does not read the peer's credentials
  (Node has no portable way to), so a process of the same user, or root, that
  answers on a trusted path is trusted. A socket in a shared directory with the
  sticky bit is accepted only while the socket is the current user's. The check
  and the connect are two steps; between them only an owner of a trusted
  directory could replace the socket. A live run on a real release is still
  needed.
- **Access control lists are not read.** The path check reads owners and mode
  bits only, for sockets and for the config file alike. An access control list
  that lets another user change a directory without a group or other write bit is
  not seen; macOS ACLs are such a case. Only the lists of the config file itself, the
  state directory and the binding file are checked, by the worker on macOS
  ([Access lists on macOS](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#access-lists-on-macos)).
  That user can then move or replace the
  config or a socket there. Keep the config and the sockets under directories
  that carry no such grant. A wake queues a user turn through a socket that the
  mode-bit check cannot vouch for under such a grant; a peer that answers on a
  trusted path could also answer `handed` falsely (the text it would receive
  carries identifiers only). Background:
  [#157](https://github.com/mikomiel/sessionyard/issues/157).
- **Sandboxing.** Whether a hook command and the detached receiver may use the
  state directory's socket, the control socket and the network under every
  sandbox profile is not confirmed. A profile that blocks them leaves chat off.
- **Start inside the hook timeout.** Whether the receiver can start, bind the
  thread and join within the `SessionStart` wait (5 seconds of a 15-second
  timeout) on a real session is not confirmed. With `appServer`, the bind alone
  can take about 4 seconds (3 for the thread read and 1 for the queue probe),
  which leaves about one second of that wait for the worker's join. A thread that the
  app-server does not list yet, or does not answer for, delays the join by
  30-second periods and nothing is claimed until it joins. A later hook event
  announces the binding once the session has joined.
- **`additionalContextLimit` units.** The generated types describe a token
  threshold. The receiver bounds bytes, which exceed tokens, so the limit holds
  whatever the tokenizer does.
- **`handed` means written, not read.** For a hook, `handed` means the output
  was flushed; for a wake, that the queued turn showed in the thread's items.
  Codex does not report that the model read it.
- **A stop is seen only through `Interrupt`.** `Interrupt` does not run for
  subagents, and a stop that happens while the receiver is down is not seen
  until the next turn event. A turn that ends in an error runs neither `Interrupt`
  nor `Stop`: the session shows as busy until the next hook or the idle release.
  With `appServer`, an interrupted newest turn is also read.
- **Large retry batches (bodies mode).** A retry batch is claimed whole, up to 16 messages;
  only a first claim is packed to fit. With short synthetic values in the
  binding line (interpreter, state file and host), 16 frames at body cap 0 and
  the adapter's own lines take 7,720 bytes when every header field is at its
  widest, without sender roles. The 6,000-byte output cap leaves 5,944 bytes after the delivery line,
  and 3,894 bytes once the longest binding announcement (2,048 bytes and two
  line feeds) is counted too. A batch that does not fit renders nothing: a hook
  with no announcement to show still claims it and settles it `deferred`, and a
  hook with an announcement to show does not claim it (see Known limit under
  Tool route). Sixteen messages with short bodies also take more than 3,894
  bytes, so a full retry batch is not claimed while an announcement of that size
  is in front of it. One message at its widest takes 1,600 bytes in the same
  fixture, which leaves 2,294 bytes at the smallest bound for longer
  interpreter, state and host values, so a packed first claim can be delivered.
  `test/notice.test.js` holds a first claim to that bound.
- **Fallback route room beside a binding.** On `mcp-with-cli-fallback` a binding
  still to be shown and the notice after it take 348 bytes more than on `cli`
  in metadata mode and 286 bytes more in bodies mode, so a batch beside that
  binding is not claimed that many bytes sooner.
- **Self-started turns.** `UserPromptSubmit` also fires for turns the operator
  did not type. Each is a turn start to the receiver and may be delivered to.
- **Receipts are untested live.** Sender receipts have run only against doubles
  and one test of the real hook command, receiver and socket with a worker
  double; no Codex session has shown a notice. A wake does not carry receipts, so
  an idle session sees them only after its next turn starts. As for a delivery,
  the hook's receipt means the text was flushed, not read, and a receipt is
  marked at that point.
- **No title.** Hooks carry no session title and none is read. The server keeps
  the stored title.
- **Per-event cost and process ownership.** Each event starts a Node process.
  The orphan check and the owner hint assume the hook's parent process, or the
  shell above it, belongs to Codex; the contract tests cannot confirm that.
- **Reused pids off Linux.** The start time comes from `/proc`. Where `/proc`
  cannot be read, only the pid is checked, both for the owner check and for the
  holder of the bind lock.
- **Hard links for the bind lock and the socket.** The lock is created and
  retired with hard links, and the listener's socket is linked into place from
  a private name, so the state directory must be on a file system that supports
  them. Where `link` fails, the receiver does not start and chat stays off.
  Linking a socket file was checked on Linux only.
- **A start during a close.** A closing receiver holds the bind lock for the
  few system calls of its close. A receiver that starts inside that window
  exits as a running one (`CHAT_RECEIVER_RUNNING`), so the hook event that
  started it finds no receiver; the next hook event starts another.
- **A kill between listen and link.** A receiver killed after its listener
  bound the private name and before that name was dropped leaves a socket file
  with a 12-character hexadecimal name in the state directory. Nothing reads
  it and nothing removes it; delete it by hand.
- **A kill inside a lock takeover.** A dead receiver's lock is taken over
  automatically on the next start. A process killed during lock acquisition
  (`takeLock` or `takeBindLock`) can leave an orphaned `<lock>.<uuid>` temporary
  file; delete it once no owning process is running. Note that
  `<harness>-<hash>.lock` is held by a hook process PID, while `<socket>.bind`
  is held by a receiver PID. A process killed inside lock retirement (between
  linking `<lock>.retired-<hash>` or `<lock>.retired-empty-<dev>-<ino>` and
  unlinking it) leaves that retired name next to the dead owner's lock; every
  later receiver for that session then stands back until you confirm no live
  process owns the lock and remove both the lock and the retired file. Age is
  not used to clear it, because an age rule is what let two receivers hold the
  lock. The window is two system calls wide.
- **Connection key rotation and upgrades.** To rotate a compromised connection
  key, revoke the agent principal (which ends its active instances immediately),
  restore it when ready, and restart Codex with a freshly minted
  `AGENT_CHAT_CONNECTION_KEY` (do not reuse a static or shared key from the
  environment or launcher). Restart active Codex sessions after upgrading this
  package so hooks and workers load the new runtime.
- **Non-interactive runs.** `codex exec` is not exercised. With `appServer` its
  thread is refused as a child; without it nothing distinguishes it.
- **Short state path.** A `directory` whose canonical path is over 75 bytes
  disables chat, silently: the socket name takes 28 bytes of the 103 that a Unix
  socket path may have.
- **No in-session off switch.** Chat for a session ends with the session. To
  keep a session off, start it without the plugin or without the variable.

## Security boundaries

- Chat is off unless a private `0600`, current-user-owned, non-symlinked,
  single-link file
  named by `AGENT_CHAT_CODEX_CONFIG`, in a directory that nobody else can change,
  opts the process in. A delegated child
  never joins.
- The host token is read from that file only. It travels to the worker on stdin. The
  receiver environment is the config path and the digest of the connection key, when
  there is one, and with the queue wake also `HOME` and `CODEX_HOME`. The worker
  environment is empty. No token appears in argv or in any
  log line, and hooks never forward it. The receiver's arguments are the session id,
  the pid of its owner and the canonical state directory.
- The variable is part of the Codex environment, so a command the session runs
  as the same user can read the file. Use a host token that is meant for this
  session.
- The socket lives in the private state directory, is owner-only, serves one
  request per connection and refuses a line over 64 KiB. A hook connects only to
  a socket of the current user below directories that nobody else can change, and
  prints nothing otherwise. A live receiver is
  never taken over, and a path that is not a socket is never replaced. A socket
  left by a dead receiver is replaced only after a refused connection proves
  that nothing listens on it; any other probe result counts as a running
  receiver. The probe, the unlink and the bind run under one lock file next to
  the socket, so two receivers that start for one session cannot unlink each
  other's live socket. The lock holds its owner as `<pid> <start time> <token>`
  and is created whole, so no reader sees a partial one. It is taken over only
  when that process is gone: its pid does not run, or runs with another start
  time. A lock that cannot be read counts as held, and age is never a reason
  to take it. To take over, a contender first gives the lock a second name that
  only one contender can create for that owner line, and unlinks the lock only
  if that name still holds the line it read. A contender with an old reading
  therefore cannot remove a successor's lock, and at most one receiver binds.
- Closing a Node listener unlinks the name it was bound under, whatever is at
  that name by then. The receiver therefore binds under a private name, links
  it to the socket path and drops the private name. When it closes, it takes
  the same bind lock, removes the socket path only while that path is still its
  own file (same device and inode), releases the lock, and then closes the
  listener. The check and the unlink are two system calls, and a successor
  publishes its socket under that lock, so no successor can link its socket
  between them. A receiver that closes after its successor bound the path leaves
  the successor's socket alone. A receiver that cannot take the lock at close
  leaves the socket path in place, because the holder may be publishing its own
  socket there, and still closes its listener; a dead socket file is what the
  next receiver's stale-socket check already replaces.
- The worker has the state directory, as its canonical path, as its working
  directory and as the directory it keeps the binding file in.
- The app-server client answers a server request with a method-not-found error.
  It completes the upgrade only on an answer whose whole status line is
  `HTTP/1.1 101`, then the end of the line or a space and a reason phrase of
  visible ASCII, spaces and tabs, whose header lines are all `name: value` with a
  token for a name and no control byte in the value (NUL, the rest of C0 except
  tab, and DEL), and whose whole head, terminator included, is within 16 KiB. Only
  space and tab are trimmed from a value or a `Connection` token, never what a
  general-purpose trim would take. The answer needs `Upgrade: websocket`, a
  `Connection` header with the `Upgrade` token (any case) and the
  `Sec-WebSocket-Accept` proof, and it is refused if it names an extension or a
  subprotocol (none is offered). A refused answer fails the connection as a
  protocol error before the client sends `initialize` or anything else. It
  checks every server frame against RFC 6455 section 5 before it reads it. It
  refuses a frame with FIN=0 (fragmentation is not supported, so a continuation
  frame is refused too), an opcode that is not text, close, ping or pong (binary
  included), a control frame with FIN=0 or more than 125 bytes of payload, a text
  frame that is not valid UTF-8, a masked frame, a frame with a reserved bit set
  (it negotiates no extension) and a frame whose length is not in its shortest
  form (16 bits from 126, 64 bits from 65536; a 64-bit length with its top bit set
  is over the frame limit). The connection fails as a protocol error and the frame
  is never read. A close frame ends the connection and a pong is dropped; the
  body of a close is not checked. It sends only the methods listed under
  [App-server control socket](#app-server-control-socket) and carries no
  credential. The one write is the wake's queued user turn, whose text is a
  fixed line and server-issued identifiers, never a body or a sender-supplied
  string.
- The queue wake starts one program that the config file names, checked before
  each start (see Queue wake under [Behaviour](#behaviour)). Its arguments are
  the session id and a fixed text, and both are visible in the process list. A
  queued turn has the authority of a user turn, so the text asks for nothing.
  Before the command the receiver reads the end of the session file that the
  `Stop` hook named, for the mode; nothing of it is sent or written.
  A prompt that someone types with exactly that text renames the `.wake` file,
  so a second wake can then be stored.
- The plugin only reads SessionYard and delivers to its own session. It never
  publishes, merges, deploys or grants authority.

## Tested releases

The hook commands of the published 0.12.0 package ran against the published 0.12.0 server
with simulated Codex payloads: join, one delivery at the tool hook (`handed`), stop and end.
Codex itself did not run them.

One app-server probe ran against codex-cli 0.171.0, with a TUI attached
through `--remote` to `codex app-server --listen unix://PATH`. It checked the
shapes this package validates, with the package's own client: the upgrade
answer, `thread/loaded/list`, the `thread/read` record (`source` "vscode",
status `idle`), the `thread/resume` record with its collaboration mode, and the
newest turn. All passed. It also found that PATH is a symlink to a socket in
Codex's own private directory, which the trust check now follows. Before the
first user message `thread/resume` and `thread/turns/list` answer an error, and
the read is unknown. The same probe also ran the wake once against
codex-cli 0.171.0, with the library of the earlier wake branch (8f2eb8a), not the
library of this version: it settled `handed` after 580 ms. The add reply echoed
`clientUserMessageId` exactly inside `queuedSubmission`; the `userMessage` item
carried it as `clientId` and showed on the third poll of `thread/items/list`
(+583 ms); the fence's delete of the real id answered `{"deleted":false}` at
+75 ms, before `thread/status/changed` (active) at +78 ms, and a delete of a
random id answered the same. `deleted: true` was never observed. Before the
first user message `thread/resume` and `thread/turns/list` answered -32600 and
`thread/items/list` -32601. The plugin's prompt hook fired on the queued turn.
That probe ran the earlier library; hooks, the worker and the join did not run
in it.

One live run used codex-cli 0.179.0 in its TUI, with source `e5415cc` (0.14.0
with the idle release), a stub model, a disposable service on loopback and
`idleReleaseSeconds: 60`. Hook-only, these passed: the install from a local
marketplace with hook trust, join, delivery at the next prompt, idle release
after 62-69 s, and rejoin, with the waiting question at the prompt after the
rejoin turn. With `appServer`, these passed: join, idle wake without a prompt
(5.3 s after the send), idle release, rejoin and then the wake. `NOT RUN`:
delivery at a tool hook, an ack or reply by the model, `Interrupt`, Plan Mode,
`noticeBodies` and the MCP tool route. The
[compatibility matrix](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#compatibility)
records the run. No minimum release is claimed, and the contract tests use
hook-payload, worker and app-server doubles.

## Test

```sh
cd integrations/codex
node --test
```

The suite covers config refusal, the worker join frame, frame validation and request deadline,
the rejoin policy pinned to `agent_chat/contract.py`, the shared notice vectors,
the notice limits at the smallest bound, the socket, its stale-socket recovery, its shutdown beside a successor and under a held bind lock and its start handshake, the bind lock (a live owner, a dead owner, a reused pid, an interleaved takeover and several contender processes over one stale lock), the shared socket trust rule against an injected file system (the 103-byte path limit on the real path included, and a directory named with doubled or trailing separators or a `.` name), the hook and the client against a real receiver socket
on trusted and untrusted paths, the state directory resolved once behind a link and handed to the receiver, which refuses a directory that resolves differently, the WebSocket client against a
fake control socket on a real Unix socket (the upgrade answer checked whole, status line and header values included, the bind, its queue probe and the newest-turn statuses and thread statuses that are not strings, a `thread/read` record that must be complete before an idle read goes on, the bind's commit fence for a retired worker, the wake's add, its fence only on an echoed client id, its confirmation and its deadlines, the socket identity across its two connections and through a final link, and the trust rule against real file systems, a path resolved the way the kernel walks it included), the receiver's state, delivery, the idle wake and its poll (the refresh after a start, single flight, the backoff, a heartbeat that counts as published only once it is confirmed), the wake text (the fixed line and the rows, no binding, and a claim sized by the same renderer), a wake's reservation that is too short (`failed`, nothing sent), a suspend before the add measured on the wall clock (and a wall clock stepped back), the budget after the add after a suspend, a wake's second status after its fresh reading (a mute committed meanwhile), a prompt that takes over from a wake poll that has not claimed and does not wait for one on its refresh read,
settlement, rejoin, idle release and shutdown with a manual clock, sender receipts (the offer
rules, the output-time check (mute and age), the confirmation and the mark, one
request per pass, that a delivery, the binding and a wake are
byte-identical with receipts pending, and that a wake and `Stop` carry no
notice), the hook commands
with payload doubles (output cap, write receipts, delegated refusal, owner
hint), the plugin shape that Codex reads, and runs of the real hook and
receiver processes against a fake worker and a fake app-server, the queue wake
against a fake `codex` program (arguments, environment, closed input, time limit,
program check, Plan Mode from the session file, one stored wake), and the wake beside another producer of the same
thread. It needs no
Codex install, no PostgreSQL, no service and no credential.
