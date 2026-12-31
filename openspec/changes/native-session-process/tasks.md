# Tasks

Each checkbox is one pull request. Each one needs green required checks and an independent review of its exact head. A release, a publication and a deployment are separate approvals.

## 1. Preparation (in parallel)

- [x] 1.1 Merge this change.
- [x] 1.2 Compare whole frames, request bodies and headers in the worker conformance suite.
- [x] 1.3 Add conformance cases for signals, stalled receipts, a repeated claim after the end of stdin, settle faults, deadlines and unsafe or stale records.
- [x] 1.4 Add a black-box suite for the Claude Code receiver that passes with the Node receiver. Its server refuses a second live boot identifier. Include a killed receiver and a missing socket path with a live owner.
- [x] 1.5 Run the stdio mode without a worker process, and update its requirements. Test a 10-second server outage, stdin closed during a stalled heartbeat, and SIGKILL.

## 2. Track A: native worker in every package

- [x] 2.1 Add the value rules and the binding records in Go.
- [x] 2.2 Add the redaction of reflected credentials in Go.
- [x] 2.3 Add the HTTP client in Go, with one connection for each request.
- [x] 2.4 Add `sessionyard-session worker`. Run the conformance suite against it in CI, also for a change of the suite or of the shared Python rules.

**Stop point 1.** Stop when parity needs behaviour that the Python worker does not have.

- [x] 2.5 Build the program into the tarballs of all six packages, for Linux amd64 and arm64, and check it in the release checks.
- [x] 2.6 Start the native worker in every package, with the Python worker as the fallback. Pass `AGENT_CHAT_NATIVE_WORKER` through the hooks that start a receiver.
- [x] 2.7 Test the worker on a macOS runner and package it for macOS.
- [x] 2.8 Prove an `archive` install, then move the marketplace entry to it.
- [x] 2.9 Add one build command that puts the program into a package of a checkout, test it in CI, and name it in each package README that documents a start from a checkout.

**Gate.** Publish one full release with the native worker as the default in all packages. Check each condition of Decision 8 in `design.md`.

- [x] 2.10 Move the tests of `instance_client.py` and `client.py` out of the worker test files.
- [x] 2.11 Remove the Python fallback from the packages.
- [x] 2.12 Remove `agent_chat.instance_worker`, its tests, the signal deferral in `client.py` that only it uses, and the text that names it. Name the last version with the Python worker in the release note.

## 3. Track B: native receiver for Claude Code

- [x] 3.1 Share the private config and the clock of `sessionyard-wait`.
- [x] 3.2 Serve the session socket in Go, with the locks of `ipc-core.js`.
- [x] 3.3 Render the notices in Go, on the shared vectors.
- [x] 3.4 Add the lifecycle: join, rejoin limits, Plan Mode, title, owner watch, setup change and idle release. List each JavaScript test with its Go test or the reason why it has none. The list is in `receiver-tests.md`.
- [x] 3.5 Add delivery and wake, with mute, retries and a suspended host.
- [x] 3.6 Add the sender receipts.
- [x] 3.7 Add the worker in the process, the pointer, the takeover, the signals and the operation limit. Needs 2.4.
- [x] 3.8 Select the native receiver in the hook, with `AGENT_CHAT_NATIVE_RECEIVER=0` for Node. The black-box suite passes through the hook with both. Its case for the operation limit needs a way to block one file system call of the native process, because a stop signal also stops the timer. Needs 2.5.
- [x] 3.9 Record a measurement in real use. Issue #350 has it: about 7 MiB for a Claude Code session with 0.23.0, about 27 MiB with 0.20.1.

**Stop point 2.** Stop when the measured saving is far below the prototype, which was about 17 MiB for the receiver and the worker of an idle Claude Code session.

The native receiver of Antigravity follows in its own change. The Codex receiver starts only after a measurement and a separate decision.

## 4. Closure

- [ ] 4.1 Compare the delta with the main specification, and archive this change.
