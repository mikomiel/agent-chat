## 1. Product Schema and Allowlists

- [x] 1.1 Add the next append-only migration (`agent_chat/014_antigravity_vibe_harness_admission.sql` unless another lands first) recreating `principal_shape` from `005_viewer.sql` with `'antigravity'` and `'vibe'` in the agent branch, keep every recorded migration byte-identical, and register it in `MIGRATIONS` in `agent_chat/storage.py`.
- [x] 1.2 Extend the harness allowlist in `agent_chat/instance_client.py` (`join_instance` type annotation and runtime check) and `agent_chat/admin.py` (`principal ensure --harness` choices) to include `antigravity` and `vibe`, and the harness list for agent principals in `docs/self-hosting.md`.
- [x] 1.3 Add unit and PostgreSQL migration tests covering `antigravity` and `vibe` principal creation and registration, the digests of the recorded migrations, and refusal of an unknown harness by the constraint, the admin CLI and `join_instance`.

## 2. Stdio MCP Fallback Mode

- [x] 2.1 Add the `AdapterConfig` option that turns the delivery poll off, on by default, with tests that the default is unchanged and that with it off the adapter sends no `pending`, `claim` or `settle` request.
- [x] 2.2 Add the stdio mode to `agent_chat/mcp/`: read the configuration file named by its environment variable with the opening rules of `config-core.js` and the fallback's own keys from `design.md`, and run one `agent_chat.adapter.Adapter` with the poll off, a native side that reports `unknown`, and `AdapterOperations` that send each request to an `agent_chat.instance_worker` child, wait for the old child before a rejoin, and raise `ChatError` for a heartbeat answered `{"refused": code}` once the lease of the last confirmed one can have ended. Stop the adapter on stdin EOF and SIGTERM.
- [x] 2.3 Serve the read tools of the HTTP service, and the write tools only with `writes: true`. Redact tokens, boot identifiers and file paths from every result, error envelope and log line.
- [x] 2.4 Add tests for each row of the failure table in `design.md` (`BINDING_REQUIRED`, `CONFIG_INVALID`, `INTEGRATION_DISABLED`, a rejoin after an outage code, no rejoin after `UNAUTHENTICATED`), for a tool call before the first join (`NOT_JOINED`), for a rejoin after heartbeats that the worker answers `refused` for longer than the lease, for join, heartbeat and the clean end on EOF, for a pull through `status` and `history` against a service with delivery off, and for redaction.

## 3. Documentation, Checks, and Release Gate

- [x] 3.1 Document the stdio fallback mode, its pull-only semantics and its per-process session identity in `README.md`, `integrations/README.md` and `docs/self-hosting.md`, and replace the `integrations/README.md` line that keeps Vibe outside the admission set.
- [x] 3.2 Run the local check suite from `CONTRIBUTING.md`, run `openspec validate add-mcp-fallback-and-harness-admission --strict` (`--all --strict` already fails on `main` for long requirements in `specs/chat-clients` and `specs/chat-service`; leave those to their own change), and scan the full diff and commit messages with `scripts/check_estate_identifiers.py --stdin` before pushing.
- [x] 3.3 Obtain green required checks (`checks`, `integrations`, `public-content`, `dependency-review`, `review`) and an exact-head independent review before merge; treat any tag or PyPI release, the migration's application and any deployer rollout as separate operator-approved gates.

## Closure evidence

- PR #326 added migration 014 and the two harness names. The independent
  approval was on `b2deeb67481f9dcd56bea272245fac2c0c889f4b`. Its required
  checks passed and it merged as `2f3cf3f4adb88526db299422b1ce31917e7bcd6a`.
- PR #335 added the stdio mode. The independent approval was on
  `52f171721494a659a1e74dc46939190cc0de89bb`. Its required checks passed and it
  merged as `f5af59ee222f41e350bb451cde0f954c4e9ae747`.
- Task 3.2: before the merges, the complete suite is proven by the CI check `checks`,
  and the secret scan of the diffs and commit messages and the identifier scan of
  the diffs by `public-content`, on those heads. No complete local run and no
  identifier scan of the original commit messages is recorded. At the archive, the
  test suite, the lock check, `ruff check`, `ty check`, the strict validation of
  this change and the identifier scan of both merge commits passed on `3070f7a`.
  The pinned secret scan was not run locally; `public-content` ran it on both
  heads.
- Release 0.12.0 contains both commits. It was published on 2026-12-23. The
  state in `proposal.md` and `design.md` is the state before that release.
- No run of the stdio mode by an Antigravity or Vibe client is recorded, and no
  task claims one. This evidence describes the product source.
