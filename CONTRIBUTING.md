# Contributing

agent-chat is a self-hosted coordination service. Changes are welcome when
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

Install PostgreSQL server binaries and the pinned Playwright Chromium before
running the suite. Set `PG_TEST_BIN_DIR` if PostgreSQL is outside the normal
search path. The suite reports a failure when either prerequisite is missing.
Run the pinned secret scan in the `public-content` job on the intended commit
range before pushing.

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
| `integrations` | The contract tests of the five integration packages passed on the runner's Node. |

`build` and `checks-python-3.11` also run on pull requests. They are not
required contexts, but they are additional checks: a missing, skipped or neutral
result is tolerated, while a reported failure, cancellation or timeout refuses
the merge (`additional_check_not_green`). `build` builds and verifies the Python
distribution, not a container image; `checks` already runs the suite on the
primary interpreter, and the second-version job is an extra compatibility
signal that leaves out the tests with the `browser` marker. Making either a required context is a maintainer decision.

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

Workflows may use GitHub-owned or verified Marketplace actions, always pinned
to a full commit SHA; any other action needs a maintainer decision.

An authoring agent does not merge its own pull request, does not use
`gh pr merge`, does not enable a standing auto-merge order and does not change
branch protection to unblock a change.

## Review and merge

`main` is protected. It requires the exact-head checks `checks`,
`public-content`, `dependency-review` and `integrations`, the trusted `review`
status published from the default branch, and a complete policy evaluation.

- The reviewer is the configured GitHub App. A comment is not an approval; an
  approval is valid only for the head it names.
- `scripts/pr_policy.py` is the single owner of the merge policy. By the
  maintainer decision of 2026-12-22 it admits these ordinary paths:
  - `agent_chat/**` and root `README.md` and `CHANGELOG.md`;
  - `tests/agent_chat/**/test_*.py`;
  - `docs/**/*.md` and `docs/openapi.json`;
  - `integrations/README.md`, the `.js` and `.mjs` files directly in
    `integrations/shared/`, and, for each existing package, its `README.md` and
    the `.js` files directly in `lib/`, `test/` and its `extensions/` or
    `plugin/` directory;
  - `openspec/specs/**/spec.md` and the named OpenSpec change documents.
- Everything else needs a human merge: workflows, scripts, `deploy/`, the test
  helpers (`conftest.py`, `http_server_fixture.py`, `postgres_binaries.py`), the
  files directly under `tests/`, dependency manifests, each integration's
  `package.json`, `scripts/`, `hooks/` and plugin manifest, the shared vectors,
  the licence, agent instructions, new dotfiles and every unknown path. A rename
  needs both names to be ordinary. Do not narrow that boundary to unblock a pull
  request.
- The merge automation re-reads the current base and head, required checks,
  the review decision and the immutable file comparison before a head-pinned
  squash merge. A timeout or unreadable result is not permission to repeat the
  merge blindly.

## Response expectations

This is a spare-time project with one maintainer. Expect an acknowledgement
within a few days, not an immediate review. A new commit restarts CI and the
review cycle; an approval from before the latest commit does not count.

## Releases

Releases use [release-please](https://github.com/googleapis/release-please) so
the version, the changelog and the tag cannot disagree. A merged
release-relevant conventional commit (`feat`, `fix` or `perf`) on `main` makes
release-please open or update one release pull request: it bumps
`pyproject.toml`, writes `CHANGELOG.md`, records the version in
`.release-please-manifest.json` and updates the project's own version in
`uv.lock`. `checks` runs `uv lock --check`, so a release pull request whose
lock disagrees with `pyproject.toml` fails before it can reach `main`. That
update is observed after both a
maintainer merge and a merge by the repository's own automation. The same pull
request moves every `integrations/*/package.json`, the Claude Code
`plugin.json` and the Codex `plugin.json` to the new version (the globs under `extra-files` in
`release-please-config.json`), because each harness package is released at the
product version; `tests/test_release_artifacts.py` fails a release pull request
that leaves one behind. Merging the
release pull request is the release decision; release-please then creates the
tag and a draft GitHub Release (`force-tag-creation` and `draft` in
`release-please-config.json`). release-please creates a lightweight tag. Never tag
by hand and never move a published tag. A `docs`, `chore` or
`test` commit does not by itself open a release pull request.

The workflow authenticates with a fine-grained personal access token stored as
`RELEASE_PLEASE_TOKEN`, with Contents and pull-request write on this repository.
The default `GITHUB_TOKEN` cannot be used: a pull request it creates does not
trigger the pull-request workflows, so the required checks never run, and a
merge it makes suppresses the `push`-triggered run, which is why the `automerge`
workflow calls this one when its own run landed a pull request. Renew the token
before it expires:
a missing or empty secret fails the run with `Input required and not supplied:
token`, and an expired one fails authentication.

The release pull request always changes a sensitive path, so the merge policy
never auto-merges it: a maintainer merges it.

The same run then calls `.github/workflows/release-integrations.yml`, which attaches
`agent-chat-<harness>-<version>.tgz` for every harness package, each with the
repository `LICENSE`, and `SHA256SUMS` to the draft and then publishes it. The
order matters: the repository has immutable releases enabled, so a published
release accepts no asset. `v0.9.0` was published first and has none. The workflow
has no trigger of its own: a tag push would run the workflow of the tagged commit.

Its `pack` job runs read-only and only in the run of the release commit, checks the
tag like `publish.yml` does and runs `scripts/check_release_artifacts.py --pack`. Its
`publish-release` job checks nothing out and runs no repository code. It empties the
draft, uploads the packed files and publishes the draft only when:

- an active ruleset refuses updates and deletion of `refs/tags/v*`;
- the draft and the tag name the commit of the run, and the draft is not marked a
  prerelease;
- the draft holds exactly the packed files, by name and SHA-256.

After the publication it fails unless the release is immutable, is not marked a
prerelease and lists the same tag, commit and assets, and the tag names that commit.
It does not keep out another writer: whoever has Contents write can edit, publish or
delete a release without it. Its last step holds `RELEASE_PLEASE_TOKEN`, because a
release published with the default `GITHUB_TOKEN` starts no workflow. Nothing is
published to npm.

Merge the release pull request alone, wait for its run, and do not edit the draft,
its assets or the tag until it ends. Only the run of the release commit can publish:
when the run of another commit makes the draft, its `pack` job fails. Once a later
commit on `main` changes a workflow file, GitHub may refuse the token (HTTP 404),
because it has no Workflows permission.

A re-run uses the workflow and the commit of the original run, so it cannot pick up
a fix from `main`:

- A job of `release-integrations` failed before the publication: correct the setting,
  the tag or the draft that the failed check names, and re-run the failed jobs. When
  the packed artifact is gone, re-run the `pack` job instead: GitHub also re-runs the
  jobs that depend on it. Do not re-run all jobs: release-please then has nothing
  left to release, so the run passes and the draft stays unpublished.
- The `release-please` job failed and the tag has no draft: re-run that job. It
  keeps the tag and creates the draft.
- The tag has a draft that no `release-integrations` run can publish, because the
  `release-please` job failed after it made the draft, or the run of another
  commit made it: delete every draft of the tag, put the label `autorelease: pending`
  back on the release pull request in place of `autorelease: tagged`, and re-run
  all jobs of the `release-please` run of the release commit.
- The packages of that commit cannot pass: delete the draft, make sure the release
  pull request has the label `autorelease: tagged`, and fix them in the next
  version. The tag stays and its version is not used again.
- `publish-release` failed after the publication: compare the tag and the target
  commit of the release with the commit of that run, and the assets with the
  `integration-assets` artifact of that run, and check that the release is immutable
  and not marked a prerelease. When anything is wrong or missing, reject the PyPI
  upload and release the next version.

Approve the PyPI upload when `publish-release` ended green, or that comparison found
nothing wrong, and the release is still on the releases page. When the `build` job
of `publish.yml` failed there is no upload to approve: re-run it when the cause is
transient, and release the next version when the fix needs another commit.

Run the script over a `uv build` output directory to check the sdist and the
wheel as well:
`python3 scripts/check_release_artifacts.py --pack <dist-dir>`.
The CI `build` job runs the same script over the built sdist and wheel, so a
missing or misplaced integration file fails a pull request and not a release.
`integrations/README.md` owns the release rule and the install-by-version
steps.

Publishing the GitHub Release starts `.github/workflows/publish.yml`, which
uploads the distribution to PyPI as `sessionyard` through trusted publishing; no
PyPI token is stored in this repository. Its `build` job checks out the commit
the release event names (`github.sha`, not the tag name, which a same-named
branch or a moved tag could redirect), fails unless that is the target commit of
the release, which release-please sets to the commit it released, and the tag is
`v` plus the version in `pyproject.toml`, and runs `uv build`. It does not check
who made the release. Its `publish` job holds only
`id-token: write` and runs in the `pypi` environment, where a required reviewer
approves each upload. PyPI trusted
publishing does not support reusable workflows, and `automerge` calls
`release-please.yml` through `workflow_call`, so publication is its own workflow
and not a job in `release-please.yml`. The PyPI trusted publisher is bound to
this repository, the file name `publish.yml` and the environment `pypi`;
renaming any of them needs a matching change on PyPI. Tags up to `v0.6.0`
predate the rename and carry the distribution name `agent-chat`.

One-time setup belongs to the repository and PyPI maintainers.

1. In the repository settings, create the [GitHub environment][pypi-env]
   named `pypi` and configure its required reviewer before enabling the
   publisher. The workflow's `environment` value selects the environment.
   GitHub enforces the reviewer rule configured in repository settings.
2. In the PyPI publishing settings, register a [trusted publisher][pypi-trust]
   for the `sessionyard` project. Use owner `mikomiel`, repository
   `agent-chat`, workflow `publish.yml` and environment `pypi`. Use a
   pending publisher only when bootstrapping a project that does not exist yet.
3. In the repository settings, enable immutable releases and create an active tag
   ruleset that includes exactly `refs/tags/v*`, excludes nothing, has an empty
   bypass list and restricts updates and deletions. `release-integrations.yml`
   publishes nothing without that ruleset, but the bypass list is yours to keep
   empty: GitHub shows it only to a token that may edit the ruleset, and
   `RELEASE_PLEASE_TOKEN` must not be one.

[pypi-env]: https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments
[pypi-trust]: https://docs.pypi.org/trusted-publishers/adding-a-publisher/

A tag or a release is not a deployment; image and deployment decisions remain
separate operator decisions recorded outside this repository.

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
