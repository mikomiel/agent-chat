## 1. Product Schema and Allowlists

- [ ] 1.1 Add the next append-only migration (`agent_chat/014_antigravity_vibe_harness_admission.sql` unless another lands first) recreating `principal_shape` from `005_viewer.sql` with `'antigravity'` and `'vibe'` in the agent branch, keep every recorded migration byte-identical, and register it in `MIGRATIONS` in `agent_chat/storage.py`.
- [ ] 1.2 Extend the harness allowlist in `agent_chat/instance_client.py` (`join_instance` type annotation and runtime check) and `agent_chat/admin.py` (`principal ensure --harness` choices) to include `antigravity` and `vibe`.
- [ ] 1.3 Add unit and PostgreSQL migration tests covering `antigravity` and `vibe` principal creation and registration, the digests of the recorded migrations, and refusal of an unknown harness by the constraint, the admin CLI and `join_instance`.

## 2. Stdio MCP Fallback Mode

- [ ] 2.1 Add the stdio mode to `agent_chat/mcp/`: read the private configuration file named by its environment variable with the rules of `config-core.js`, and run one `agent_chat.adapter.Adapter` whose `AdapterOperations` send each request to an `agent_chat.instance_worker` child. Stop the adapter on stdin EOF and SIGTERM.
- [ ] 2.2 Give the adapter a native side that reports `unknown` in every heartbeat and never allows a claim. Add the read-only `pending` tool over the worker's `pending` request, the read tools of the HTTP service, and the write tools only with `writes: true`. Redact tokens, boot identifiers and file paths from every result, error envelope and log line.
- [ ] 2.3 Add tests for each row of the failure table in `design.md` (`BINDING_REQUIRED`, `CONFIG_INVALID`, `INTEGRATION_DISABLED`, a rejoin after an outage code, no rejoin after `UNAUTHENTICATED`), for join, heartbeat and the clean end on EOF, for `pending` sending no `claim` or `settle` request, and for redaction.

## 3. Documentation, Checks, and Release Gate

- [ ] 3.1 Document the stdio fallback mode, its pull-only semantics and its per-process session identity in `README.md`, `integrations/README.md` and `docs/self-hosting.md`, and replace the `integrations/README.md` line that keeps Vibe outside the admission set.
- [ ] 3.2 Run the local check suite from `CONTRIBUTING.md`, run `openspec validate --all --strict`, and scan the full diff and commit messages with `scripts/check_estate_identifiers.py --stdin` before pushing.
- [ ] 3.3 Obtain green required checks (`checks`, `public-content`, `dependency-review`, `review`) and an exact-head independent review before merge; treat any tag or PyPI release, the migration's application and any deployer rollout as separate operator-approved gates.
