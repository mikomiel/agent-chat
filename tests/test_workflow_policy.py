"""Workflow and merge-policy invariants.

A SHA-pinned action or a required check is only useful if a later edit cannot
silently unpin it. These tests read the committed workflow files and the policy
module, so a change to either fails here before it reaches the default branch.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DEFAULT_BRANCH = "${{ github.event.repository.default_branch }}"
DEFAULT_RUNNER = "ubuntu-24.04"
PINNED_ACTION = re.compile(r"^[^@]+@[0-9a-f]{40}$")


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def triggers(document: dict) -> dict:
    # PyYAML resolves the YAML 1.1 boolean spelling of ``on`` to True.
    value = document.get("on", document.get(True))
    assert isinstance(value, dict), "a workflow must declare a mapping of triggers"
    return value


def automation_module():
    """Load scripts/github_pr_automation.py, which imports pr_policy by name."""
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    path = ROOT / "scripts" / "github_pr_automation.py"
    spec = importlib.util.spec_from_file_location("agent_chat_automation", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def policy_module():
    path = ROOT / "scripts" / "pr_policy.py"
    spec = importlib.util.spec_from_file_location("agent_chat_pr_policy", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("name", "mode", "permission"),
    [
        ("review-gate.yml", "review", {"contents": "read", "pull-requests": "read", "statuses": "write"}),
        (
            "automerge.yml",
            "merge",
            {
                "contents": "write",
                "pull-requests": "write",
                "issues": "write",
                "checks": "read",
                "statuses": "read",
            },
        ),
    ],
)
def test_write_token_workflows_run_only_trusted_default_branch_code(
    name: str, mode: str, permission: dict
) -> None:
    document = workflow(name)
    assert document["permissions"] == permission
    assert document.get("env") is None
    assert document.get("defaults") is None
    assert document["concurrency"]["cancel-in-progress"] is False
    for job in (job for job in document["jobs"].values() if "uses" not in job):
        assert job.get("permissions") is None
        assert job.get("env") is None
        assert job.get("defaults") is None
        assert job.get("container") is None
        assert job.get("services") is None
        assert job.get("environment") is None
        assert job["runs-on"] == DEFAULT_RUNNER
        assert job["timeout-minutes"] <= 10
        checkout, execute = job["steps"]
        assert len(job["steps"]) == 2, "a write-token job has an explicit two-step allowlist"
        assert PINNED_ACTION.match(checkout["uses"])
        assert checkout["with"] == {"ref": DEFAULT_BRANCH, "persist-credentials": False}
        assert execute["run"] == (
            f"python3 scripts/github_pr_automation.py {mode} --apply"
            + (' --github-output "$GITHUB_OUTPUT"' if mode == "merge" else "")
        )
        assert execute["env"]["GH_TOKEN"] == "${{ github.token }}"
    # A reusable-workflow call is its own allowlist entry: it runs a trusted
    # default-branch file and declares only the permissions that file may use.
    for job in (job for job in document["jobs"].values() if "uses" in job):
        assert job["uses"] == "./.github/workflows/release-please.yml"
        assert job["secrets"] == "inherit"
        assert job["permissions"] == {"contents": "write", "pull-requests": "write"}
        assert job["needs"] == "merge"
        assert job["if"] == "needs.merge.outputs.merged == 'true'"


@pytest.mark.parametrize("name", ["review-gate.yml", "automerge.yml"])
def test_write_token_workflows_have_no_pr_head_trigger(name: str) -> None:
    declared = triggers(workflow(name))
    for forbidden in ("pull_request", "pull_request_review", "workflow_dispatch", "repository_dispatch"):
        assert declared.get(forbidden) is None
    assert declared["workflow_run"]["types"] == ["completed"]
    assert "CI" in declared["workflow_run"]["workflows"]
    assert declared["schedule"]


def test_no_workflow_uses_the_event_that_github_blocks() -> None:
    # GitHub's default Actions policy blocks `pull_request_target` in a public repository. Each run then ends as
    # a startup failure without a job, so nothing that this event should start ever runs.
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    assert paths
    for path in paths:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "pull_request_target" not in document.get("on", document.get(True)), path.name


def test_review_gate_observes_lifecycle_without_executing_the_head() -> None:
    document = workflow("review-gate.yml")
    declared = triggers(document)
    assert set(declared) == {"workflow_run", "schedule"}
    assert declared["workflow_run"] == {"workflows": ["CI", "review-signal"], "types": ["completed"]}
    assert declared["schedule"][0]["cron"] == "*/5 * * * *"
    job = document["jobs"]["publish-review"]
    assert "if" not in job, "each relayed event must lead to an evaluation"
    # Only a lifecycle event names a head: a CI run of a push to main would mark a commit without a pull request.
    assert job["steps"][1]["env"]["EVENT_HEAD"] == (
        "${{ github.event.workflow_run.name == 'review-signal' && github.event.workflow_run.event == 'pull_request'"
        " && github.event.workflow_run.head_sha || '' }}"
    )


def test_the_review_signal_relays_every_event_and_holds_nothing() -> None:
    document = workflow("review-signal.yml")
    assert document["name"] == "review-signal", "review-gate observes this workflow by name"
    assert triggers(document) == {
        "pull_request": {
            "branches": ["main"],
            "types": ["opened", "reopened", "synchronize", "ready_for_review", "converted_to_draft", "closed"],
        },
        "pull_request_review": {"types": ["submitted", "dismissed"]},
    }
    # It runs the copy of the pull request head, from a fork too: no token scope, no checkout and no expression.
    assert document["permissions"] == {}
    assert set(document) - {True, "on"} == {"name", "permissions", "jobs"}
    assert document["jobs"] == {
        "signal": {
            "runs-on": DEFAULT_RUNNER,
            "steps": [
                {
                    "name": "Hand the event to the default branch",
                    "run": 'echo "event relayed to review-gate and automerge"',
                }
            ],
        }
    }


@pytest.mark.parametrize("open_heads", [[], ["e" * 40], ["f" * 40]], ids=["closed", "new-head", "superseded"])
def test_a_relayed_head_always_gets_a_verdict(open_heads: list[str]) -> None:
    module = automation_module()
    published: dict[str, str] = {}

    class Api:
        def open_pulls(self):
            return [self.pull(number) for number in range(1, len(open_heads) + 1)]

        def pull(self, number):
            repository = {"full_name": module.policy.REPOSITORY}
            return {
                "number": number, "state": "open", "draft": False, "user": {"login": "author"},
                "head": {"sha": open_heads[number - 1], "ref": "task", "repo": repository},
                "base": {"sha": "a" * 40, "ref": module.policy.BASE_BRANCH, "repo": repository},
            }

        def reviews(self, _number):
            return []

        def maintainer_ids(self, _reviews, _author):
            return set()

        def publish(self, head, state, _reason):
            published[head] = state

    module.run_review(Api(), apply=True, event_head="e" * 40)
    assert published == {head: "pending" for head in {"e" * 40, *open_heads}}


def test_automerge_wakes_only_from_trusted_completion_or_its_sweep() -> None:
    declared = triggers(workflow("automerge.yml"))
    assert sorted(declared) == ["schedule", "workflow_run"]
    assert "review-gate" in declared["workflow_run"]["workflows"]


def test_validation_ci_is_read_only_and_runs_the_declared_checks() -> None:
    document = workflow("ci.yml")
    assert document["permissions"] == {"contents": "read"}
    jobs = document["jobs"]
    assert jobs["checks"]["name"] == "checks"
    assert jobs["public-content"]["name"] == "public-content"
    for job in jobs.values():
        assert job.get("permissions") is None
    commands = [step["run"] for step in jobs["checks"]["steps"] if "run" in step]
    assert "uv run ruff check ." in commands
    assert "uv run ty check" in commands
    assert "uv run python -m pytest -q -n 4 --durations=15" in commands
    assert "uv sync --frozen" in commands
    # Only the additional job may leave tests out; the required `checks` runs the whole suite.
    second = [step.get("run") for step in jobs["checks-python-3-11"]["steps"]]
    assert 'uv run python -m pytest -q -n 4 --durations=15 -m "not browser"' in second
    checkout = next(step for step in jobs["checks"]["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    scan = [step["run"] for step in jobs["public-content"]["steps"] if "run" in step]
    assert any("gitleaks" in command for command in scan)
    assert "python3 scripts/check_estate_identifiers.py" in scan
    assert any("git log --all --format= --patch" in command and "--stdin" in command for command in scan)
    history = next(
        step
        for step in jobs["public-content"]["steps"]
        if step.get("name") == "Scan the commit range for private estate identifiers"
    )
    assert history["shell"] == "bash"
    assert "set -euo pipefail" in history["run"]


def test_every_required_check_always_reports_on_a_pull_request() -> None:
    # The policy accepts only `success` for a required check, so a job that a path filter or a condition skips
    # would block every merge. Each required check is a job of ci.yml that runs on every pull request.
    document = workflow("ci.yml")
    pull_request = triggers(document)["pull_request"] or {}
    assert not {"types", "paths", "paths-ignore", "branches", "branches-ignore"} & set(pull_request)
    jobs = {job.get("name"): job for job in document["jobs"].values()}
    for name in policy_module().REQUIRED_CHECKS:
        job = jobs[name]
        assert job.get("needs") is None, name
        assert job.get("if") in (None, "github.event_name == 'pull_request'"), name


def test_every_action_reference_is_sha_pinned() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in document["jobs"].values():
            if "uses" in job:
                # A reusable workflow in this repository is addressed by path: it
                # runs the default-branch file the caller already trusts.
                assert job["uses"] in {
                    "./.github/workflows/release-please.yml",
                    "./.github/workflows/release-integrations.yml",
                }, f"{path.name}: {job['uses']}"
            for step in job.get("steps", ()):
                if "uses" in step:
                    assert PINNED_ACTION.match(step["uses"]), f"{path.name}: unpinned {step['uses']}"


JOB_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def test_every_workflow_job_identifier_is_valid_for_actions() -> None:
    """A job key is an Actions identifier: letters, digits, ``_`` and ``-``.

    A period is not allowed. GitHub rejects the whole workflow file, so the
    required jobs in the same file stop reporting; a version such as ``3.11``
    in a job key is exactly the shape this catches.
    """

    for path in sorted(WORKFLOWS.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id in document["jobs"]:
            assert JOB_ID.fullmatch(job_id), f"{path.name}: invalid job identifier {job_id!r}"


def test_merge_policy_admits_only_the_intended_ordinary_areas() -> None:
    policy = policy_module()
    assert policy.REPOSITORY == "mikomiel/agent-chat"
    assert policy.BASE_BRANCH == "main"
    assert policy.REQUIRED_CHECKS == ("checks", "public-content", "dependency-review", "integrations")
    assert policy.GATE_CONTEXT == "review"
    assert policy.sensitive("README.md") is False
    assert policy.sensitive("CHANGELOG.md") is False
    assert policy.sensitive("agent_chat/api.py") is False
    assert policy.sensitive("agent_chat/web/chat.js") is False
    assert policy.sensitive("tests/test_api.py") is True
    assert policy.sensitive("scripts/pr_policy.py") is True
    assert policy.sensitive(".github/workflows/ci.yml") is True
    assert policy.sensitive("pyproject.toml") is True
    assert policy.sensitive("LICENSE") is True
    assert policy.sensitive("AGENTS.md") is True
    assert policy.sensitive("docs/architecture.md") is False
    assert policy.sensitive("deploy/compose.yaml") is True


def test_release_please_is_called_or_pushed_and_never_observes_a_completion() -> None:
    """The push trigger alone never fires for an automerge GITHUB_TOKEN merge."""
    document = workflow("release-please.yml")
    declared = triggers(document)
    assert declared["push"]["branches"] == ["main"]
    assert "workflow_call" in declared
    assert "workflow_dispatch" in declared
    assert "workflow_run" not in declared
    assert document["permissions"] == {"contents": "write", "pull-requests": "write"}
    job = document["jobs"]["release-please"]
    assert "if" not in job
    assert job["runs-on"] == DEFAULT_RUNNER
    assert job["timeout-minutes"] <= 10
    (step,) = job["steps"]
    assert PINNED_ACTION.match(step["uses"])
    assert step["uses"].startswith("googleapis/release-please-action@")
    assert step["with"] == {
        "token": "${{ secrets.RELEASE_PLEASE_TOKEN }}",
        "config-file": "release-please-config.json",
        "manifest-file": ".release-please-manifest.json",
    }


def test_the_release_run_packs_and_publishes_only_the_release_it_created() -> None:
    """The draft exists only after release-please made it, and the values come from that step, not from a tag."""
    jobs = workflow("release-please.yml")["jobs"]
    assert set(jobs) == {"release-please", "integrations"}
    (step,) = jobs["release-please"]["steps"]
    assert step["id"] == "release"
    assert jobs["release-please"]["outputs"] == {
        name: f"${{{{ steps.release.outputs.{name} }}}}" for name in ("release_created", "tag_name", "sha", "id")
    }
    assert jobs["integrations"] == {
        "needs": "release-please",
        "if": "needs.release-please.outputs.release_created == 'true'",
        "uses": "./.github/workflows/release-integrations.yml",
        "with": {
            "tag": "${{ needs.release-please.outputs.tag_name }}",
            "sha": "${{ needs.release-please.outputs.sha }}",
            "release_id": "${{ needs.release-please.outputs.id }}",
        },
        "secrets": {"RELEASE_PLEASE_TOKEN": "${{ secrets.RELEASE_PLEASE_TOKEN }}"},
        "permissions": {"contents": "write"},
    }


def test_the_release_workflow_is_called_only_when_the_merge_landed() -> None:
    """A `workflow_run` trigger fired on every completion, merged or not."""
    document = workflow("automerge.yml")
    assert document["jobs"]["merge"]["outputs"] == {
        "merged": "${{ steps.merge.outputs.merged }}"
    }
    execute = next(step for step in document["jobs"]["merge"]["steps"] if step.get("id") == "merge")
    assert execute["run"].endswith('--github-output "$GITHUB_OUTPUT"')
    release = document["jobs"]["release"]
    assert release["needs"] == "merge"
    assert release["if"] == "needs.merge.outputs.merged == 'true'"
    assert release["uses"] == "./.github/workflows/release-please.yml"


def test_only_an_applied_merge_that_landed_reports_true() -> None:
    module = automation_module()
    assert module.merged_report("merge", True, [{"merged": True}]) is True
    assert module.merged_report("merge", True, [{"merged": False}]) is False
    assert module.merged_report("merge", True, []) is False
    assert module.merged_report("merge", False, [{"merged": True}]) is False
    assert module.merged_report("review", True, [{"merged": True}]) is False
    assert module.merged_report("merge", True, [{"merged": "true"}]) is False
    assert module.merged_report("merge", 1, [{"merged": True}]) is False
    assert module.merged_report("merge", True, [{"merged": 1}]) is False
    assert module.merged_report("merge", True, [{}]) is False
    assert module.merged_report("merge", True, ["merged"]) is False


def test_main_writes_the_output_file_after_an_applied_merge(tmp_path, monkeypatch, capsys) -> None:
    module = automation_module()
    monkeypatch.setattr(module, "GitHub", lambda apply: object())
    monkeypatch.setattr(module, "trusted_context", lambda mode: True)
    monkeypatch.setattr(module, "run_merge", lambda api, apply: [{"merged": True}])
    target = tmp_path / "output"
    target.write_text("", encoding="utf-8")
    assert module.main(["merge", "--apply", "--github-output", str(target)]) == 0
    assert target.read_text(encoding="utf-8") == "merged=true\n"
    assert json.loads(capsys.readouterr().out)["decisions"] == [{"merged": True}]


def test_main_writes_nothing_when_the_flag_is_absent(tmp_path, monkeypatch, capsys) -> None:
    module = automation_module()
    monkeypatch.setattr(module, "GitHub", lambda apply: object())
    monkeypatch.setattr(module, "trusted_context", lambda mode: True)
    monkeypatch.setattr(module, "run_merge", lambda api, apply: [{"merged": True}])
    assert module.main(["merge", "--apply"]) == 0
    assert list(tmp_path.iterdir()) == []


def test_main_reports_false_and_appends_for_a_sweep_that_merged_nothing(tmp_path, monkeypatch, capsys) -> None:
    module = automation_module()
    monkeypatch.setattr(module, "GitHub", lambda apply: object())
    monkeypatch.setattr(module, "trusted_context", lambda mode: True)
    monkeypatch.setattr(module, "run_merge", lambda api, apply: [{"merged": False}])
    target = tmp_path / "output"
    target.write_text("earlier=true\n", encoding="utf-8")
    assert module.main(["merge", "--apply", "--github-output", str(target)]) == 0
    # Appended, not truncated: the runner's output file may already hold values.
    assert target.read_text(encoding="utf-8") == "earlier=true\nmerged=false\n"
    assert json.loads(capsys.readouterr().out)["decisions"] == [{"merged": False}]


def test_release_metadata_is_never_auto_merged() -> None:
    policy = policy_module()
    assert policy.sensitive("release-please-config.json") is True
    assert policy.sensitive(".release-please-manifest.json") is True


def test_release_please_updates_the_lockfile_project_version() -> None:
    """release-please bumps pyproject.toml; the lock's root version needs the same bump.

    A release pull request that skipped ``uv.lock`` would leave ``main`` stale
    while ``uv sync --frozen`` kept CI green. This pins the extra-files entry
    that prevents it; if release-please stops matching the jsonpath, the lock
    check in ``checks`` fails the release pull request instead of merging it.
    """
    config = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
    entries = config["packages"]["."]["extra-files"]
    assert {
        "type": "toml",
        "path": "uv.lock",
        "jsonpath": "$.package[?(@.name.value=='sessionyard')].version",
    } in entries


def test_checks_asserts_the_lockfile_is_current() -> None:
    """The check is the backstop for the extra-files entry, so it must stay in ``checks``.

    Removing the step breaks the singleton unpacking. These assertions also
    keep it fail-closed: a later ``if``, ``continue-on-error`` or an
    intervening ``uv run`` (which can relock an environment) would turn the
    guard into a no-op or repair the lock before it is checked.
    """
    steps = workflow("ci.yml")["jobs"]["checks"]["steps"]
    (step,) = [item for item in steps if item.get("run") == "uv lock --check"]
    assert step["name"] == "Lockfile is current"
    assert "if" not in step
    assert "continue-on-error" not in step
    runs = [item.get("run") for item in steps]
    sync = runs.index("uv sync --frozen")
    assert runs.index("uv lock --check") == sync + 1


TAG_CHECK_STEP = "Release tag matches the project version"


def test_publish_runs_only_for_a_published_release_with_per_job_scopes() -> None:
    """Publication is its own top-level workflow, because PyPI trusted publishing has no reusable-workflow support.

    The only trigger is a published release. Nothing is granted by default,
    ``build`` may read the repository, and only ``publish`` may mint the OIDC
    token, inside the ``pypi`` environment where a required reviewer approves
    each release.
    """
    document = workflow("publish.yml")
    assert triggers(document) == {"release": {"types": ["published"]}}
    assert document["permissions"] == {}
    assert document.get("env") is None
    assert document.get("defaults") is None
    jobs = document["jobs"]
    assert set(jobs) == {"build", "publish"}
    for job in jobs.values():
        assert job["runs-on"] == DEFAULT_RUNNER
        assert job["timeout-minutes"] <= 15
        assert job.get("env") is None
        assert job.get("container") is None
        assert job.get("services") is None
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert jobs["build"].get("environment") is None
    assert jobs["publish"]["permissions"] == {"id-token": "write"}
    assert jobs["publish"]["environment"] == "pypi"
    assert jobs["publish"]["needs"] == "build"


def test_publish_builds_the_release_tag_and_publishes_only_what_was_built() -> None:
    document = workflow("publish.yml")
    build = document["jobs"]["build"]["steps"]
    publish = document["jobs"]["publish"]["steps"]
    commit, checkout = build[:2]
    assert commit["env"] == {"RELEASE_COMMIT": "${{ github.event.release.target_commitish }}"}
    assert set(commit) == {"name", "env", "run"}
    assert "${{" not in commit["run"]
    assert checkout["uses"].startswith("actions/checkout@")
    # The release event commit, not the tag name: a same-named branch or a
    # moved tag must not change what is built (review of #86).
    assert checkout["with"] == {"persist-credentials": False, "ref": "${{ github.sha }}"}
    commands = [step["run"] for step in build if "run" in step]
    install = re.compile(r"^python -m pip install --disable-pip-version-check uv==\d+\.\d+\.\d+$")
    assert any(install.match(command) for command in commands)
    (build_step,) = [step for step in build if step.get("run") == "uv build"]
    (upload,) = [step for step in build if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert build.index(build_step) < build.index(upload)
    assert upload["with"] == {"name": "dist", "path": "dist/", "if-no-files-found": "error", "overwrite": True}
    # The job that holds the OIDC token runs no shell and no repository code, and
    # the publisher takes no password: trusted publishing is its only credential.
    assert [step["uses"].split("@")[0] for step in publish] == [
        "actions/download-artifact",
        "pypa/gh-action-pypi-publish",
    ]
    assert all("run" not in step for step in publish)
    assert publish[0]["with"] == {"name": "dist", "path": "dist/"}
    assert "password" not in (publish[1].get("with") or {})
    for step in (*build, *publish):
        if "uses" in step:
            assert PINNED_ACTION.match(step["uses"]), step["uses"]


@pytest.mark.parametrize(
    ("target", "code"),
    [("a" * 40, 0), ("b" * 40, 1), ("main", 1), ("", 1)],
    ids=["the release commit", "another commit", "a branch", "none"],
)
def test_publish_builds_only_the_commit_the_release_was_made_for(target: str, code: int) -> None:
    """A release whose target is not the event's commit stops before the checkout."""
    step = workflow("publish.yml")["jobs"]["build"]["steps"][0]
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        capture_output=True,
        timeout=60,
        check=False,
        env={"PATH": os.environ["PATH"], "RELEASE_COMMIT": target, "GITHUB_SHA": "a" * 40},
    )
    assert result.returncode == code


def test_publish_refuses_a_tag_that_is_not_the_project_version() -> None:
    """A release names its version by tag, so a mismatch must stop the build before ``uv build``.

    The tag reaches the shell through ``env:`` and never inside ``run:``,
    because a tag name may carry shell metacharacters. Like the lock check, the
    step has no ``if`` or ``continue-on-error`` that would turn it into a no-op.
    """
    steps = workflow("publish.yml")["jobs"]["build"]["steps"]
    (step,) = [item for item in steps if item.get("name") == TAG_CHECK_STEP]
    assert "if" not in step
    assert "continue-on-error" not in step
    assert step["env"] == {"RELEASE_TAG": "${{ github.event.release.tag_name }}"}
    assert "${{" not in step["run"]
    assert "set -euo pipefail" in step["run"]
    runs = [item.get("run") for item in steps]
    assert runs.index(step["run"]) < runs.index("uv build")


def test_publish_tag_check_passes_only_the_exact_project_version(tmp_path: Path) -> None:
    """Run the committed script: the text assertions cannot catch an inverted comparison."""
    steps = workflow("publish.yml")["jobs"]["build"]["steps"]
    (step,) = [item for item in steps if item.get("name") == TAG_CHECK_STEP]
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    marker = tmp_path / "injected"

    def check(tag: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            cwd=ROOT,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RELEASE_TAG": tag},
        )

    assert check(f"v{version}").returncode == 0
    for tag in (version, f"v{version}.1", f"v{version}-rc1", "", f"v{version}$(touch {marker})"):
        result = check(tag)
        assert result.returncode == 1, tag
        assert f"v{version}" in result.stderr
    assert not marker.exists()


def test_uv_is_pinned_to_one_version_everywhere() -> None:
    """The workflows install the uv that the container image copies.

    CI once built and tested with one uv while the image was built with
    another; this keeps every workflow pin and the image tag on one version.
    """
    pins = {
        version
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for version in re.findall(r"\buv==(\d+\.\d+\.\d+)\b", path.read_text(encoding="utf-8"))
    }
    (image,) = re.findall(
        r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)\b", (ROOT / "Dockerfile").read_text(encoding="utf-8")
    )
    assert pins == {image}
