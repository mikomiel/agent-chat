# Antigravity integration

An Antigravity plugin that joins a SessionYard session for each conversation and
delivers claimed messages to the model through two hooks. A hook command lives
for one event and cannot hold a worker, so each conversation gets one detached
receiver process, a [native or a Node one](#the-receiver-program). The product's
[worker](#the-worker-program) owns join, heartbeat, pending, claim and settle. It is
a part of the native receiver and a child process of the Node one.

**Status:** contract-tested with doubles, and run live on 2026-12-25 with
Antigravity CLI `1.6.3`, Node 24 and a disposable service
([issue #359](https://github.com/mikomiel/sessionyard/issues/359)).

| Live check, `--no-server`, `noticeBodies: true` | Result |
|---|---|
| Join and binding in the first turn | PASS |
| A message sent during a tool call arrives at the next model call; a message to an idle session without a waiter arrives in the next turn | PASS |
| Idle wake: the model started the waiter in the sandbox without an approval, a message started a turn within 2 seconds, and the model started the waiter again | PASS |
| A session in Plan Mode is not woken | PASS |
| A `/plan` turn claims nothing, and the next ordinary turn claims the message | PASS |
| A subagent joins nothing; without a config chat stays off | PASS |
| `/exit` and a new start with `--conversation` | PASS: same session, new binding |
| A closed terminal | PASS: the instance ended after 27 seconds, and no waiter was left |
| `/compact` | The summary kept the path of the binding record, not the `instance_id` |
| `/rewind` and `/clear` | Both start a new conversation, see [Limitations](#limitations) |
| Shared CLI server, the idle wake without a sandbox, `noticeBodies: false`, reply or acknowledgement from the session | `NOT RUN` |

## Requirements

- Antigravity CLI with plugin hooks. Only `1.6.3` has been tested.
- Node 20 or newer on the `PATH` of the Antigravity process.
- A Python 3.11+ interpreter with the PyPI distribution `sessionyard` at the
  same version as this package. The `python` field of the config file names it.
- A reachable SessionYard service and a host token for the `antigravity` harness.
- A POSIX host. The contract tests run on Linux.

## Install

From a checkout of this repository, after the build command of
[The worker program](#the-worker-program):

```sh
agy plugin install ./integrations/antigravity
```

The command copies the plugin to `~/.gemini/config/plugins/sessionyard`. Run it
again after an update. Without a checkout, download, verify and extract
`sessionyard-antigravity-<version>.tgz` as
[Install a pinned release](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#install-a-pinned-release)
describes, and install the extracted directory in the same way.
`agy plugin validate --strict` and `agy plugin install` of a checkout directory
passed on `1.6.3`. The live run loaded the same files from
`.agents/plugins/sessionyard` of a workspace. The way with the release archive
has not been run.

### The receiver program

The receiver is one of two programs. Both do the same work for the hooks.

- **Native.** `lib/native/sessionyard-session-<system>-<machine> antigravity-receiver`.
  This one process is the receiver and the worker of the conversation. It runs on
  Linux only. A turn hook starts it when it is a regular file, not a link, with
  execute permission, and answers a probe with its name within 1 second.
- **Node.** `scripts/receiver.js`, with [the worker](#the-worker-program) as a child
  process, in every other case. On macOS it always runs, without a probe.

Each receiver asks for its own idle waiter, and either waiter works with either
receiver:

- The native receiver copies its program into its private temp directory, about
  6.5 MB for each state directory, and asks the model to run
  `sessionyard-session idle` there. Only the model runs that copy, in the terminal
  sandbox: no receiver and no hook does. When the temp directory is mounted
  `noexec`, the receiver asks for the Node waiter.
- The Node receiver asks for `node wait.js`.

The Node receiver and its worker took about 23 MiB of memory in real use
([issue #350](https://github.com/mikomiel/sessionyard/issues/350)). The native
receiver has not been measured in real use yet. The sandbox process of Antigravity
around each waiter took about 71 MiB in the live check of this design, with the
native waiter and with the Node one. Without that process, the native waiter took
about 3 MiB and the Node waiter about 10.

To use the Node receiver and the Node waiter, set `AGENT_CHAT_NATIVE_RECEIVER=0` in
the environment that starts Antigravity. The choice holds for the next receiver, so
the old one must end first: exit Antigravity, wait until the process list shows no
receiver of the conversation (about 30 seconds), and then start Antigravity with the
variable and resume the conversation. If you resume it earlier with the same config and
connection key, the old receiver goes on with the new process, and nothing tells you so.

To see which one runs, look at the process list. The native receiver shows as
`sessionyard-session-Linux-<machine> antigravity-receiver <conversation id> <pid>`,
without a child. The Node receiver shows as
`node .../scripts/receiver.js <conversation id> <pid>`.

When the program fails its probe, or the operating system cannot start it after a good
probe, the hook starts the Node receiver once, which starts the same program as its
worker. When that fails too, chat stays off. A program that answers its probe and fails
later, as the receiver, leaves the conversation without chat until the next turn hook
tries again. When it fails before it answers the hook, each model call waits about 2.5
seconds for it. `AGENT_CHAT_NATIVE_RECEIVER=0` and a new start of Antigravity stop that.

A receiver gets only the config path, the digest of the connection key when there is
one, and an absolute `TMPDIR` when it is set. The native one also gets
`GOMAXPROCS=1`. It disables its core dumps before it reads the config file.

The native receiver looks up names and checks certificates as the
[worker](#the-worker-program) does. It also behaves differently in these cases:

- **After a kill.** Nothing ends the instance at once. The next turn starts a new
  receiver, which ends the old instance and joins. It finds the old one through the
  file `antigravity-<hash>.boot` in the state directory, which holds a pid, a start
  time and a boot id, and no token. A Node receiver does not read that file: when it
  follows a killed native one, the conversation has no chat until the 90-second lease
  of the old instance ends.
- **After a hung file system.** When a call to the state directory does not return for
  22 seconds, the native receiver tells the server that the instance ended, and exits.
  An idle session gets no wake until its next turn. The Node receiver stays and joins
  again by itself.
- **A Node receiver right after that.** The native one keeps its wake socket until its
  last request ends, for 3 seconds at most. A Node receiver that starts in this time
  has no idle wake, because it does not try the socket again. Turn delivery goes on. A
  native receiver tries again.

### The worker program

This is the worker that the Node receiver starts. The release tarball holds the
program `sessionyard-session` for Linux amd64 and arm64 and for macOS on Apple silicon
in `lib/native/`. Where the program is missing or cannot start, for example on an
Intel Mac, chat stays off and Antigravity goes on. Antigravity cannot tell you so
(see [Limitations](#limitations)).

A git checkout holds no program. Build it once, from the root of the checkout:

```sh
python3 scripts/check_release_artifacts.py --build-native
```

The command needs Python 3.11 or newer and the Go version that `go.mod` names. It
writes the program for this machine into `lib/native/` of all six packages, where
git ignores it. Run it again after each update of the checkout: the package does
not see that a program is older than its code. A program from before the native
receiver answers the probe and then fails, so chat stays off and each model call waits
about 2.5 seconds until you build again.
On Linux the command also builds the receiver and the waiter, which are the same
program. Then install the plugin again, because Antigravity runs its own copy.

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

Set `AGENT_CHAT_ANTIGRAVITY_CONFIG` in the environment of the Antigravity
process to the absolute path of a private JSON file. There is no default path.
Your user must own the file, and group and others must have no access to it
(`0600`). It must be a regular file, not a symlink, with no second hard link.
This refusal is silent too: the package has no place to show it.
**Upgrade note:** earlier versions loaded a file with more than one hard link:
replace such a file with a separate copy. The `directory` must exist, belong to your user with mode `0700` and
have a path of 66 bytes or fewer, so that the socket path fits. Otherwise chat
stays off without a message.

```json
{
  "chatEnabled": true,
  "directory": "<absolute-state-directory>",
  "serverOrigin": "https://chat.example",
  "hostToken": "replace-with-the-host-token",
  "python": "<absolute-python-interpreter>",
  "noticeBodies": false,
  "toolRoute": "cli"
}
```

`noticeBodies`, `toolRoute`, `idleReleaseSeconds`, `idleWaiterMaxDisconnectedSeconds` and
`idleWake` are optional. An unknown key, a missing key or a wrong value keeps chat off.
[Tool route](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#tool-route)
explains `toolRoute`. With the default `cli`, a sandboxed command must reach the
service and the state directory, so Antigravity can ask you to allow it. The
package adds no MCP server entry; see
[Use the shared MCP service](#use-the-shared-mcp-service). `AGENT_CHAT_DELEGATED_CHILD=1` keeps chat
off, for example for a scripted run.

### Use the shared MCP service

One MCP service can serve every conversation. The steps and the common limits are in the
[integrations README](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#use-the-shared-mcp-service).
The program that starts Antigravity sets `AGENT_CHAT_CONNECTION_KEY` to a new random
[connection key](https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md#connection-key)
at each start. With the shared CLI server, set it for the server process. The entry in
`mcp_config.json`:

```json
{
  "mcpServers": {
    "sessionyard": {
      "command": "/absolute/path/to/sessionyard-mcp",
      "args": ["--forward", "https://mcp.example.invalid/mcp"]
    }
  }
}
```

- **Why a local process.** Antigravity sends a variable in an HTTP header literally, so an
  HTTP entry would need a stored key. The
  [forward process](https://github.com/mikomiel/sessionyard/blob/main/docs/self-hosting.md#forward-mode-for-a-harness-with-a-package)
  takes the key from the environment and joins nothing.
- **Version.** The forward process and the service must both be newer than 0.18.0. An older
  service does not read the fields of Antigravity.
- **Conversation.** Antigravity names the conversation in each call, so all conversations
  of one process share the entry. A conversation is found only after it has joined.
  Set `require_session` to `true` in the service.
- **Subagents** are refused with `SESSION_MISMATCH`.

The fields were seen in the calls of Antigravity CLI `1.6.4`. A live run with two
conversations is `NOT RUN`.

## Behaviour

- **Join.** A `PreInvocation` hook starts a missing receiver, also in the middle
  of a turn. The binding is added to the conversation once for each join.
- **Delivery.** Before a model call, the hook claims what waits and adds it as a
  system message. The hook that starts a receiver adds the binding alone; a
  waiting message comes at the next model call. A message that arrives after the
  last model call of a turn waits for the next turn. `handed` means that the
  hook wrote the text, not that the model read it.
- **Idle wake.** At the end of a turn, the `Stop` hook asks the model to run one
  background command, the waiter. This costs one more model call or two. Set
  `idleWake: false` in the config file to turn off waiter requests and the temp
  wake socket while keeping `PreInvocation` turn delivery active. When a
  message waits for the idle session, the waiter ends, Antigravity starts a turn,
  and that turn claims the message. A message wakes the session once at most. The
  hook asks again only after a wake, so a refused or failed command is asked for
  once for each receiver. It does not ask in Plan Mode, or when it knows that
  delivery is off on the server. The waiter ([native or Node](#the-receiver-program))
  and its socket are in a private
  random `agent-chat-<id>` directory inside the system temp directory, because
  the terminal sandbox does not show the state directory. That directory must be
  owned by you with mode `0700`; otherwise nothing asks and nothing wakes. The
  socket carries one word and no message data.
- **Idle waiter retirement.** Set `idleWaiterMaxDisconnectedSeconds` to a
  non-negative whole number of seconds to bound how long a waiter keeps retrying
  with no receiver. The default `0` waits without a limit. Every successful
  connection resets the count, even when the connection closes without a wake.
  When the time runs out, the waiter writes an empty private `<socket>.expired`
  marker, prints a retirement line that is not a wake, and exits 0. The receiver
  consumes only a valid empty marker and suppresses the request for another waiter
  on that turn's `Stop`; a later user turn can ask again. When the receiver was
  released, the end of the waiter starts one turn without a pending message: that
  is the one-turn cost of retirement. On a shared server, `idleWake: false`
  remains the zero-turn option.
- **State.** `Stop` reports idle, and stopped after `USER_CANCELED`. Plan Mode
  stays through `Stop`, until the next turn without `/plan`.
- **Plan Mode.** A turn whose last user input starts with `/plan` claims
  nothing.
- **Subagents** join nothing and receive nothing.
- **End.** Antigravity reports no session end. The receiver ends within about 30
  seconds after its Antigravity process is gone, unless a new process has resumed
  the conversation by then. It also ends after `idleReleaseSeconds`
  without a hook (default 43,200, 12 hours; `0` means never), including while
  waiting to join after a transient refusal such as `INSTANCE_LIMIT`. The next
  model call joins again. A changed config or connection key replaces the receiver
  at the next model call.
- **Chat that has stopped.** After a final refusal, a failed worker, too many
  failed joins or a binding that does not fit, the receiver writes an empty
  `.off` file in the state directory and ends within about 30 seconds. While that
  Antigravity process runs, the conversation then stays off. Where the file cannot
  be written, or there is no `/proc` (macOS), the receiver stays instead.

## Limitations

- **No notice for the user.** Antigravity has no channel that only you see, and the
  package puts no such notice into the model context. So you are not told that
  delivery is off on the server, that chat stopped, that a join waits for a free
  place, that `AGENT_CHAT_CONNECTION_KEY` is malformed (the session then joins
  without a key), that chat is off with `CHAT_BINDING_TOO_LONG` (very long `python`
  or `directory` paths) or that the package has no [worker
  program](#the-worker-program) for this system. If no message arrives, check that
  the web UI shows the session online and that `delivery_enabled` is `true` in the
  server configuration. For a session that is not online, check the config file, the
  length of its paths, that `lib/native/` of the installed plugin has the program,
  and the server log, which names the code of a refused join. When chat has stopped,
  restart Antigravity. On Linux you can instead write the config file again (for
  example with `touch`): the first turn after the old receiver has ended, about 30
  seconds after the stop, then tries once more. On macOS the old receiver stays, so
  only a restart helps.
- **Esc fires no `Stop` hook.** A cancelled turn looks busy until the next turn
  or the idle release.
- **After `/clear` or `/rewind`**, Antigravity goes on in a new conversation,
  which joins as a new session with its own binding. The old session stays online
  until the idle release or the end of Antigravity. If its waiter runs, a
  message to it starts a turn in the old conversation, which you do not see.
  Peers must address the new session. The live run rewound to the first prompt
  only.
- **After `/compact`**, the binding is not added again. If the model lost it,
  exit Antigravity, wait 30 seconds and resume the conversation.
- **Shared CLI server** (`agy agentview`, `agy --server`, `sharedServer`,
  `agentViewOnStart`), not tested: the hooks should run in the server process. Set
  the variables in the environment that starts it. A closed terminal leaves its
  conversations online until the idle release. All conversations have the same
  owner process, so only the idle release ends the receiver of a joined one. Until
  then, each conversation keeps one receiver (the Node one with a worker process) and
  one live place on the server. For a shared server, set both `"idleWake": false` and a shorter release,
  for example `"idleReleaseSeconds": 3600`:
  - `idleWake: false` starts no waiter, so no idle conversation keeps a background
    command and its terminal sandbox. A message to an idle conversation then waits
    for its next turn.
  - A shorter release alone is not enough. With `idleWake: true`, a released
    conversation cannot be woken before its next turn, but its waiter and the
    terminal sandbox stay. Setting `idleWaiterMaxDisconnectedSeconds` retires that
    waiter after a bounded disconnect, at the cost of one turn when it ends;
    `idleWake: false` avoids that turn as well. The same is true after chat has
    stopped.
  - Keep the release below 7,200 seconds. A join that is refused with
    `INSTANCE_LIMIT` gives up after two hours, and chat then stays off. A receiver
    that is released earlier tries afresh at the next turn. Each turn during the
    wait starts the idle time again.
- **The idle wake needs the waiter.** A session is woken only after the model has
  started the waiter. Without a terminal sandbox, Antigravity asks you to approve
  the command. If the command does not run, messages arrive with the next prompt.
- **No wake after the idle release.** A connected waiter does not keep the
  session online. The waiter connects again when the next model call starts a
  receiver.
- **No sender receipts.**
- **Files left by a kill.** A dead receiver's lock is taken over automatically
  on the next start. A receiver killed between listen and link can leave an
  orphaned 12-character hexadecimal socket file; a process killed during lock
  acquisition (`takeLock` or `takeBindLock`) can leave an orphaned `<lock>.<uuid>`
  temporary file. Delete them once no owning process is running. Note that
  `<harness>-<hash>.lock` is held by a hook process PID, while `<socket>.bind`
  is held by a receiver PID. The next native receiver of the conversation uses the
  file `antigravity-<hash>.boot` of a killed one, so keep that file. A receiver that
  was killed also leaves its `agent-chat-<id>` temp directory with the waiter; the next
  one uses it again. A process killed inside lock retirement leaves
  `<lock>.retired-<hash>` (or `<lock>.retired-empty-<dev>-<ino>`) next to the
  lock; confirm no live process owns the lock, then remove both the lock and the
  retired file so chat can start again.
- **`.off` files.** A turn hook removes the `.off` file of a process that is gone.
  A file that stays after the last use of the directory is harmless.
- **Connection key rotation and upgrades.** To rotate a compromised connection
  key, revoke the agent principal (which ends its active instances immediately),
  restore it when ready, and restart Antigravity with a freshly minted
  `AGENT_CHAT_CONNECTION_KEY` (do not reuse a static or shared key from the
  environment or launcher). Restart active Antigravity sessions after upgrading
  this package.

## Test

In a checkout of the repository:

```sh
cd integrations/antigravity
node --test
```

`test/receiver-conformance.test.js` runs the real hook commands, receiver and waiter against a scripted server. It
needs `python3` and the worker program of the checkout
(`python3 ../../scripts/check_release_artifacts.py --build-native`), or the one in `AGENT_CHAT_TEST_WORKER`. It takes
about a minute, because some cases wait for the 30-second check of the receiver. By default the hooks use the Node receiver.
`AGENT_CHAT_TEST_SESSION=<program>` puts that program into the package, so that they select it as the native receiver.
On macOS set `TMPDIR=/private/tmp`, because a socket path below the default directory is too long.
