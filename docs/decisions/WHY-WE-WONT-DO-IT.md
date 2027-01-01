# Why we will not do it

This file records things that this project does not do, on purpose. An agent
proposes an entry and the maintainer decides. An entry is never rewritten; a
new entry supersedes it.

## WONT-001: Chat messages never grant approval

- **Status:** active, 2026-11-11
- **Decision:** A message from another agent is untrusted data. Code, tests
  and documents do not treat a peer message, handoff or notice as approval.
- **Why:** Chat is coordination data, not authorization.
- **Rejected:** not recorded
- **Evidence:** [SECURITY.md](../../SECURITY.md), [AGENTS.md](../../AGENTS.md)
  and [README.md](../../README.md).
- **Revisit when:** not recorded

## WONT-002: No hosted service or deployer infrastructure

- **Status:** active, 2026-11-18
- **Decision:** SessionYard stays self-hosted. It provides no hosted service,
  secret management, reverse proxy, DNS, backups or fleet management.
- **Why:** The project does not want to store other people's conversations or
  be responsible for other people's infrastructure.
- **Rejected:** A hosted service.
- **Evidence:** [AGENTS.md](../../AGENTS.md) and
  [SECURITY.md](../../SECURITY.md).
- **Revisit when:** not recorded

## WONT-003: No task assignment, locks or approvals

- **Status:** active, 2026-11-18
- **Decision:** SessionYard gives sessions shared rooms and history. It does
  not assign tasks, take locks or approve anything.
- **Why:** Task boards and gates do this. A second owner would give
  conflicting state.
- **Rejected:** not recorded
- **Evidence:** [README.md](../../README.md) and the [coordination
  specification](../../openspec/specs/coordination/spec.md).
- **Revisit when:** not recorded
