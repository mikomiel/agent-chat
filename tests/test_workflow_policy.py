"""Workflow and merge-policy invariants.

A SHA-pinned action or a required check is only useful if a later edit cannot
silently unpin it. These tests read the committed workflow files and the policy
module, so a change to either fails here before it reaches the default branch.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DEFAULT_BRANCH = "${{ github.event.repository.default_branch }}"
DEFAULT_RUNNER = "ubuntu-24.04"
PINNED_ACTION = re.compile(r"^[^@]+@[0-9a-f]{40}$")
LOCAL_RELEASE = "./.github/workflows/release-please.yml"
# GitHub does not redirect `uses:` after a repository rename, but it redirects a checkout. So the gate checks out the
# engine, and it works before and after the rename. The other workflows change directly after the rename.
LOCAL_ENGINE = "./.exactmerge"
SHARED_SCAN = "mikomiel/merge-guard/.github/workflows/reusable-public-content.yml"
FORK_SCAN = "mikomiel/merge-guard/.github/workflows/fork-scan.yml"
EXACTMERGE_WORKFLOWS = {
    "exactmerge-review.yml": "gate",
    "exactmerge-merge.yml": "merge",
    "exactmerge-advance.yml": "advance",
}


def _workflow_paths() -> list[Path]:
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    assert paths
    return paths


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def exactmerge_policy() -> dict:
    with (ROOT / ".github" / "exactmerge.toml").open("rb") as source:
        return tomllib.load(source)


def triggers(document: dict) -> dict:
    # PyYAML resolves the YAML 1.1 boolean spelling of ``on`` to True.
    value = document.get("on", document.get(True))
    assert isinstance(value, dict), "a workflow must declare a mapping of triggers"
    return value


def test_no_workflow_uses_the_event_that_github_blocks() -> None:
    # GitHub's default Actions policy blocks `pull_request_target` in a public repository. Each run then ends as
    # a startup failure without a job, so nothing that this event should start ever runs.
    for path in _workflow_paths():
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "pull_request_target" not in document.get("on", document.get(True)), path.name


def test_the_review_signal_relays_every_event_and_holds_nothing() -> None:
    document = workflow("review-signal.yml")
    assert document["name"] == "review-signal"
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
            "timeout-minutes": 5,
            "steps": [
                {
                    "name": "Acknowledge the legacy event",
                    "run": 'echo "legacy review signal received"',
                }
            ],
        }
    }


def engine_commit(checkout: dict, execute: dict) -> str:
    """Return the commit of the ExactMerge checkout that the next step runs."""
    assert checkout["uses"].startswith("actions/checkout@") and PINNED_ACTION.match(checkout["uses"])
    settings = dict(checkout["with"])
    commit = settings.pop("ref")
    assert re.fullmatch(r"[0-9a-f]{40}", commit)
    assert settings == {"repository": "mikomiel/merge-guard", "path": ".exactmerge", "persist-credentials": False}
    assert execute["uses"] == LOCAL_ENGINE
    return commit


@pytest.mark.parametrize(
    ("name", "job_id", "mode", "sources", "cron", "permission"),
    [
        (
            "exactmerge-review.yml",
            "gate",
            "review",
            ["CI", "review relay"],
            "7 * * * *",
            {"contents": "read", "pull-requests": "read", "checks": "read", "statuses": "write"},
        ),
        (
            "exactmerge-merge.yml",
            "merge",
            "merge",
            ["exactmerge review"],
            "17,47 * * * *",
            {
                "contents": "write",
                "pull-requests": "write",
                "issues": "write",
                "checks": "read",
                "actions": "read",
                "statuses": "read",
            },
        ),
    ],
)
def test_exactmerge_runs_only_from_the_default_branch_and_a_full_pin(
    name: str, job_id: str, mode: str, sources: list, cron: str, permission: dict
) -> None:
    document = workflow(name)
    declared = triggers(document)
    assert sorted(declared) == ["schedule", "workflow_run"]
    assert declared["workflow_run"] == {"workflows": sources, "types": ["completed"]}
    assert declared["schedule"] == [{"cron": cron}]
    assert set(document) - {True, "on"} == {"name", "permissions", "concurrency", "jobs"}
    assert document["permissions"] == permission
    assert document["concurrency"]["cancel-in-progress"] is False
    assert set(document["jobs"]) == {job_id} | ({"release"} if mode == "merge" else set())
    job = document["jobs"][job_id]
    assert set(job) == {"runs-on", "timeout-minutes", "steps"} | (
        {"if", "outputs"} if mode == "merge" else set()
    )
    if mode == "merge":
        assert job["if"] == "github.event_name != 'workflow_run' || github.event.workflow_run.event != 'schedule'"
    assert job["runs-on"] == DEFAULT_RUNNER
    assert job["timeout-minutes"] <= 10
    checkout, engine, execute = job["steps"]
    assert PINNED_ACTION.match(checkout["uses"])
    assert checkout["with"] == {"ref": DEFAULT_BRANCH, "persist-credentials": False}
    assert engine_commit(engine, execute)
    assert execute["with"] == {"mode": mode, "token": "${{ github.token }}"}


def test_the_advance_workflow_keeps_the_app_key_away_from_pull_requests() -> None:
    document = workflow("exactmerge-advance.yml")
    assert triggers(document) == {
        "workflow_run": {"workflows": ["exactmerge merge"], "types": ["completed"]},
        "schedule": [{"cron": "37 * * * *"}],
    }
    assert document["permissions"] == {"contents": "read"}
    assert document["concurrency"]["cancel-in-progress"] is False
    (job,) = document["jobs"].values()
    assert set(job) == {"if", "runs-on", "timeout-minutes", "environment", "steps"}
    assert job["if"] == "github.event_name != 'workflow_run' || github.event.workflow_run.conclusion != 'skipped'"
    # Only the default branch can use this environment, which holds the key.
    assert job["environment"] == {"name": "exactmerge-advance", "deployment": False}
    checkout, token, engine, execute = job["steps"]
    assert engine_commit(engine, execute)
    assert checkout["with"] == {"ref": DEFAULT_BRANCH, "persist-credentials": False}
    assert re.fullmatch(r"actions/create-github-app-token@[0-9a-f]{40}", token["uses"])
    assert token["with"] == {
        "client-id": "${{ vars.ADVANCE_APP_CLIENT_ID }}",
        "private-key": "${{ secrets.ADVANCE_APP_PRIVATE_KEY }}",
        "permission-contents": "write",
        "permission-pull-requests": "write",
        "permission-actions": "read",
        "permission-checks": "read",
        "permission-issues": "read",
        "permission-statuses": "read",
    }
    assert execute["with"] == {"mode": "advance", "token": "${{ steps.app-token.outputs.token }}"}


def test_the_exactmerge_workflows_run_one_commit() -> None:
    """They must apply the same rules. The commit itself is not written here."""
    jobs = [next(iter(workflow(name)["jobs"].values())) for name in EXACTMERGE_WORKFLOWS]
    assert len({engine_commit(*job["steps"][-2:]) for job in jobs}) == 1


def test_every_workflow_that_wakes_exactmerge_exists() -> None:
    """GitHub ignores an unknown name in `workflow_run` without an error, so a rename would go unnoticed."""
    names = {yaml.safe_load(path.read_text(encoding="utf-8"))["name"] for path in _workflow_paths()}
    for name in EXACTMERGE_WORKFLOWS:
        assert set(triggers(workflow(name))["workflow_run"]["workflows"]) <= names


def test_the_exactmerge_release_call_needs_a_landed_merge() -> None:
    jobs = workflow("exactmerge-merge.yml")["jobs"]
    assert jobs["merge"]["outputs"] == {"merged": "${{ steps.gate.outputs.merged }}"}
    assert jobs["merge"]["steps"][-1]["id"] == "gate"
    assert jobs["release"] == {
        "needs": "merge",
        "if": "needs.merge.outputs.merged == 'true'",
        "uses": "./.github/workflows/release-please.yml",
        "secrets": {"RELEASE_PLEASE_TOKEN": "${{ secrets.RELEASE_PLEASE_TOKEN }}"},
        "permissions": {"contents": "read"},
    }


def test_the_review_relay_holds_no_permission_and_wakes_on_a_new_base() -> None:
    document = workflow("review-relay.yml")
    assert document["name"] == "review relay"
    assert triggers(document) == {
        "pull_request": {
            "branches": ["main"],
            "types": [
                "opened",
                "reopened",
                "synchronize",
                "ready_for_review",
                "converted_to_draft",
                "closed",
                "edited",
            ],
        },
        "pull_request_review": {"types": ["submitted", "edited", "dismissed"]},
    }
    assert document["permissions"] == {}
    (job,) = document["jobs"].values()
    assert set(job) == {"if", "runs-on", "timeout-minutes", "steps"}
    assert job["if"] == (
        "github.event_name != 'pull_request' || github.event.action != 'edited' || github.event.changes.base"
    )
    assert job["steps"] == [{"run": 'echo "Pull request or review event received"'}]


def test_the_exactmerge_policy_is_exactly_the_intended_one() -> None:
    """The whole file, so that no value, path or new field changes without this test."""
    assert exactmerge_policy() == {
            "repository": {"name": "mikomiel/sessionyard", "base_branch": "main", "forge": "github"},
            "review": {
                "reviewer_id": 351676210,
                "reviewer_login": "ecomwizards-gandalf[bot]",
                "reviewer_type": "Bot",
                "require_app_approval": False,
                "required_checks": ["checks", "public-content", "dependency-review", "integrations"],
                "gate_context": "review",
                "review_workflow": "exactmerge-review.yml",
                "merge_workflow": "exactmerge-merge.yml",
                "carry_unchanged_diff": False,
                "require_reviewed_head": True,
                "allow_clean_refresh": True,
                "human_approval_below": "write",
            },
            "paths": {
                "ordinary": [
                    "README.md",
                    "CHANGELOG.md",
                    "agent_chat/*.py",
                    "agent_chat/mcp/*.py",
                    "agent_chat/web/*.html",
                    "agent_chat/web/*.js",
                    "agent_chat/web/*.css",
                    "docs/openapi.json",
                    "docs/ansible.md",
                    "docs/api.md",
                    "docs/containers.md",
                    "docs/podman.md",
                    "docs/quickstart.md",
                    "docs/self-hosting.md",
                    "tests/agent_chat/test_*.py",
                    "integrations/README.md",
                    "integrations/shared/*.js",
                    "integrations/shared/*.mjs",
                    "integrations/antigravity/README.md",
                    "integrations/antigravity/lib/*.js",
                    "integrations/antigravity/test/*.js",
                    "integrations/claude-code/README.md",
                    "integrations/claude-code/lib/*.js",
                    "integrations/claude-code/test/*.js",
                    "integrations/codex/README.md",
                    "integrations/codex/lib/*.js",
                    "integrations/codex/test/*.js",
                    "integrations/deepseek/README.md",
                    "integrations/deepseek/extensions/*.js",
                    "integrations/deepseek/lib/*.js",
                    "integrations/deepseek/test/*.js",
                    "integrations/opencode/README.md",
                    "integrations/opencode/lib/*.js",
                    "integrations/opencode/plugin/*.js",
                    "integrations/opencode/test/*.js",
                    "integrations/pi/README.md",
                    "integrations/pi/extensions/*.js",
                    "integrations/pi/lib/*.js",
                    "integrations/pi/test/*.js",
                    "openspec/specs/*/spec.md",
                    "openspec/changes/*/proposal.md",
                    "openspec/changes/*/design.md",
                    "openspec/changes/*/tasks.md",
                    "openspec/changes/*/.openspec.yaml",
                    "openspec/changes/*/specs/*/spec.md",
                ],
                "dependency_update_exemption": False,
            },
            "advance": {"enabled": True, "include_sensitive": True},
        }


# Released migration bytes are immutable; consumers verify applied files by SHA-256.
RELEASED_MIGRATION_DIGESTS: dict[int, tuple[str, str]] = {
    1: ("001_core.sql", "e76e837e26eb89828b63b8ef3ec3bf14586be5f6827d7d1ca75b44fb22980e8d"),
    2: ("002_coordination.sql", "9d7219d335d54734c74aec773dd90f49e27828210fa10727507fb9af3837d30b"),
    3: ("003_harness_admission.sql", "67a684abcd6e73b4095d25eb072e8a0b93e8839a48592f5075a8ef170b538d70"),
    4: ("004_session_titles.sql", "1572843e883a56c0a5cf56bb80bbadba52bae362d487e056c8cd0370a8dd3050"),
    5: ("005_viewer.sql", "ced3ca110435d8dff03d94910b3e8a5c28c2bcd7c94e12f91b992c319af9ab2f"),
    6: ("006_quotas.sql", "5c54dc84f07ab2d2423ed1ae69f74db621a47caadd749e2f55008e0ce87f99b7"),
    7: ("007_sender_receipts.sql", "a18b7d732235e2ad3061eaa80d153242596ad72b76b8761d8fb0b26185b35527"),
    8: ("008_direct_threads.sql", "8db10712b429eeeb35c994ce31604f58a6a8dc1236e2b270ecda95d0f1f3e0bb"),
    9: ("009_pm_mark.sql", "d314fc3dd8777c2a3f4446238ae67a857aff83a97ec806fa649b00ef3c72a076"),
    10: ("010_quota_backfill.sql", "9edb7decda18062b1ee9dc9557db0a1a592e88fd6f0914266530fa2938bd5d9a"),
    11: ("011_roles_and_work.sql", "83268b1df2a2235ea9f4728329990055209c162ebfa0277c11c6abff7829b46f"),
    12: ("012_session_model.sql", "62449495476a81b5c122b503b734d0408455f9de806bd0d46c4e098bacff61cd"),
    13: ("013_delivery_attempts.sql", "7cdac7e5123af9ca497e360fa603172b2a43f6d7bef1a4c3b074e2360718bdcc"),
    14: (
        "014_antigravity_vibe_harness_admission.sql",
        "87f2c6cb5c1e03c2b0c4150f0202dba5fff532f91d4469c6cb858520fe3589ad",
    ),
    # Kept across two lines so secret scanners do not confuse the filename word "key" with the digest.
    15: (
        "015_connection_key.sql",
        "74f803cbf393899186bb32f44be89b93b30aa8ecd6d1a832e779fb421655d8af",
    ),
    16: ("016_open_harness_names.sql", "27e43b2ec8f18a11e9c068f0002555c037b5708e89511bb4cf35f0c228e9578d"),
}


def _references_pytest_plugins(source: bytes) -> bool:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "pytest_plugins":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "pytest_plugins":
            return True
        if isinstance(node, ast.alias) and (
            node.name.split(".")[0] == "pytest_plugins" or node.asname == "pytest_plugins"
        ):
            return True
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar),
        ):
            if node.name == "pytest_plugins":
                return True
        if isinstance(node, ast.MatchMapping) and node.rest == "pytest_plugins":
            return True
        if isinstance(node, ast.arg) and node.arg == "pytest_plugins":
            return True
        if isinstance(node, ast.keyword) and node.arg == "pytest_plugins":
            return True
        if isinstance(node, (ast.Global, ast.Nonlocal)) and "pytest_plugins" in node.names:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "pytest_plugins" in node.value:
            return True
    return False


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        (b"pytest_plugins = ['x']\n", True),
        (b"if (pytest_plugins := ['x']):\n    pass\n", True),
        (b"for pytest_plugins in [['x']]:\n    pass\n", True),
        (b"match ['x']:\n    case pytest_plugins:\n        pass\n", True),
        (b"match ['x']:\n    case [*pytest_plugins]:\n        pass\n", True),
        (b"match {'a': 1}:\n    case {**pytest_plugins}:\n        pass\n", True),
        (b"def __getattr__(name):\n    return ['x'] if name == 'pytest_plugins' else None\n", True),
        (b"import sys\nsys.modules[__name__].pytest_plugins = ['x']\n", True),
        (b"g = globals()\ng['pytest_plugins'] = ['x']\n", True),
        (b"exec(\"pytest_plugins = ['x']\")\n", True),
        (b'# -*- coding: raw_unicode_escape -*-\nglobals()[r"\\u0070ytest_plugins"] = ["x"]\n', True),
        (b"def test_ok():\n    assert True\n", False),
    ],
)
def test_references_pytest_plugins_catches_binding_forms(snippet: bytes, expected: bool) -> None:
    assert _references_pytest_plugins(snippet) is expected


def test_runtime_conftest_blocks_dynamic_pytest_plugins(tmp_path: Path) -> None:
    """Verify the human-only root conftest fails closed on dynamic `pytest_plugins` registration."""
    ordinary = exactmerge_policy()["paths"]["ordinary"]
    assert Path("tests/conftest.py") not in {path.relative_to(ROOT) for pat in ordinary for path in ROOT.glob(pat)}

    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\naddopts = ["--import-mode=importlib"]\n',
        encoding="utf-8",
    )
    pkg = tmp_path / "agent_chat"
    tests_dir = tmp_path / "tests" / "agent_chat"
    pkg.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sample_plugin.py").write_text(
        "def pytest_runtest_setup(item):\n    item.config._sample_plugin_loaded = True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_check_marker.py").write_text(
        "def test_plugin_was_loaded(request):\n"
        "    assert getattr(request.config, '_sample_plugin_loaded', False) is True\n",
        encoding="utf-8",
    )
    dyn_test = tests_dir / "test_b_dyn.py"
    dyn_test.write_text(
        'globals()["pytest" + str("_plugins")] = ["agent_chat.sample_plugin"]\n'
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}

    def run_pytest(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *args],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )

    # Positive control: without tests/conftest.py the dynamic plugin declaration is honored.
    control = run_pytest()
    assert control.returncode == 0, control.stdout + control.stderr

    (tmp_path / "tests" / "conftest.py").write_bytes((ROOT / "tests" / "conftest.py").read_bytes())

    for args in ((), ("-n", "2")):
        blocked = run_pytest(*args)
        assert blocked.returncode != 0
        assert "pytest_plugins is forbidden" in blocked.stdout + blocked.stderr

    dyn_test.write_text(
        "def __getattr__(name):\n"
        "    if name == 'pytest_plugins':\n"
        "        return ['agent_chat.sample_plugin']\n"
        "    raise AttributeError(name)\n"
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    via_getattr = run_pytest()
    assert via_getattr.returncode != 0
    assert "pytest_plugins is forbidden" in via_getattr.stdout + via_getattr.stderr

    # Stateful __getattr__ returning None first must never trigger a second lookup.
    dyn_test.write_text(
        "_calls = 0\n"
        "def __getattr__(name):\n"
        "    global _calls\n"
        "    if name == 'pytest_plugins':\n"
        "        _calls += 1\n"
        "        return None if _calls == 1 else ['agent_chat.sample_plugin']\n"
        "    raise AttributeError(name)\n"
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    via_stateful = run_pytest()
    out = via_stateful.stdout + via_stateful.stderr
    assert via_stateful.returncode != 0
    assert "test_plugin_was_loaded" in out and "AssertionError" in out


def test_no_hidden_or_instruction_file_is_where_the_policy_has_a_wildcard() -> None:
    """`*` in the ExactMerge policy matches these names too, and a person must merge them.

    This file is a sensitive path, so a person decides when such a file is needed.
    """
    ordinary = exactmerge_policy()["paths"]["ordinary"]
    patterns = [item for item in ordinary if "*" in item]
    found = {path.relative_to(ROOT) for pattern in patterns for path in ROOT.glob(pattern)}
    assert found, "the patterns must match the present files"
    offenders: set[str] = set()
    for path in found:
        name = path.name
        parts = path.parts
        allowed_openspec_yaml = (
            len(parts) == 4
            and parts[:2] == ("openspec", "changes")
            and not parts[2].startswith(".")
            and name == ".openspec.yaml"
        )
        hidden = any(part.startswith(".") for part in parts) and not allowed_openspec_yaml
        instruction = name.casefold().split(".")[0] in {"agents", "claude", "gemini", "skill"}
        sensitive_name = name in {"conftest.py", "ruff.toml", "pyproject.toml"} or name.endswith(".sql")
        package_test = parts[:1] == ("agent_chat",) and name.endswith(".py") and (
            name.startswith("test_") or name.endswith("_test.py")
        )
        if hidden or instruction or sensitive_name or package_test:
            offenders.add(str(path))
    assert not offenders, f"disallowed files matched by ordinary wildcards: {sorted(offenders)}"


def test_ordinary_tests_do_not_register_pytest_plugins() -> None:
    """Fail before full pytest collection if an ordinary module references `pytest_plugins`."""
    offenders: list[str] = []
    for folder in (ROOT / "tests" / "agent_chat", ROOT / "agent_chat"):
        for path in sorted(folder.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            if _references_pytest_plugins(path.read_bytes()):
                offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"pytest_plugins is forbidden in ordinary modules: {offenders}"


def test_released_migration_digests_are_pinned() -> None:
    """Released SQL migrations must stay byte-identical; add a new migration for changes."""
    package = ROOT / "agent_chat"
    for version, (name, expected_digest) in sorted(RELEASED_MIGRATION_DIGESTS.items()):
        path = package / name
        assert path.is_file(), f"missing released migration {version}: {name}"
        actual_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        assert actual_digest == expected_digest, f"released migration {name} changed"


def test_validation_ci_is_read_only_and_runs_the_declared_checks() -> None:
    document = workflow("ci.yml")
    assert document["permissions"] == {"contents": "read"}
    jobs = document["jobs"]
    assert jobs["checks"]["name"] == "checks"
    assert jobs["public-content"]["name"] == "public-content"
    for job in jobs.values():
        assert job.get("permissions") is None
    commands = [step["run"] for step in jobs["checks"]["steps"] if "run" in step]
    guard_cmd = (
        "uv run python -m pytest -q tests/test_workflow_policy.py "
        "tests/test_shared_copies.py tests/test_estate_identifier_scan.py"
    )
    lint_cmd = "uv run ruff check --config ruff.toml --no-respect-gitignore ."
    ty_cmd = "uv run ty check --no-respect-ignore-files"
    test_cmd = "uv run python -m pytest -q -n 4 --durations=15"
    assert guard_cmd in commands
    assert lint_cmd in commands
    assert ty_cmd in commands
    assert test_cmd in commands
    assert "uv sync --frozen" in commands
    assert commands.index(guard_cmd) < commands.index(lint_cmd) < commands.index(ty_cmd) < commands.index(test_cmd)
    guard_step = next(step for step in jobs["checks"]["steps"] if step.get("run") == guard_cmd)
    assert "if" not in guard_step and "continue-on-error" not in guard_step
    # `uv sync` follows UV_PYTHON, so a job without it would test another version than its name says.
    versions = jobs["checks-python"]
    assert versions["name"] == "checks-python-${{ matrix.python }}"
    assert versions["env"]["UV_PYTHON"] == "${{ matrix.python }}"
    assert versions["strategy"]["matrix"]["python"] == ["3.11", "3.13", "3.14"]
    # Only the additional job may leave tests out; the required `checks` runs the whole suite.
    second = [step["run"] for step in jobs["checks-python"]["steps"] if "run" in step]
    second_test = 'uv run python -m pytest -q -n 4 --durations=15 -m "not browser"'
    assert guard_cmd in second
    assert lint_cmd in second
    assert ty_cmd in second
    assert second_test in second
    assert second.index(guard_cmd) < second.index(lint_cmd) < second.index(ty_cmd) < second.index(second_test)
    second_guard = next(step for step in jobs["checks-python"]["steps"] if step.get("run") == guard_cmd)
    assert "if" not in second_guard and "continue-on-error" not in second_guard
    checkout = next(step for step in jobs["checks"]["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    # The exact keys: no `secrets`, no `if` and no `continue-on-error` on the scan.
    assert jobs["shared-scan"] == {
        "uses": jobs["shared-scan"]["uses"],
        "with": {"check-identifiers": True, "blob-config": ".gitleaks.toml"},
    }
    assert jobs["shared-scan"]["uses"].startswith(f"{SHARED_SCAN}@")
    # Without `always()` a failed scan skips the required job, and GitHub accepts a skipped job.
    assert jobs["public-content"] == {
        "name": "public-content",
        "needs": "shared-scan",
        "if": "always()",
        "runs-on": DEFAULT_RUNNER,
        "timeout-minutes": 5,
        "steps": [
            {
                "name": "Require the shared scan to succeed",
                "env": {"SCAN_RESULT": "${{ needs.shared-scan.result }}"},
                "run": 'test "$SCAN_RESULT" = success',
            }
        ],
    }


def test_every_required_check_always_reports_on_a_pull_request() -> None:
    # The policy accepts only `success` for a required check, so a job that a path filter or a condition skips
    # would block every merge. Each required check is a job of ci.yml that runs on every pull request.
    document = workflow("ci.yml")
    pull_request = triggers(document)["pull_request"] or {}
    assert not {"types", "paths", "paths-ignore", "branches", "branches-ignore"} & set(pull_request)
    jobs = {job.get("name"): job for job in document["jobs"].values()}
    for name in exactmerge_policy()["review"]["required_checks"]:
        job = jobs[name]
        if job.get("needs") is not None:
            # Such a job reports always only when no result of the other job can skip it.
            assert job.get("if") == "always()", name
            continue
        assert job.get("if") in (None, "github.event_name == 'pull_request'"), name


def reusable_workflow_is_allowed(uses: str) -> bool:
    """A workflow of this repository is addressed by path: it runs the default-branch file the
    caller already trusts. The two workflows of another repository need a full commit SHA."""
    name, _, commit = uses.partition("@")
    return uses == LOCAL_RELEASE or (name in (SHARED_SCAN, FORK_SCAN)
                                     and re.fullmatch("[0-9a-f]{40}", commit) is not None)


@pytest.mark.parametrize(
    "uses",
    [
        f"{SHARED_SCAN}@v0.18.0",
        f"{SHARED_SCAN}@main",
        f"{SHARED_SCAN}@{'a' * 39}",
        f"{SHARED_SCAN}@{'a' * 40}\n",
        SHARED_SCAN,
        f"{FORK_SCAN}@main",
        f"mikomiel/merge-guard/.github/workflows/other.yml@{'a' * 40}",
        f"example/exactmerge/.github/workflows/reusable-public-content.yml@{'a' * 40}",
        "./.github/workflows/other.yml",
    ],
)
def test_another_reusable_workflow_reference_is_refused(uses: str) -> None:
    assert reusable_workflow_is_allowed(f"{SHARED_SCAN}@{'a' * 40}")
    assert reusable_workflow_is_allowed(f"{FORK_SCAN}@{'a' * 40}")
    assert not reusable_workflow_is_allowed(uses)


@pytest.mark.parametrize(("name", "condition"), [
    ("integrations", None), ("macos", "needs.path-filter.outputs.build == 'true'"),
])
def test_ci_integrations_job_covers_every_package(name: str, condition: str | None) -> None:
    packages = {path.parent.name for path in (ROOT / "integrations").glob("*/package.json")}
    assert packages
    job = workflow("ci.yml")["jobs"][name]
    assert job.get("if") == condition
    covered: set[str] = set()
    for step in job["steps"]:
        working_dir = step.get("working-directory")
        if working_dir and step.get("run") == "node --test":
            assert "if" not in step and "continue-on-error" not in step, working_dir
            assert working_dir.startswith("integrations/"), working_dir
            covered.add(working_dir.removeprefix("integrations/"))
    assert covered == packages, (
        f"{name} job mismatch: missing={sorted(packages - covered)} extra={sorted(covered - packages)}"
    )


def test_ci_tests_the_native_worker_on_apple_silicon() -> None:
    """No other job runs the program for macOS: they only build it."""
    job = workflow("ci.yml")["jobs"]["macos"]
    assert job["runs-on"] == "macos-15", "this label is arm64; the labels for Intel end in -intel"
    assert (job["needs"], job["if"]) == ("path-filter", "needs.path-filter.outputs.build == 'true'")
    assert job["timeout-minutes"] <= 30
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    for step in job["steps"]:
        assert "if" not in step and "continue-on-error" not in step, step
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    for command in (
        "check_release_artifacts.py --build-native",
        "go vet ./...",
        "go test -v ./...",
        "tests/agent_chat/test_worker_conformance.py",
    ):
        assert command in runs
    program = "integrations/codex/lib/native/sessionyard-session-Darwin-arm64"
    assert job["env"]["AGENT_CHAT_TEST_WORKER"] == "${{ github.workspace }}/" + program
    assert 'AGENT_CHAT_WORKER_CMD="$AGENT_CHAT_TEST_WORKER worker"' in runs


@pytest.mark.parametrize("name", ["macos", "windows"])
def test_ci_runs_the_client_tests_on_macos_and_windows(name: str) -> None:
    job = workflow("ci.yml")["jobs"][name]
    assert (job["needs"], job["if"]) == ("path-filter", "needs.path-filter.outputs.build == 'true'")
    assert job["timeout-minutes"] <= 30 and "permissions" not in job and "secrets" not in str(job)
    assert job["steps"][0]["with"]["persist-credentials"] is False
    for step in job["steps"]:
        assert "if" not in step and "continue-on-error" not in step, step
    (run,) = [step["run"] for step in job["steps"] if step.get("name") == "Test the client layers"]
    assert " -rs " in run  # the job prints why it skipped a test
    patterns = [word for word in run.split() if word.startswith("tests/")]
    tests = {path.relative_to(ROOT).as_posix() for pattern in patterns for path in ROOT.glob(pattern)}
    for layer in ("cli", "client", "instance_client", "instance_file", "config_file", "adapter", "mcp_stdio"):
        assert f"tests/agent_chat/test_{layer}.py" in tests, layer
    # Each system has access lists of its own. The tests of the first two modules need POSIX.
    for layer, system in (("private_files", "macos"), ("producer", "macos"), ("private_files_windows", "windows")):
        assert (f"tests/agent_chat/test_{layer}.py" in tests) == (name == system), layer
    # A change of one of these files alone must start the job.
    (step,) = [step for step in workflow("ci.yml")["jobs"]["path-filter"]["steps"] if step.get("id") == "filter"]
    for pattern in [*patterns, "tests/agent_chat/conftest.py"]:
        assert f"{pattern}|" in step["run"] or f"{pattern})" in step["run"], pattern


def test_ci_proves_the_documented_install_on_macos() -> None:
    steps = {step.get("name"): step.get("run", "") for step in workflow("ci.yml")["jobs"]["macos"]["steps"]}
    block = steps["Run the documented download and check block"]
    assert "-rs " in block and "tests/test_release_artifacts.py -k install_block" in block
    install = steps["Install the wheel as a user does, and run its commands"]
    assert install.startswith("set -euo pipefail\n")
    for command in ("uv build --wheel", "uv tool install", "pipx install", '"sessionyard[mcp] @ file://'):
        assert command in install, command
    for commands in ("uv-bin", "pipx-bin"):
        assert f'python -I scripts/check_installed_client.py "$RUNNER_TEMP/{commands}"' in install


def test_a_change_of_a_helper_of_the_client_tests_starts_their_jobs() -> None:
    run = workflow("ci.yml")["jobs"]["windows"]["steps"][-1]["run"]
    found = {ROOT / "tests/agent_chat/conftest.py"}
    found.update(path for word in run.split() if word.startswith("tests/") for path in ROOT.glob(word))
    pending = list(found)
    used_by = re.compile(r'''(?:from (?:\.|tests\.agent_chat\.)(\w+) import|with_name\("(\w+)\.py"\))''')
    while pending:  # each module of the directory that one of these imports or starts
        path = pending.pop()
        for names in used_by.findall(path.read_text()):
            used = path.with_name(f"{''.join(names)}.py")
            if used not in found:
                found.add(used)
                pending.append(used)
    (step,) = [step for step in workflow("ci.yml")["jobs"]["path-filter"]["steps"] if step.get("id") == "filter"]
    cases = re.findall(r"^ *(tests/\S+)\)\n *python=true\n *build=true$", step["run"], re.MULTILINE)
    patterns = [pattern for case in cases for pattern in case.split("|")]
    names = sorted(path.relative_to(ROOT).as_posix() for path in found)
    assert [name for name in names if not any(fnmatch(name, pattern) for pattern in patterns)] == []


def test_every_action_reference_is_sha_pinned() -> None:
    for path in _workflow_paths():
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in document["jobs"].values():
            if "uses" in job:
                assert reusable_workflow_is_allowed(job["uses"]), f"{path.name}: {job['uses']}"
            for step in job.get("steps", ()):
                if step.get("uses") == LOCAL_ENGINE:
                    assert path.name in EXACTMERGE_WORKFLOWS
                elif "uses" in step:
                    assert PINNED_ACTION.match(step["uses"]), f"{path.name}: unpinned {step['uses']}"


JOB_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def test_every_workflow_job_identifier_is_valid_for_actions() -> None:
    """A job key is an Actions identifier: letters, digits, ``_`` and ``-``.

    A period is not allowed. GitHub rejects the whole workflow file, so the
    required jobs in the same file stop reporting; a version such as ``3.11``
    in a job key is exactly the shape this catches.
    """

    for path in _workflow_paths():
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id in document["jobs"]:
            assert JOB_ID.fullmatch(job_id), f"{path.name}: invalid job identifier {job_id!r}"


def test_release_please_is_called_or_pushed_and_never_observes_a_completion() -> None:
    """The push trigger alone never fires for an ExactMerge GITHUB_TOKEN merge."""
    document = workflow("release-please.yml")
    declared = triggers(document)
    assert declared["push"]["branches"] == ["main"]
    assert declared["workflow_call"] == {"secrets": {"RELEASE_PLEASE_TOKEN": {"required": True}}}
    assert "workflow_dispatch" in declared
    assert "workflow_run" not in declared
    assert document["permissions"] == {"contents": "read"}
    assert document["concurrency"] == {"group": "release-please", "cancel-in-progress": False}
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


def test_release_metadata_is_never_auto_merged() -> None:
    ordinary = exactmerge_policy()["paths"]["ordinary"]
    matched = {path.relative_to(ROOT).as_posix() for pat in ordinary for path in ROOT.glob(pat)}
    assert "release-please-config.json" not in matched
    assert ".release-please-manifest.json" not in matched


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


SHARED = "mikomiel/merge-guard/actions/"


def test_a_release_starts_only_from_a_version_tag_or_by_hand_on_one() -> None:
    document = workflow("release.yml")
    assert triggers(document) == {"push": {"tags": ["v*.*.*"]}, "workflow_dispatch": None}
    assert document["concurrency"]["cancel-in-progress"] is False
    assert "secrets" not in str(document), "the release needs no stored secret, only the job token and OIDC"


def test_the_release_steps_are_the_shared_actions_at_one_commit() -> None:
    """ExactMerge owns and tests the steps. What can go wrong here is the wiring."""
    jobs = workflow("release.yml")["jobs"]
    commits = set()
    for name, action in (
        ("verify", "release-verify"),
        ("python", "release-python"),
        ("image", "release-image"),
        ("finalize", "release-finalize"),
    ):
        # One action and nothing else: no repository step shares the grants of these jobs.
        (step,) = jobs[name]["steps"]
        used, _, commit = step["uses"].partition("@")
        assert used == SHARED + action
        commits.add(commit)
    assert len(commits) == 1, "one ExactMerge release, not a mix"


def test_the_release_uploads_to_pypi_and_publishes_only_after_what_can_fail() -> None:
    jobs = workflow("release.yml")["jobs"]
    assert {name: job.get("needs") for name, job in jobs.items()} == {
        "verify": None,
        "python": "verify",
        "packages": "verify",
        "image": ["verify", "python", "packages"],
        "pypi": ["python", "packages", "image"],
        "finalize": ["verify", "python", "packages", "image", "pypi"],
    }
    for name, job in jobs.items():
        assert job["runs-on"] == DEFAULT_RUNNER, name
        # A condition or a tolerated failure would let a later job run after a failed one.
        for item in (job, *job["steps"]):
            assert "if" not in item and "continue-on-error" not in item, name


def test_each_release_job_holds_only_the_permissions_it_needs() -> None:
    document = workflow("release.yml")
    assert document["permissions"] == {}
    read = {"contents": "read"}
    attest = {"id-token": "write", "attestations": "write"}
    assert {name: job["permissions"] for name, job in document["jobs"].items()} == {
        "verify": read,
        "python": read,
        "packages": read,
        "image": {**read, "packages": "write", **attest},
        "pypi": {"id-token": "write"},
        "finalize": {"contents": "write", **attest},
    }


def test_the_pypi_job_runs_no_repository_code() -> None:
    """PyPI trusts this workflow file, so the upload is a job of it that only downloads and uploads."""
    jobs = workflow("release.yml")["jobs"]
    assert jobs["pypi"]["environment"] == "pypi"
    download, upload = jobs["pypi"]["steps"]
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["with"] == {"name": "release-python", "path": "dist/"}
    assert upload["uses"].startswith("pypa/gh-action-pypi-publish@")
    # No password: trusted publishing is the only credential.
    assert upload["with"] == {"skip-existing": True}
    # `finalize` publishes the release only when PyPI serves the files of this project.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["name"]
    assert jobs["finalize"]["steps"][0]["with"] == {"pypi-project": project}


def test_uv_is_pinned_to_one_version_everywhere() -> None:
    """The workflows install the uv that the container image copies.

    CI once built and tested with one uv while the image was built with
    another; this keeps every workflow pin and the image tag on one version.
    """
    pins = {
        version
        for path in _workflow_paths()
        for version in re.findall(r"\buv==(\d+\.\d+\.\d+)\b", path.read_text(encoding="utf-8"))
    }
    (image,) = re.findall(
        r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)\b", (ROOT / "Dockerfile").read_text(encoding="utf-8")
    )
    assert pins == {image}


def test_specs_and_alerts_job_pins_tools_and_requirements_fit_strict_limit() -> None:
    """Keep specs-and-alerts tool pins intact and OpenSpec requirements within the strict 500-char limit."""
    steps = workflow("ci.yml")["jobs"]["specs-and-alerts"]["steps"]
    by_name = {step["name"]: step for step in steps if "name" in step}
    openspec = by_name["Validate OpenSpec specifications"]
    assert openspec["env"]["OPENSPEC_TELEMETRY"] == "0"
    assert (
        openspec["run"]
        == "npm exec --yes --ignore-scripts --package @fission-ai/openspec@2.4.2 -- openspec validate --all --strict"
    )
    promtool = by_name["Test Prometheus alert rules"]
    assert promtool["env"]["PROMTOOL_VERSION"] == "3.17.0"
    assert re.fullmatch(r"[0-9a-f]{64}", promtool["env"]["PROMTOOL_SHA256"])
    assert "sha256sum -c -" in promtool["run"]
    assert "promtool\" test rules deploy/observability/agent-chat-alerts.test.yml" in promtool["run"]
    specs = sorted((ROOT / "openspec" / "specs").glob("*/spec.md"))
    assert len(specs) >= 4
    too_long = [
        (spec.relative_to(ROOT).as_posix(), idx + 2, len(lines[idx + 1]))
        for spec in specs
        for lines in [spec.read_text(encoding="utf-8").splitlines()]
        for idx, line in enumerate(lines)
        if line.startswith("### Requirement:") and len(lines[idx + 1]) > 500
    ]
    assert too_long == []


def test_ci_builds_each_image_that_a_release_publishes() -> None:
    """Without this, a broken Dockerfile fails only after the release tag exists."""
    published = workflow("release.yml")["jobs"]["image"]["strategy"]["matrix"]["include"]
    steps = workflow("ci.yml")["jobs"]["build"]["steps"]
    built = re.findall(r"docker build --target (\S+)", "\n".join(step.get("run", "") for step in steps))
    assert sorted(built) == sorted(row["target"] for row in published)


@pytest.mark.parametrize(
    ("changed", "jobs"),
    [
        ("integrations/claude-code/lib/config.js", {"go", "build"}),
        ("agent_chat/client.py", {"python", "go", "build"}),
        ("agent_chat/contract.py", {"python", "go", "build"}),
        ("agent_chat/instance_client.py", {"python", "go", "build"}),
        ("agent_chat/instance_file.py", {"python", "go", "build"}),
        ("agent_chat/private_files.py", {"python", "go", "build"}),
        ("agent_chat/protocol.py", {"python", "go", "build"}),
        ("agent_chat/storage.py", {"python", "build"}),
        ("tests/agent_chat/test_worker_conformance.py", {"python", "build"}),
        ("tests/agent_chat/test_worker_e2e.py", {"python"}),
        ("Dockerfile", {"python", "build"}),
        (".dockerignore", {"python", "build"}),
        ("tests/agent_chat/test_mcp_stdio.py", {"python", "build"}),
        ("tests/agent_chat/conftest.py", {"python", "build"}),
        ("tests/agent_chat/test_mcp.py", {"python", "build"}),
        ("tests/agent_chat/test_private_files.py", {"python", "build"}),
        ("tests/agent_chat/test_producer.py", {"python", "build"}),
        ("tests/test_release_artifacts.py", {"python", "build"}),
        ("scripts/check_installed_client.py", {"python", "build"}),
    ],
)
def test_path_filter_runs_go_for_the_sources_that_go_tests_read(tmp_path: Path, changed: str, jobs: set[str]) -> None:
    """The Go tests compare `internal/local`, `internal/receiver` and `internal/wait` with JS files and
    `internal/worker` with Python modules, so a pull request that changes one of those files must run `go`.
    `build` runs the conformance tests against the packed worker program."""
    steps = workflow("ci.yml")["jobs"]["path-filter"]["steps"]
    (filter_step,) = [step for step in steps if step.get("id") == "filter"]
    repo = tmp_path / "repo"
    target = repo / changed
    target.parent.mkdir(parents=True)
    target.write_text("1\n", encoding="utf-8")
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            text=True,
            capture_output=True,
            env=git_env,
        ).stdout.strip()

    git("init")
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    target.write_text("2\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "change")
    head_sha = git("rev-parse", "HEAD")

    github_output = tmp_path / "github_output"
    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir()
    subprocess.run(
        ["bash", "-c", filter_step["run"]],
        cwd=repo,
        check=True,
        env={
            **os.environ,
            "EVENT_NAME": "pull_request",
            "BASE_SHA": base_sha,
            "HEAD_SHA": head_sha,
            "GITHUB_OUTPUT": str(github_output),
            "RUNNER_TEMP": str(runner_temp),
        },
    )
    outputs = dict(line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines())
    assert outputs == {job: str(job in jobs).lower() for job in ("python", "go", "build", "specs")}
