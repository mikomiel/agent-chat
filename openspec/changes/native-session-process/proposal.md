# Proposal

## Why

Each session of a native package runs one Python process, `agent_chat.instance_worker`. Claude Code, Codex and Antigravity add one Node receiver for each session. Issue #350 decided on 2026-12-30 to replace the Python worker with a Go program in every package, and the receiver of Claude Code after it.

The prototype left two problems open. After a kill of the single process, nothing ended its instance, and the session had no chat for 91 to 105 seconds. One worker operation had no hard time limit. This change settles both before the code.

## What Changes

- Add one static Go program, `agent-chat-session`, with a `worker` and a `receiver` subcommand. It ships in `lib/native/` of the package tarballs, and in the zip that the Claude Code marketplace installs.
- **Track A, native worker in every package:**
  - `agent-chat-session worker` answers the worker protocol as the Python worker does. One conformance suite runs against both.
  - All six packages start the native worker. The Python worker is the fallback, and `AGENT_CHAT_NATIVE_WORKER=0` selects it.
  - The stdio MCP mode sends its requests in its own process and starts no worker.
  - **BREAKING:** the Python worker is removed at the end, under the conditions in `design.md`.
- **Track B, native receiver for Claude Code:**
  - `agent-chat-session receiver` replaces the Node receiver and has the worker inside it. `AGENT_CHAT_NATIVE_RECEIVER=0` selects the Node receiver.
  - A pointer file lets the next process end the instance of a killed one.
  - An operation that has not returned after 22 seconds ends the process.

The prototype measured about 17 MiB less for the receiver and the worker of an idle Claude Code session. The native worker alone saves about 2 MB for each session.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-clients`: the native worker, its selection and its delivery; the native receiver of Claude Code with its takeover and its operation limit; the stdio mode without a worker process.

## Non-goals

- No change of the server, the database or the worker protocol.
- No supervisor, no process that serves several sessions, and no platform wheel.
- No native receiver for Antigravity in this change: it follows in its own change. The Codex receiver needs a measurement and a separate decision first.
- No native receiver for macOS, and no removal of the Node receiver.
- No Go version of the CLI, the `Adapter` or the MCP service.

## Impact

- New Go code in `cmd/agent-chat-session/` and `internal/`, which needs a maintainer merge.
- `integrations/shared/worker-core.js` and its six copies, the hooks that start a receiver, `agent_chat/mcp/stdio.py`, the release checks and CI.
- Until the removal, a change of the worker rules must change both programs in the same pull request.

## State

In progress: [tasks.md](tasks.md) says which parts are done. The branch `proto/go-session` is a reference and is not for merge.
