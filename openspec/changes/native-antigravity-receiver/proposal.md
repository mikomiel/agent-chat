# Proposal

## Why

Each `antigravity` conversation runs one Node receiver and one worker. In real use they took about 23 MiB (PSS and swap), of which the Node receiver took about 15. The native receiver of Claude Code takes about 7 MiB for both (issue #350). An idle session adds a Node waiter, which these numbers do not include.

The change `native-session-process` built the program `sessionyard-session` and left this receiver to its own change. Issue #531 decided that the idle waiter becomes a mode of the same program.

## What Changes

- `sessionyard-session antigravity-receiver` does what the Node receiver of `antigravity` does, with the worker in the same process.
- `sessionyard-session idle` replaces `scripts/wait.js` in the terminal sandbox. The receiver puts a copy of the program into its private temp directory and asks the model to run the copy.
- The turn hook selects the native receiver by the probe that `claude-code` uses. The Node receiver and its waiter stay as the fallback and for macOS.
- A live check in the sandbox runs before the code of the idle mode.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-clients`: the native receiver of `antigravity`, its selection and its idle waiter.

## Non-goals

- No change of the server, the database, the worker protocol or the waiter protocol.
- No change of when a waiter is asked for, or of its 1-second retry.
- No native hooks: `antigravity` still needs Node.
- No native receiver for macOS, and no removal of the Node receiver or `scripts/wait.js`.
- No process that serves several conversations, also with the shared Antigravity server.
- No Codex receiver.

## Impact

- Go code in `cmd/sessionyard-session/`, `internal/receiver` and `internal/local`, which needs a maintainer merge.
- `integrations/antigravity`: `lib/hook.js`, `lib/wake.js`, `README.md` and tests. Shared test helpers in `integrations/shared/`. CI.
- Issues #350 and #531.

## State

Pull request 3 adds the last code: the turn hook selects the native receiver. The live check passed on 2026-12-31. The measurement in real use follows a release. [tasks.md](tasks.md) has the split.
