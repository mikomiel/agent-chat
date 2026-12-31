# Proposal

## Why

The client keeps its credentials in private files and checks their owner and mode. On macOS a file with mode 0600 can also have an access list that lets another user read it, and the mode does not show that. The client took such a file. The install on macOS was also not proved, and its guide needed a Homebrew package for one checksum.

## What Changes

- The Python client, the native worker and the config of each package refuse a private file or state directory with a macOS access list that allows access, or with a list that cannot be read. They also refuse one on a macOS volume that ignores ownership.
- `produce` has the same macOS check for its lease script and the directory of the script.
- The refusal of a private file has a fixed reason: the CLI prints it as `hint`, and the stdio mode writes one line on stderr.
- On macOS a package names its config file in the `join` frame. The worker checks it and answers `CONFIG_FILE_UNSAFE`.
- The checksum steps of the guides use the `shasum` of macOS. CI installs the wheel with `uv tool` and `pipx` on macOS and runs its commands.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `chat-clients`: the rule for private files on macOS.

## Non-goals

- No change for Windows. That is a later change.
- No access list reader in Node, and no check of the directories above, sockets or lock files.
- No change of a check or of a frame on Linux.

## Impact

`agent_chat/private_files.py` and its callers, `internal/local`, `internal/worker`, `integrations/shared` and its copies, CI, the guides. No new dependency. Refs #623.

## State

Source only. The access list tests with real entries run only in the CI job `macos`.
