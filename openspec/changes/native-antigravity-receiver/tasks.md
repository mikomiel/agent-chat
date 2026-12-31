# Tasks

Three pull requests. Line counts are estimates of changed lines without rendered or moved text.

## 1. Pull request 1: black-box suite (tests only, about 400 to 600 lines)

- [ ] 1.1 Move the package-independent helpers of the Claude Code receiver suite to `integrations/shared/`.
- [ ] 1.2 Add `integrations/antigravity/test/receiver-conformance.test.js`. It passes on the Node receiver.

## 2. Live check (before the code of pull request 2)

- [ ] 2.1 Run the live check of `design.md` and record each result here. Not run.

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

**Stop point 2.** Stop when the result stays far above a native Claude Code session.

## 5. Closure

- [ ] 5.1 Each pull request has an exact-head review and green required checks before merge. A release and each operator deployment are separate approvals.
- [ ] 5.2 Close #531 with its part of #350, and archive the change.
