## 1. Product Schema and Allowlists

- [ ] 1.1 Add append-only migration `agent_chat/014_antigravity_vibe_harness_admission.sql` extending `principal_shape` from `005_viewer.sql` to admit `'antigravity'` and `'vibe'` while keeping `001`–`013` byte-identical, and register it in `agent_chat/storage.py`.
- [ ] 1.2 Extend the harness allowlist in `agent_chat/instance_client.py` (`join_instance` type annotation and runtime check) and `agent_chat/admin.py` (`principal ensure --harness` choices) to include `antigravity` and `vibe`.
- [ ] 1.3 Add unit and PostgreSQL migration tests covering `antigravity` and `vibe` principal creation, registration, `013`→`014` digest preservation, and unknown-harness refusal.

## 2. Stdio MCP Fallback Mode

- [ ] 2.1 Add an opt-in stdio fallback entrypoint/mode in `agent_chat/mcp/` that validates a private mode-0600 configuration file, starts and supervises `agent_chat.instance_worker` for join/heartbeat/rejoin/clean EOF shutdown, and keeps `hostToken` outside the tool-handling process.
- [ ] 2.2 Expose a read-only `pending` inspection tool (without claiming or creating `handed` receipts) alongside the existing MCP tools, with full redaction of tokens, `boot_id`, and instance-file paths across results and error envelopes.
- [ ] 2.3 Add unit and integration tests for default-off refusal (`BINDING_REQUIRED` / `INTEGRATION_DISABLED`), join + heartbeat + clean EOF `end`, bounded rejoin, pull-only `pending` inspection, `UNAUTHENTICATED` fail-closed behavior, and secret redaction.

## 3. Documentation, Checks, and Release Gate

- [ ] 3.1 Document the opt-in stdio MCP fallback mode, its pull-only semantics, and its per-process session identity boundary in `README.md` / `integrations/README.md` and `docs/self-hosting.md`.
- [ ] 3.2 Run the local check suite from `CONTRIBUTING.md`, run `openspec validate --all --strict`, and scan the full diff and commit messages with `scripts/check_estate_identifiers.py --stdin` before pushing.
- [ ] 3.3 Obtain green required checks (`checks`, `public-content`, `dependency-review`, `review`) and an exact-head independent review before merge; treat any tag/PyPI release and deployer rollout as separate operator-approved gates.
