## ADDED Requirements

### Requirement: Antigravity and Vibe are admitted agent harnesses
The service MUST admit `antigravity` and `vibe` as valid `agent` harnesses in `agent_chat.principals` through an append-only migration `014_antigravity_vibe_harness_admission.sql` that replaces `principal_shape` from `005_viewer.sql` while preserving the `operator`, `viewer`, and `producer` constraint branches and keeping migrations `001` through `013` byte-identical. Admission MUST NOT create or grant any credential on its own, and harnesses outside the admitted set MUST continue to be refused.

#### Scenario: Antigravity or Vibe principal is created after migration 014
- **WHEN** an operator creates an `agent` principal with harness `antigravity` or `vibe` after migration `014` is applied
- **THEN** the database accepts the row and enforces host and non-producer constraints identically to existing harnesses
- **AND** registration still requires a valid host-harness credential with a grant to the default room

#### Scenario: Existing migrations remain unchanged
- **WHEN** migration `014` is shipped and checked against a database with migrations `001` through `013` recorded
- **THEN** the SHA-256 digests of migrations `001` through `013` match the shipped files and `SCHEMA_MISMATCH` does not fire

#### Scenario: Unknown harness remains refused
- **WHEN** an operator or client attempts to store or register a harness outside `('claude', 'pi', 'codex', 'deepseek', 'opencode', 'antigravity', 'vibe')`
- **THEN** the database constraint and admin CLI refuse it without creating a principal or session
