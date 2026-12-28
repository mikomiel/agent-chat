"""Behavioural contracts for the trusted merge policy; no network."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import github_pr_automation as automation
import pr_policy as policy

HEAD = "b" * 40
OTHER = "c" * 40


@pytest.mark.parametrize(("mode", "name"), [("review", "review-gate"), ("merge", "automerge")])
def test_a_write_is_allowed_only_from_the_relay_and_the_schedule(monkeypatch, mode, name):
    ref = f"refs/heads/{policy.BASE_BRANCH}"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", policy.REPOSITORY)
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", f"{policy.REPOSITORY}/.github/workflows/{name}.yml@{ref}")
    events = ("workflow_run", "schedule", "pull_request", "pull_request_review", "pull_request_target")
    admitted = []
    for event in events:
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
        if automation.trusted_context(mode):
            admitted.append(event)
    assert admitted == ["workflow_run", "schedule"]


def run(name, conclusion="success", head=HEAD, app_id=None):
    return {
        "id": 1,
        "name": name,
        "head_sha": head,
        "status": "completed" if conclusion is not None else "in_progress",
        "conclusion": conclusion,
        "app": {"id": app_id or policy.ACTIONS_APP_ID},
    }


def checks():
    return [dict(run(name), id=index) for index, name in enumerate(policy.REQUIRED_CHECKS, 1)]


def statuses():
    return [{"id": 1, "context": policy.GATE_CONTEXT, "state": "success",
             "creator": {"login": "github-actions[bot]", "type": "Bot"}}]


def refused(runs):
    return policy.checks_green(runs, statuses(), HEAD)[0] is False


def test_all_required_checks_green_passes():
    assert policy.checks_green(checks(), statuses(), HEAD)[0] is True


def test_missing_dependency_review_refuses():
    assert refused([r for r in checks() if r["name"] != "dependency-review"])


def test_skipped_dependency_review_refuses():
    runs = checks()
    for item in runs:
        if item["name"] == "dependency-review":
            item["conclusion"] = "skipped"
    assert refused(runs)


def test_pending_dependency_review_refuses():
    runs = checks()
    for item in runs:
        if item["name"] == "dependency-review":
            item.update(status="in_progress", conclusion=None)
    assert refused(runs)


def test_failed_dependency_review_refuses():
    runs = checks()
    for item in runs:
        if item["name"] == "dependency-review":
            item["conclusion"] = "failure"
    assert refused(runs)


def test_dependency_review_from_another_app_refuses():
    runs = checks()
    for item in runs:
        if item["name"] == "dependency-review":
            item["app"] = {"id": 7}
    assert refused(runs)


def test_dependency_review_from_another_head_refuses():
    runs = checks()
    for item in runs:
        if item["name"] == "dependency-review":
            item["head_sha"] = OTHER
    assert refused(runs)


ORDINARY = """
README.md
CHANGELOG.md
agent_chat/api.py
agent_chat/mcp/tools.py
agent_chat/web/chat.js
agent_chat/web/chat.css
agent_chat/web/index.html
openspec/changes/add-x/.openspec.yaml
openspec/changes/add-x/tasks.md
openspec/changes/add-x/specs/web-ui/spec.md
""".split()
NEWLY_ORDINARY = """
tests/agent_chat/test_api.py
tests/agent_chat/feed/test_new.py
docs/api.md
docs/guides/new.md
docs/openapi.json
openspec/specs/web-ui/spec.md
integrations/README.md
integrations/shared/notice.js
integrations/shared/policy-suite.mjs
integrations/antigravity/README.md
integrations/antigravity/lib/config.js
integrations/antigravity/test/config.test.js
integrations/claude-code/README.md
integrations/claude-code/lib/hook.js
integrations/claude-code/test/hook.test.js
integrations/codex/README.md
integrations/codex/lib/policy.js
integrations/codex/test/fake-app-server.js
integrations/deepseek/README.md
integrations/deepseek/extensions/agent-chat.js
integrations/deepseek/lib/worker.js
integrations/deepseek/test/worker.test.js
integrations/opencode/README.md
integrations/opencode/lib/owner.js
integrations/opencode/plugin/agent-chat.js
integrations/opencode/test/owner.test.js
integrations/pi/README.md
integrations/pi/extensions/agent-chat.js
integrations/pi/lib/lease.js
integrations/pi/test/lease.test.js
""".split()
HUMAN_ONLY = """
.github/workflows/ci.yml
.github/CODEOWNERS
agent_chat/skills/agent-chat/SKILL.md
agent_chat/AGENTS.md
agent_chat/CLAUDE.md
agent_chat/GEMINI.md
agent_chat/.hidden
agent_chat/.hidden.py
agent_chat/web/.hidden
agent_chat/web/.hidden.js
agent_chat/mcp/.hidden.py
agent_chat/mcp/conftest.py
agent_chat/mcp/test_probe.py
agent_chat/mcp/probe_test.py
agent_chat/mcp/ruff.toml
agent_chat/mcp/AGENTS.md
agent_chat/conftest.py
agent_chat/test_probe.py
agent_chat/probe_test.py
agent_chat/ruff.toml
agent_chat/pyproject.toml
agent_chat/.ignore
agent_chat/.gitignore
agent_chat/001_core.sql
agent_chat/017_new.sql
agent_chat/web/Manrope-Variable.ttf
agent_chat/web/Manrope-OFL.txt
openspec/changes/.hidden/.openspec.yaml
openspec/changes/.hidden/proposal.md
openspec/changes/.hidden/specs/web-ui/spec.md
openspec/changes/foo/specs/.hidden/spec.md
scripts/pr_policy.py
scripts/github_pr_automation.py
deploy/compose.yaml
deploy/README.md
Dockerfile
Dockerfile.mcp
.dockerignore
.gitignore
.gitleaks.toml
.gitleaksignore
.claude-plugin/marketplace.json
pyproject.toml
uv.lock
ruff.toml
release-please-config.json
.release-please-manifest.json
LICENSE
SECURITY.md
AGENTS.md
CLAUDE.md
CONTRIBUTING.md
CODE_OF_CONDUCT.md
unknown.md
unknown/README.md
openspec/config.yaml
openspec/specs/web-ui/design.md
tests/test_pr_policy.py
tests/test_shared_copies.py
tests/conftest.py
tests/other/test_api.py
tests/agent_chat/conftest.py
tests/agent_chat/feed/conftest.py
tests/agent_chat/http_server_fixture.py
tests/agent_chat/postgres_binaries.py
tests/agent_chat/new_helper.py
tests/agent_chat/__init__.py
tests/agent_chat/pytest.ini
tests/agent_chat/ruff.toml
tests/agent_chat/.hidden/test_api.py
docs/.hidden.md
docs/.hidden/guide.md
docs/AGENTS.md
docs/guides/CLAUDE.md
docs/AGENTS.override.md
docs/CODEOWNERS
docs/CNAME
docs/_config.yml
docs/conf.py
docs/ruff.toml
docs/build.sh
docs/package.json
docs/other.json
integrations/notice-vectors.json
integrations/receipt-vectors.json
integrations/install.sh
integrations/package.json
integrations/shared/package.json
integrations/shared/build.sh
integrations/shared/new/notice.js
integrations/newharness/README.md
integrations/newharness/lib/hook.js
integrations/antigravity/package.json
integrations/antigravity/plugin.json
integrations/antigravity/hooks.json
integrations/antigravity/scripts/hook.js
integrations/claude-code/package.json
integrations/claude-code/.claude-plugin/plugin.json
integrations/claude-code/hooks/hooks.json
integrations/claude-code/hooks/hook.js
integrations/claude-code/scripts/hook.js
integrations/claude-code/scripts/receiver.js
integrations/codex/package.json
integrations/codex/.codex-plugin/plugin.json
integrations/codex/hooks/hooks.json
integrations/codex/scripts/hook.js
integrations/codex/scripts/receiver.js
integrations/deepseek/package.json
integrations/opencode/package.json
integrations/pi/package.json
integrations/pi/package-lock.json
integrations/pi/npm-shrinkwrap.json
integrations/pi/install.js
integrations/pi/plugin/agent-chat.js
integrations/pi/new/hook.js
integrations/pi/lib/package.json
integrations/pi/lib/build.sh
integrations/pi/lib/.hidden.js
integrations/pi/lib/node_modules/x.js
integrations/pi/test/README.md
integrations/pi/AGENTS.md
Tests/agent_chat/test_api.py
tests/Agent_chat/test_api.py
tests/agent_chat/Test_api.py
tests/agent_chat/test_api.PY
tests/agent_chat_x/test_api.py
tests/agent_chat/test_api.py/x
Docs/api.md
docs/api.MD
docs/OpenAPI.json
docs/agents.md
docs-x/api.md
docs
docs.md
OpenSpec/specs/web-ui/spec.md
openspec/specs/web-ui/Spec.md
openspec/specs-x/web-ui/spec.md
Integrations/README.md
integrations/readme.md
integrations/README.md/x
integrations-x/README.md
integrations/Shared/notice.js
integrations/shared-x/notice.js
integrations/pi/readme.md
integrations/pi/Lib/lease.js
integrations/pi/lib/lease.JS
integrations/pi/lib-x/lease.js
integrations/pi-x/lib/lease.js
""".split()


@pytest.mark.parametrize("path", ORDINARY + NEWLY_ORDINARY)
def test_a_listed_path_is_ordinary(path):
    assert policy.sensitive(path) is False


@pytest.mark.parametrize("path", HUMAN_ONLY)
def test_every_other_path_needs_a_human_merge(path):
    assert policy.sensitive(path) is True


def decide(*files):
    """The whole decision for a pull request that is ready in every respect but its paths."""
    base, app = "a" * 40, policy.REVIEWER
    pr = {
        "number": 1, "state": "open", "draft": False, "mergeable": True, "mergeable_state": "clean",
        "changed_files": len(files), "user": {"login": "author"}, "head": {"sha": HEAD},
        "base": {"ref": policy.BASE_BRANCH, "sha": base, "repo": {"full_name": policy.REPOSITORY}},
    }
    reviews = [{"id": 1, "state": "APPROVED", "commit_id": HEAD,
                "user": {"id": app[0], "login": app[1], "type": app[2]}}]
    comparison = {"status": "ahead", "base_commit": {"sha": base}, "merge_base_commit": {"sha": base},
                  "files": list(files)}
    return policy.merge_decision(pr, reviews, checks(), statuses(), comparison)


def changed(*paths):
    return [{"filename": path, "status": "modified"} for path in paths]


def test_a_mixed_pull_request_merges_only_when_every_path_is_ordinary():
    ordinary = changed(*ORDINARY, *NEWLY_ORDINARY)
    assert decide(*ordinary) == (True, "eligible")
    assert decide(*ordinary, *changed("integrations/pi/package.json")) == (False, "sensitive_paths")


@pytest.mark.parametrize(
    ("old", "new", "decision"),
    [
        ("docs/api.md", "docs/guides/api.md", (True, "eligible")),
        ("docs/api.md", "deploy/api.md", (False, "sensitive_paths")),
        ("deploy/api.md", "docs/api.md", (False, "sensitive_paths")),
        ("tests/agent_chat/test_api.py", "tests/test_api.py", (False, "sensitive_paths")),
        ("tests/agent_chat/conftest.py", "tests/agent_chat/test_conftest.py", (False, "sensitive_paths")),
    ],
)
def test_a_rename_needs_both_names_to_be_ordinary(old, new, decision):
    assert decide({"filename": new, "previous_filename": old, "status": "renamed"}) == decision
