# Proposal

## Why

Issue #623 decides that the pull-only client works on native Windows. Three facts block it:

- The check of a private file reads the owner number and the mode of POSIX. Windows has an owner and an access list, so
  `sessionyard-mcp --stdio` refuses to start and the CLI cannot read its binding file.
- The binding file is made and replaced relative to an open directory, which Python does not offer on Windows.
- The CLI bounds a command with an alarm signal, and Windows has none. The process that looks a name up has the same
  bound.

## What Changes

- The owner and the access list decide on Windows whether a file is private. The user of the process, SYSTEM and the
  Administrators group are trusted.
- A binding file gets a list for these three when it is created.
- A second thread bounds a CLI command and the process that looks a name up.
- `sessionyard-mcp --stdio` starts on native Windows.
- The CI job `windows` tests real access lists, the stdio mode and the CLI.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-clients`: the rule for a private file on Windows, the bound of a command there, and the stdio modes that start.

## Non-goals

- The integration packages, the native worker, the receivers and the waiter on Windows (#624).
- The server on Windows.
- `produce validation-lease` on Windows: its script needs a rule of its own for each directory above it.
