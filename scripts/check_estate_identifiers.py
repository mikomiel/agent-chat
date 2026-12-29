#!/usr/bin/env python3
"""Reject private estate identifiers before they reach a public repository.

A public project that grew inside a private estate leaks by accident: a host
name in a fixture, a home directory in a docstring, a container number in a
comment. This check fails on the *classes* of identifier such a leak produces,
so the rules themselves carry no private names.

Estate-specific names (client names, internal domains that look public, host
aliases) must not be committed here either. Put them, one regular expression
per line, in `.estate-identifiers` at the repository root, or name that file
with `ESTATE_IDENTIFIERS`. The file is git-ignored on purpose.

The default scan covers tracked files. `--stdin` scans a stream instead, which
is how CI reads a commit range: `git log --all --patch | ... --stdin`. That
mode catches a value that was introduced in one commit and removed in a later
one, which a tree scan cannot see.

Matching text is never printed: the report names the file (or `stdin`), the
line and the rule, so a CI log cannot become the leak it is trying to prevent.

Exit status: 0 clean, 1 findings, 2 usage or environment failure.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache"}
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".whl", ".so", ".woff", ".woff2", ".ttf", ".pyc",
}

_INTERNAL_HOSTNAME = re.compile(
    r"(?i)(?:^|[^\w.])(?:\w+/)?((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:internal|intranet|lan|local))\b"
)
_INTERNAL_HOSTNAME_ALLOWLIST = (
    re.compile(r"""(?i)(?:^|[\s"'`])env\.local$"""),
    re.compile(r"(?i)\w+/env\.local$"),
)

RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private-ipv4", re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("estate-absolute-path", re.compile(r"/(?:opt|srv|home)/[A-Za-z0-9._-]+/")),
    # Case-insensitive: a lowercase container number in a fixture is the same
    # class of value as an uppercase one, and a tree scan corrected by hand once
    # already missed the lowercase form.
    ("container-number", re.compile(r"(?i)\bct\d{2,4}\b")),
    ("internal-hostname", _INTERNAL_HOSTNAME),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
]


def _fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def _decode_path(path: Path) -> str:
    return os.fsencode(path).decode("utf-8")


def extra_rules() -> list[tuple[str, re.Pattern[str]]]:
    explicit = "ESTATE_IDENTIFIERS" in os.environ
    name = os.environ["ESTATE_IDENTIFIERS"] if explicit else ".estate-identifiers"
    if explicit and not name:
        _fail("ESTATE_IDENTIFIERS is set to an empty path")
    path = Path(name)
    if not path.exists():
        if explicit:
            _fail(f"{path}: ESTATE_IDENTIFIERS file does not exist")
        return []
    if not path.is_file():
        _fail(f"{path}: rules path is not a regular file")
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"{path}: cannot read rules file: {exc}")
    rules: list[tuple[str, re.Pattern[str]]] = []
    for index, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            rules.append((f"private-rule-{index}", re.compile(line)))
        except re.error as exc:
            _fail(f"{path}: {index}: unusable regular expression: {exc}")
    return rules


def _walk_files() -> list[Path]:
    found: list[Path] = []
    for current, dirs, files in os.walk(".", onerror=lambda exc: _fail(f"cannot traverse repository tree: {exc}")):
        dirs[:] = sorted(name for name in dirs if name not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(current, name)
            try:
                _decode_path(path)
            except UnicodeDecodeError as exc:
                _fail(f"filename is not valid UTF-8: {exc}")
            found.append(path)
    return found


def tracked_files() -> list[Path]:
    try:
        raw = subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return _walk_files()
    try:
        files = [Path(entry.decode("utf-8")) for entry in raw.split(b"\0") if entry]
    except UnicodeDecodeError as exc:
        _fail(f"tracked filename is not valid UTF-8: {exc}")
    return files or _walk_files()


def _matches(name: str, pattern: re.Pattern[str], line: str) -> bool:
    if name != "internal-hostname":
        return pattern.search(line) is not None
    return any(
        not any(allow.search(match.group(0)) for allow in _INTERNAL_HOSTNAME_ALLOWLIST)
        for match in pattern.finditer(line)
    )


def _scan_lines(lines: list[str], rules: list[tuple[str, re.Pattern[str]]], label: str) -> int:
    findings = 0
    for number, line in enumerate(lines, 1):
        for name, pattern in rules:
            if _matches(name, pattern, line):
                print(f"{label}:{number}: {name}")
                findings += 1
    return findings


def _scan_files(paths: list[Path], rules: list[tuple[str, re.Pattern[str]]], *, explicit: bool) -> tuple[int, int]:
    findings = errors = 0
    for path in paths:
        try:
            label = _decode_path(path)
        except UnicodeDecodeError as exc:
            print(f"filename is not valid UTF-8: {exc}", file=sys.stderr)
            errors += 1
            continue
        if not explicit and (path.suffix.lower() in SKIP_SUFFIXES or set(path.parts) & SKIP_DIRS):
            continue
        try:
            if explicit and not path.is_file():
                raise FileNotFoundError("path does not exist or is not a regular file")
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"{label}: cannot scan file: {exc}", file=sys.stderr)
            errors += 1
            continue
        findings += _scan_lines(text.splitlines(), rules, label)
    return findings, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stdin", action="store_true", help="scan UTF-8 text from standard input")
    parser.add_argument("paths", nargs="*", type=Path, help="explicit files to scan instead of tracked files")
    args = parser.parse_args(argv)
    if args.stdin and args.paths:
        parser.error("--stdin cannot be combined with explicit file paths")
    rules = RULES + extra_rules()
    errors = 0
    if args.stdin:
        try:
            text = sys.stdin.buffer.read().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"stdin: cannot scan input: {exc}", file=sys.stderr)
            return 2
        findings = _scan_lines(text.splitlines(), rules, "stdin")
    else:
        findings, errors = _scan_files(args.paths or tracked_files(), rules, explicit=bool(args.paths))
    if findings:
        print(f"{findings} finding(s); this content must not be public", file=sys.stderr)
    if errors:
        print(f"{errors} error(s); scan incomplete", file=sys.stderr)
        return 2
    if findings:
        return 1
    print("no estate identifiers found")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
