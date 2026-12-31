# Proposal

## Why

Issue #623 decides the platforms of the client. Three facts block it:

- The hang-up watcher of the stdio modes registers stdout with an empty mask. Linux reports a hang-up anyway. The poll
  of macOS watches a descriptor only for an event of its mask, so a closed stdout goes unseen there.
- Windows has no `poll`, and its `select` takes only sockets. No stdio mode starts there.
- CI runs the client layers on Linux only.

## What Changes

- The watcher asks for `POLLHUP` on stdout, and goes on after an event that it does not handle.
- On native Windows the `--forward` mode starts with a plain blocking read of stdin. `--stdio` refuses with one message
  until a check for a private file exists there.
- CI runs the client tests on macOS and Windows.
- The documents name the supported systems: WSL 2 is the Windows route, and macOS needs Apple silicon.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-clients`: the hang-up rule names what each system sees; a new rule states what native Windows offers.

## Non-goals

- Native Windows support: the CLI, `--stdio`, the private-file checks and the integration packages stay unsupported.
- Intel Macs.
