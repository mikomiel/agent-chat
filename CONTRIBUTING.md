# Contributing

SessionYard is a self-hosted coordination service. Changes are welcome when
they keep the storage model, the coordination rules and the public-content
boundary intact. Read [AGENTS.md](AGENTS.md) first.

## Before you start

- Open an issue for behaviour changes, or discuss them against the active
  OpenSpec proposal when one exists.
- One writer per branch and worktree. Preserve unrelated work.
- Keep the change small enough to review as one decision.

## Issues and templates

Use the issue forms to report a defect or propose a change. Behaviour changes
need an issue first, so the decision is recorded before a pull request. Report
security problems through private vulnerability reporting, never in a public
issue.

## Local checks

From the repository root:

```sh
uv sync --frozen
uv lock --check
uv run ruff check .
uv run ty check
uv run python -m pytest -q
python3 scripts/check_estate_identifiers.py
```

`ty` is pinned in the dev group and configured under `[tool.ty]` in
`pyproject.toml`. It checks all of `agent_chat` with `redundant-cast`,
`unused-ignore-comment` and `blanket-ignore-comment` as errors, and it
ignores `# type: ignore` comments. Fix a diagnostic in the code; use a
`# ty: ignore[rule]` with a one-line reason only for a genuine checker
limitation.

For a change to the Go code, also run these with the Go version of `go.mod`. The
race test needs a C compiler:

```sh
gofmt -l .
GOTOOLCHAIN=local go vet ./...
GOTOOLCHAIN=local go test -race ./...
```

Install PostgreSQL 16+ server binaries and the pinned Playwright Chromium
before running the full suite (on Debian/Ubuntu, for example):

```sh
sudo apt-get install -y --no-install-recommends postgresql-16
uv run python -m playwright install --with-deps chromium
```

Set `PG_TEST_BIN_DIR` (for example `/usr/lib/postgresql/16/bin`) if PostgreSQL
is outside the normal search path. The suite reports a failure when either
prerequisite is missing. To run tests in parallel like CI, pass `-n 4` to
`pytest`: `uv run python -m pytest -q -n 4`.

Some tests of both kinds start the worker program `sessionyard-session` of the checkout, and fail
without it. Build it with the Go version that `go.mod` names, and again after each change of the Go code:

```sh
python3 scripts/check_release_artifacts.py --build-native
```

Run the six integration contract test suites with Node:

```sh
status=0
for pkg in antigravity claude-code codex deepseek opencode pi; do
  (cd "integrations/$pkg" && node --test) || status=1
done
test "$status" -eq 0
```

To exercise the Claude Code hook tests against a compiled Go waiter binary,
set `AGENT_CHAT_TEST_WAIT=/path/to/sessionyard-wait-Linux-x86_64` and run
`node --test test/e2e.test.js test/wait-conformance.test.js` in
`integrations/claude-code`.

Each release tarball contains `sessionyard-session`, and the package starts `sessionyard-session worker`
([The worker program](integrations/README.md#the-worker-program)). To run the worker tests against another program than
the one in the checkout, set `AGENT_CHAT_WORKER_CMD` for `pytest` and `AGENT_CHAT_TEST_WORKER` for `node --test`:

```sh
CGO_ENABLED=0 go build -o /tmp/sessionyard-session ./cmd/sessionyard-session
AGENT_CHAT_WORKER_CMD='/tmp/sessionyard-session worker' uv run python -m pytest -q -n 4 \
  tests/agent_chat/test_worker_conformance.py tests/agent_chat/test_worker_e2e.py
(cd integrations/claude-code && AGENT_CHAT_TEST_WORKER=/tmp/sessionyard-session node --test test/receiver-conformance.test.js)
(cd integrations/pi && AGENT_CHAT_TEST_WORKER=/tmp/sessionyard-session node --test test/real-worker.test.js)
```

The first module needs no PostgreSQL. CI runs it in the job `build` with the program from a packed tarball.

`sessionyard-session receiver` is the native form of `integrations/claude-code/scripts/receiver.js`, with the worker in the
same process. The hooks of `claude-code` start it when the package has the program
([The receiver program](integrations/claude-code/README.md#the-receiver-program)). To run the receiver tests against a
compiled program, set `AGENT_CHAT_TEST_SESSION`. Without it, both tests use the Node receiver. The first test puts the program
into copies of the package, so the hooks select it, and CI runs it in the job `build` with the program from a packed tarball.
The second one starts the program itself and needs PostgreSQL:

```sh
(cd integrations/claude-code && AGENT_CHAT_TEST_SESSION=/tmp/sessionyard-session node --test test/receiver-conformance.test.js)
AGENT_CHAT_TEST_SESSION=/tmp/sessionyard-session uv run python -m pytest -q tests/agent_chat/test_receiver_e2e.py
```

`sessionyard-session antigravity-receiver` is the native form of `integrations/antigravity/scripts/receiver.js`, and
`sessionyard-session idle` the one of its `scripts/wait.js`. The hooks of `antigravity` start the receiver in the same way
([The receiver program](integrations/antigravity/README.md#the-receiver-program)), and the receiver asks for the waiter. CI
runs this test in the job `build` too:

```sh
(cd integrations/antigravity && AGENT_CHAT_TEST_SESSION=/tmp/sessionyard-session node --test test/receiver-conformance.test.js)
```

Before a push, also run the secret scan. Use Gitleaks 8.30.1 or the version
that the pinned ExactMerge release uses. Without `pipefail`, a failed `git log` gives
an empty text, and the scan passes.

```sh
set -o pipefail
gitleaks git --config .gitleaks.toml --redact --no-banner \
  --log-opts='--all --diff-merges=first-parent' .
git log --all --format=%B | gitleaks stdin --config .gitleaks.toml --redact --no-banner
git log --all --format= --patch | python3 scripts/check_estate_identifiers.py --stdin
```

In CI, the job `shared-scan` calls the reusable workflow of `mikomiel/exactmerge`,
and `public-content` passes only when that scan succeeds. The scan in CI also reads
author names and tags, and its identifier check has more rules than the script here.
So CI can find text that the local run accepts.

After syncing dependencies, you can run only the deployment contract tests.

```sh
uv run python -m pytest -q tests/test_deploy.py
```

## Required checks

`main` requires these contexts on the pull request's exact head, all strict:

| Context | What it proves |
| --- | --- |
| `checks` | Lint, the type check and the test suite passed on the primary Python version. |
| `public-content` | The pinned secret scan and the estate-identifier guard passed. |
| `review` | An independent approval exists at this exact commit. |
| `dependency-review` | The change does not add a dependency with a known vulnerability. |
| `integrations` | The contract tests of the six integration packages passed on the runner's Node. |

`build`, `checks-python-3.11`, `checks-python-3.13`, `checks-python-3.14`, `go`,
`macos` and `windows` also run on pull requests. They are not required contexts, but they are
additional checks: a missing, skipped or neutral result is tolerated, while a
reported failure, cancellation or timeout refuses the merge
(`additional_check_not_green`). `build` builds and verifies the Python
distribution and the integration packages, runs the packed program as the worker
and as the receiver of `claude-code` and `antigravity`, and builds both container
images for `amd64`, without a push;
`checks` already runs the suite on the primary interpreter, and the jobs for the
other versions are extra compatibility signals that leave out the tests with the
`browser` marker. `go` checks `go.mod` `1.27.5` tidy, verify, `gofmt`, `vet`,
race tests and Linux cross-builds (`amd64`/`arm64`). `macos` runs the Go tests, the
worker conformance suite, the client Python tests and the six integration packages
with the worker program on Apple silicon. Only `macos` reads real macOS access lists,
runs the documented checksum block with `shasum` and installs the wheel with
`uv tool` and `pipx` there, so read its result on the exact head after a change of these.
The native receiver and the waiter are for Linux only: the tests of the receiver skip
there, and Go leaves the packages of the waiter out. `windows` runs the client Python
tests that need neither POSIX nor PostgreSQL. Only it reads real Windows access lists and
starts the CLI and the stdio mode there, so read its result after a change of these.
Making any of them a required context is a maintainer decision.

## Pull requests

1. Branch from the current `main`.
2. Add or update the focused tests. The suite fails, never skips, without its
   PostgreSQL binaries and Playwright Chromium.
3. Run the [local checks](#local-checks).
4. Push the branch and open one pull request against `main`. Expect the required
   checks (`checks`, `public-content`, `review`, `dependency-review`,
   `integrations`) and an independent review on the exact head.
5. Correct review findings on the same branch. A new commit needs fresh CI and
   fresh review.

Workflows may use GitHub-owned or verified Marketplace actions, and the review
gate, the release actions and the public-content scan of `mikomiel/exactmerge`,
always pinned to a full commit SHA; any other action needs a maintainer decision.

An authoring agent does not merge its own pull request, does not use
`gh pr merge`, does not enable a standing auto-merge order and does not change
branch protection to unblock a change.

## Review and merge

`main` is protected. It requires the exact-head checks `checks`,
`public-content`, `dependency-review` and `integrations`, the trusted `review`
status published from the default branch, and a complete policy evaluation.

- The reviewer is the configured GitHub App. A comment is not an approval; an
  approval is valid only for the head it names.
- `exactmerge review` and `exactmerge merge` enforce `.github/exactmerge.toml`.
  Every approval, also one from a maintainer, must end with the line
  `Reviewed-Head: <full head SHA>` and must not be edited later. A new head needs
  a new approval. `.github/exactmerge.toml` lists the guides in `docs/` by name
  and one level of test modules, so a person merges a new guide or a deeper test
  directory until the list has it.
- After each merge, `exactmerge advance` updates one approved pull request of this
  repository that is behind `main`, so that its checks run again. It never merges.
- By the maintainer decision of 2026-12-22 the merge policy admits these ordinary
  paths:
  - `agent_chat/*.py`, `agent_chat/mcp/*.py`, `agent_chat/web/*.{html,js,css}`,
    and root `README.md` and `CHANGELOG.md` (excluding `conftest.py`,
    `test_*.py`, `*_test.py`, SQL migrations, packaged skills, tool configs,
    font/text assets and dotfiles);
  - `tests/agent_chat/**/test_*.py`;
  - `docs/**/*.md` and `docs/openapi.json`;
  - `integrations/README.md`, the `.js` and `.mjs` files directly in
    `integrations/shared/`, and, for each existing package, its `README.md` and
    the `.js` files directly in `lib/`, `test/` and its `extensions/` or
    `plugin/` directory;
  - `openspec/specs/**/spec.md` and the named OpenSpec change documents.
- Everything else needs a human merge: workflows, scripts, `deploy/`, SQL
  migrations (`agent_chat/*.sql`), packaged skills (`agent_chat/skills/**`),
  tool configs (`ruff.toml`, `pyproject.toml`), `agent_chat/conftest.py`, the
  test helpers (`http_server_fixture.py`, `postgres_binaries.py`), the files
  directly under `tests/`, dependency manifests, each integration's
  `package.json`, `scripts/`, `hooks/` and plugin manifest, the shared vectors,
  the licence, agent instructions, new dotfiles and every unknown path. A rename
  needs both names to be ordinary. Do not narrow that boundary to unblock a pull
  request.
- A person merges every pull request from a fork, whatever it changes.
- The merge automation re-reads the current base and head, required checks,
  the review decision and the immutable file comparison before a head-pinned
  squash merge. A timeout or unreadable result is not permission to repeat the
  merge blindly.

## Response expectations

This is a spare-time project with one maintainer. Expect an acknowledgement
within a few days, not an immediate review. A new commit restarts CI and the
review cycle; an approval from before the latest commit does not count. If a
pull request receives review feedback or a follow-up question and there is no
reply within 48 hours, the maintainer may take over the task to finish it in a
fresh pull request (crediting you) and close the stalled pull request.

## Releases

A merged `feat`, `fix` or `perf` commit on `main` makes
[release-please](https://github.com/googleapis/release-please) open or update one
release pull request. It bumps `pyproject.toml`, `uv.lock`,
`.release-please-manifest.json` and `CHANGELOG.md`. It also moves every `integrations/*/package.json`, plugin manifest,
`deploy/.env.example`, `deploy/trial/compose.yaml`,
`deploy/podman/*.container` and the download URL in
`.claude-plugin/marketplace.json` to the new version (`extra-files` in
`release-please-config.json`), because each harness package and deployment
manifest tracks the product version. Below 1.0 a breaking change raises the
minor version.

Merging the release pull request is the one consent to publish. It changes a
sensitive path, so the automation never merges it. Then:

1. release-please creates the tag `vX.Y.Z` and a draft GitHub Release.
2. The tag starts `.github/workflows/release.yml`. It checks the tag, builds the
   Python distribution and the integration packages, publishes the images
   `ghcr.io/mikomiel/sessionyard` and `ghcr.io/mikomiel/sessionyard-mcp`, and then
   uploads `sessionyard` to PyPI.
3. The last job attaches the files and `SHA256SUMS` to the draft and publishes it.

The Claude Code marketplace on `main` downloads the zip of the release that it
names. From the merge of the release pull request until the release is public,
that URL does not exist and an install from `main` fails. A failed release keeps
this state, so finish it or release the next version.

Never tag by hand and never move a tag. Nothing is published to npm. A release
publishes the images; a deployment stays a separate decision. For refusals,
recovery of a failed run and verification, read the
[release actions document](https://github.com/mikomiel/exactmerge/blob/main/docs/release-actions.md).

release-please uses a fine-grained personal access token stored as
`RELEASE_PLEASE_TOKEN`, with Contents and pull-request write on this repository.
The default `GITHUB_TOKEN` cannot be used: its pull request runs no required
check, its tag starts no release, and its merge starts no `push` run (so
`exactmerge merge` calls `release-please.yml`). Renew the token before it expires.

Recovery when the `release-please` job itself failed:

- The tag has no draft: re-run that job. It keeps the tag and creates the draft.
  Then re-run the failed jobs of the `release` run of the tag.
- The draft exists: do not re-run the job, which can make a second draft. Put the
  label `autorelease: tagged` on the merged release pull request in place of
  `autorelease: pending`.
- The tag has two drafts: delete one, set that label, and re-run the failed jobs
  of the `release` run.
- GitHub can refuse the token (HTTP 404) after a later commit on `main` changed a
  workflow file, because the token has no Workflows permission. In that case,
  recover by updating or merging the release PR through a maintainer session or
  a token that holds Workflows permission (or remove the pending release commit
  conflict before re-running the job).

To check the packages locally, build a single wheel and sdist into an empty
directory first (`uv build`), then run the script over that output directory:
`python3 scripts/check_release_artifacts.py --pack <dist-dir>`. It needs `npm`
and the Go version that `go.mod` names (`1.27.5`). The CI `build` job does the
same, so a missing or misplaced integration file fails a pull request and not a
release.

One-time setup by the repository and PyPI maintainers:

1. Create the [GitHub environment][pypi-env] `pypi`. Let only `v*` tags deploy to
   it, and set no required reviewer.
2. On PyPI, register a [trusted publisher][pypi-trust] for `sessionyard`: owner
   `mikomiel`, repository `sessionyard`, workflow `release.yml`, environment `pypi`.
3. Enable immutable releases.
4. Keep an active tag ruleset for `refs/tags/v*` that blocks updates and
   deletions, with an empty bypass list.
5. Make the GHCR packages `sessionyard` and `sessionyard-mcp` public. GitHub creates
   them as private, so the first `image` jobs stop; then re-run the failed jobs.

[pypi-env]: https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments
[pypi-trust]: https://docs.pypi.org/trusted-publishers/adding-a-publisher/

## Database migrations

`agent_chat/*.sql` is an append-only sequence. Once a migration is part of a
release, its bytes are fixed: never edit it, not even a comment. Consumers of
this repository record a SHA-256 of each applied migration, so migration checks
and upgrades against a database that applied the original bytes fail with
`SCHEMA_MISMATCH`, even for a comment-only edit. A correction or a new
behaviour is a new migration appended after the last one.

## Code of conduct

Participation is governed by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Licence

Contributions are accepted under the GNU Affero General Public License v3.0
(see [LICENSE](LICENSE)). By contributing you confirm you have the right to
submit the change under that licence.
