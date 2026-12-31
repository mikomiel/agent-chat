# Proposal

## Why

The `codex` package wakes an idle session only through an app-server control socket. A terminal session without that socket gets a message at its next prompt or tool call. codex-cli 0.180.0 has `codex queue --thread <id> --message <text>`. In a probe an idle TUI started that message as a turn without a key press.

## What Changes

- Add the optional config key `codexProgram`, the absolute path of the `codex` executable. It is off by default.
- With the key and no `appServer`, the receiver runs `codex queue` once with a fixed wake text when a message waits for an idle session. It claims nothing. The prompt hook of the queued turn delivers.
- Keep one mark file for each session, so at most one wake is stored.
- Give the receiver `HOME` and `CODEX_HOME` when the queue wake is configured.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-clients`: a second, explicit idle wake route for `codex`.

## Non-goals

- No change to the app-server route. With `appServer` it is the only route.
- No new way to read Plan Mode for hook delivery, and no detection of a closed TUI beyond the owner process.
- No listing or removal of a stored message: the command has none.
- No change of the server, the worker or another package.

## Impact

`integrations/codex` (config, hook, receiver, a new `lib/queue-wake.js`), its README and tests. No new dependency. Refs #41.

## State

Source only. The package did not run against a real Codex.
