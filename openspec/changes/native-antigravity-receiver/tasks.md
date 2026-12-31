# Tasks

Three pull requests. Line counts are estimates of changed lines without rendered or moved text.

## 1. Pull request 1: black-box suite (tests only, about 400 to 600 lines)

- [ ] 1.1 Move the package-independent helpers of the Claude Code receiver suite to `integrations/shared/`.
- [ ] 1.2 Add `integrations/antigravity/test/receiver-conformance.test.js`. It passes on the Node receiver.

## 2. Live check (before the code of pull request 2)

- [x] 2.1 Run the live check of `design.md` and record each result here. Run on 2026-12-31 with Antigravity CLI 1.6.7 on Linux x86_64 (WSL 2), in a standalone session with the terminal sandbox on. The program was a throwaway static Go build with only `probe` and `idle`, and the listener had the behaviour of the one in `design.md`.
  - PASS: no approval prompt for either call. `probe` exited 0 with its text.
  - PASS: the waiter outlived the turn. After the wake word it printed its text and exited 0, and Antigravity started a turn.
  - PASS: no waiter was left after `/exit`, and none after a closed terminal.
  - Seen: a sandboxed command can write to the temp directory, and the copy is writable for it. So the rule that nothing outside the sandbox runs the copy is needed.
  - Seen: `TMPDIR` is not set in the sandbox, so the command needs its absolute paths.
  - Measured (PSS, no swap): the Go waiter about 3.2 MiB, the Node waiter about 9.6 MiB, and the sandbox process of Antigravity around each waiter about 71 MiB.
  - NOT RUN: a session on a shared Antigravity server.

**Stop point 0.** Stop the idle mode when the check fails.

## 3. Pull request 2: Go (about 700 to 900 lines and 400 to 600 lines of tests; a person merges)

- [ ] 3.1 Add the package profile, the `turn` and `stop` operations, the latch record and the parity test.
- [ ] 3.2 Add the wake directory, the copy, the `idle` command and the Node waiter fallback. A test shows that neither the receiver nor the hook starts a replaced copy.
- [ ] 3.3 The suite passes against the native receiver that the test starts itself, and CI runs it. No package selects it.

**Stop point 1.** Stop when parity needs behaviour that the Node receiver does not have.

## 4. Pull request 3: switch (about 150 to 250 lines and the specification)

- [ ] 4.1 Select the native receiver in `lib/hook.js`, and let `lib/wake.js` clean the directory with the program in it. The suite passes through the hook with both receivers.
- [ ] 4.2 Update the package README and write the requirements into `openspec/specs/chat-clients/spec.md`.
- [ ] 4.3 After a release, record PSS and swap of the receiver and of one idle waiter in real use.

**Stop point 2.** Stop when the receiver stays far above a native Claude Code session. The sandbox process of Antigravity does not count.

## 5. Closure

- [ ] 5.1 Each pull request has an exact-head review and green required checks before merge. A release and each operator deployment are separate approvals.
- [ ] 5.2 Close #531 with its part of #350, and archive the change.
