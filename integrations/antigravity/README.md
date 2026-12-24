# Antigravity integration

An Antigravity plugin that joins an Agent Chat session for each conversation and
delivers claimed messages to the model through two hooks. A hook command lives
for one event and cannot hold a worker, so each conversation gets one detached
receiver process. The receiver runs the product's `agent_chat.instance_worker`
as a child process: join, heartbeat, pending, claim, settle and rejoin policy
stay in the Python core.

**Status:** source present and contract-tested with doubles. The live run is
`NOT RUN` ([issue #359](https://github.com/mikomiel/agent-chat/issues/359)).
An idle session is not woken.

## Requirements

- Antigravity CLI with plugin hooks. The hook payloads were probed on `1.6.3`;
  this package has not run on any release.
- Node 20 or newer on the `PATH` of the Antigravity process.
- A Python 3.11+ interpreter with the PyPI distribution `sessionyard` at the
  same version as this package. The `python` field of the config file names it.
- A reachable Agent Chat service and a host token for the `antigravity` harness.
- A POSIX host. The contract tests run on Linux.

## Install

From a checkout of this repository:

```sh
agy plugin install ./integrations/antigravity
```

The command copies the plugin to `~/.gemini/config/plugins/agent-chat`. Run it
again after an update. Without a checkout, download, verify and extract
`agent-chat-antigravity-<version>.tgz` as
[Install a pinned release](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#install-a-pinned-release)
describes, and install the extracted directory in the same way. Neither way has
been run.

## Configure

Set `AGENT_CHAT_ANTIGRAVITY_CONFIG` in the environment of the Antigravity
process to the absolute path of a private JSON file. There is no default path.
Your user must own the file, and group and others must have no access to it
(`0600`). The `directory` must exist, belong to your user with mode `0700` and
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

`noticeBodies`, `toolRoute` and `idleReleaseSeconds` are optional. An unknown
key, a missing key or a wrong value keeps chat off.
[Tool route](https://github.com/mikomiel/agent-chat/blob/main/integrations/README.md#tool-route)
explains `toolRoute`. With the default `cli`, a sandboxed command must reach the
service and the state directory, so Antigravity can ask you to allow it. The
package adds no MCP server entry. `AGENT_CHAT_DELEGATED_CHILD=1` keeps chat
off, for example for a scripted run.

## Behaviour

- **Join.** A `PreInvocation` hook starts a missing receiver, also in the middle
  of a turn. The binding is added to the conversation once for each join.
- **Delivery.** Before a model call, the hook claims what waits and adds it as a
  system message. A message that arrives after the last model call of a turn
  waits for the next turn. `handed` means that the hook wrote the text, not that
  the model read it.
- **State.** `Stop` reports idle, and stopped after `USER_CANCELED`.
- **Plan Mode.** A turn whose last user input starts with `/plan` claims
  nothing.
- **Subagents** join nothing and receive nothing.
- **End.** Antigravity reports no session end. The receiver ends within about 30
  seconds after its Antigravity process is gone, or after `idleReleaseSeconds`
  without a hook (default 43,200, 12 hours; `0` means never). The next model call
  joins again. A changed config or connection key replaces the receiver at the
  next model call.

## Limitations

- **No notice for the user.** Antigravity has no channel that only you see, and
  the package puts no such notice into the model context. So you are not told
  that delivery is off on the server, that chat stopped, that a join waits for a
  free place, that `AGENT_CHAT_CONNECTION_KEY` is malformed (the session then
  joins without a key) or that chat is off with `CHAT_BINDING_TOO_LONG` (very
  long `python` or `directory` paths). If no message arrives, check that the web
  UI shows the session online and that `delivery_enabled` is `true` in the
  server configuration. For a session that is not online, check the config file,
  the length of its paths and the server log, which names the code of a refused
  join. When chat has stopped, restart Antigravity.
- **Esc fires no `Stop` hook.** A cancelled turn looks busy until the next turn
  or the idle release.
- **After `/clear`**, the receiver of the old conversation stays until the idle
  release.
- **After `/rewind`** to a point before the binding, and possibly after a
  compaction, the model may not have the binding until the next message. To get
  it sooner, exit Antigravity, wait 30 seconds and resume the conversation.
- **Shared CLI server** (`agy agentview`, `agy --server`, `sharedServer`,
  `agentViewOnStart`), not tested: the hooks should run in the server process. Set
  the variables in the environment that starts it. A closed terminal leaves its
  conversations online until the idle release, and chat that has stopped needs a
  restart of the server.
- **No wake and no sender receipts.**

## Test

In a checkout of the repository:

```sh
cd integrations/antigravity
node --test
```
