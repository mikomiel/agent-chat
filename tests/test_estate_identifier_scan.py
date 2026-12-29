"""The public-content scan catches lowercase and history-only values.

The scanner's file mode inspects the current tree. A value introduced in one
commit and replaced in a later one is clean there, so CI also scans the patch
stream; these tests pin both behaviors. The private-looking values are built
from pieces so this test file does not itself contain one.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_estate_identifiers.py"


def _run_scanner(
    args: list[str], cwd: Path, input_bytes: bytes | None = None, **env: str
) -> subprocess.CompletedProcess[bytes]:
    environment = {**os.environ}
    environment.pop("ESTATE_IDENTIFIERS", None)
    environment.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=input_bytes, capture_output=True, timeout=60, check=False, cwd=cwd, env=environment,
    )


def _scan_stdin(text: str) -> subprocess.CompletedProcess[str]:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        rules_path = Path(handle.name)
    try:
        completed = _run_scanner(["--stdin"], ROOT, text.encode("utf-8"), ESTATE_IDENTIFIERS=str(rules_path))
    finally:
        rules_path.unlink(missing_ok=True)
    return subprocess.CompletedProcess(
        completed.args, completed.returncode, completed.stdout.decode("utf-8"), completed.stderr.decode("utf-8")
    )


def test_a_lowercase_container_number_is_flagged() -> None:
    value = "ct" + "130"
    result = _scan_stdin(f"+host = '{value}'\n")
    assert result.returncode == 1
    assert "container-number" in result.stdout


def test_a_replaced_value_is_visible_in_the_patch_stream() -> None:
    value = "CT" + "1300"
    patch = f"-host = '{value}'\n+host = 'node-a'\n"
    result = _scan_stdin(patch)
    assert result.returncode == 1
    assert "container-number" in result.stdout


def test_clean_text_passes() -> None:
    result = _scan_stdin("+host = 'node-a'\n")
    assert result.returncode == 0
    assert "no estate identifiers found" in result.stdout


@pytest.mark.parametrize("suffix", [".LAN", ".INTRANET", ".local", ".INTERNAL"])
def test_internal_hostnames_match_case_insensitively(suffix: str) -> None:
    result = _scan_stdin(f"+host = 'node-a{suffix}'\n")
    assert result.returncode == 1
    assert "internal-hostname" in result.stdout


def test_dotenv_local_allowlist_and_url_flag() -> None:
    prose = "env" + ".local"
    assert _scan_stdin(f"load .{prose} and `{prose}` and cfg/{prose}\n").returncode == 0
    flagged = _scan_stdin(f"http://{prose}\n")
    assert flagged.returncode == 1 and "internal-hostname" in flagged.stdout


@pytest.mark.parametrize("case", ["bad-utf8-file", "dangling", "bad-utf8-stdin", "bad-utf8-name"])
def test_scan_io_and_encoding_errors_fail_closed(tmp_path: Path, case: str) -> None:
    if case == "bad-utf8-file":
        (tmp_path / "data.txt").write_bytes(b"\xff\xfe host=node-a\n")
        res = _run_scanner([], tmp_path, GIT_CEILING_DIRECTORIES=str(tmp_path))
        assert res.returncode == 2 and b"data.txt" in res.stderr and b"no estate" not in res.stdout
    elif case == "dangling":
        link = tmp_path / "dangling.txt"
        link.symlink_to(tmp_path / "missing")
        res = _run_scanner([str(link)], tmp_path, GIT_CEILING_DIRECTORIES=str(tmp_path))
        assert res.returncode == 2 and b"dangling.txt" in res.stderr
    elif case == "bad-utf8-stdin":
        res = _run_scanner(["--stdin"], tmp_path, b"\xff\xfe hello\n")
        assert res.returncode == 2 and b"stdin: cannot scan input" in res.stderr
    else:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        (tmp_path / os.fsdecode(b"bad-\xff.txt")).write_text("clean\n", encoding="utf-8")
        subprocess.run(["git", "add", "--all"], cwd=tmp_path, check=True)
        res = _run_scanner([], tmp_path)
        assert res.returncode == 2 and b"not valid UTF-8" in res.stderr


@pytest.mark.parametrize("rules_case", ["missing", "empty", "bad-utf8"])
def test_explicit_rules_errors_fail_closed(tmp_path: Path, rules_case: str) -> None:
    if rules_case == "bad-utf8":
        path = tmp_path / "rules"
        path.write_bytes(b"\xff\xfe")
        value = str(path)
    else:
        value = "" if rules_case == "empty" else str(tmp_path / "absent")
    res = _run_scanner(["--stdin"], tmp_path, b"clean\n", ESTATE_IDENTIFIERS=value)
    assert res.returncode == 2


def test_bad_cli_arguments_fail_closed(tmp_path: Path) -> None:
    assert _run_scanner(["--unknown-flag"], tmp_path).returncode == 2
    assert _run_scanner([str(tmp_path / "missing.txt")], tmp_path).returncode == 2
    assert _run_scanner(["--stdin", str(tmp_path / "a.txt")], tmp_path, b"").returncode == 2
