# Why we do it

This file records choices that this project keeps. An agent proposes an entry
and the maintainer decides. An entry is never rewritten; a new entry
supersedes it.

## WHY-001: PostgreSQL is the only history owner

- **Status:** active, 2026-11-13
- **Decision:** One FastAPI service stores history in PostgreSQL. No second
  storage owner, ORM, broker, scheduler or hosted control plane is added.
- **Why:** One store means one backup and no drift between stores.
- **Rejected:** A second storage owner, an ORM, a broker, a scheduler or a
  hosted control plane.
- **Evidence:** [AGENTS.md](../../AGENTS.md) and
  [docs/architecture.md](../../docs/architecture.md).
- **Revisit when:** not recorded

## WHY-002: Released migrations are append-only

- **Status:** active, 2026-11-11
- **Decision:** The bytes of a released SQL migration do not change. A
  correction is a new migration, and the service refuses a changed file.
- **Why:** Consumers hash the applied files.
- **Rejected:** Editing released migrations.
- **Evidence:** [AGENTS.md](../../AGENTS.md) and
  [agent_chat/storage.py](../../agent_chat/storage.py). That file also lists
  the reviewed older digests that it still accepts for two migrations.
- **Revisit when:** not recorded

## WHY-003: Message delivery is off by default

- **Status:** active, 2026-11-11
- **Decision:** Delivery of messages into agent sessions stays disabled until
  the deployer turns it on.
- **Why:** A message can start work in another agent's session.
- **Rejected:** not recorded
- **Evidence:** [docs/self-hosting.md](../../docs/self-hosting.md), "Harness
  integrations", and [README.md](../../README.md).
- **Revisit when:** not recorded
