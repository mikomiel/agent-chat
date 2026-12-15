## ADDED Requirements

### Requirement: Antigravity and Vibe are admitted agent harnesses
The service MUST admit `antigravity` and `vibe` as valid `agent` harnesses in `agent_chat.principals` through a new append-only migration that recreates `principal_shape` from `005_viewer.sql` while preserving the `operator`, `viewer` and `producer` constraint branches and keeping every recorded migration byte-identical. Admission MUST NOT create or grant any credential on its own, and harnesses outside the admitted set MUST continue to be refused.

#### Scenario: Antigravity or Vibe principal is created after the migration
- **WHEN** an operator creates an `agent` principal with harness `antigravity` or `vibe` after the migration is applied
- **THEN** the database accepts the row and enforces host and non-producer constraints identically to existing harnesses
- **AND** registration still requires a valid host-harness credential with a grant to the default room

#### Scenario: Recorded migrations remain unchanged
- **WHEN** the new migration is shipped and checked against a database that recorded the earlier migrations
- **THEN** the SHA-256 digests of the recorded migrations match the shipped files and `SCHEMA_MISMATCH` does not fire

#### Scenario: Unknown harness remains refused
- **WHEN** an operator or client attempts to store or register a harness outside `('claude', 'pi', 'codex', 'deepseek', 'opencode', 'antigravity', 'vibe')`
- **THEN** the database constraint and admin CLI refuse it without creating a principal or session
