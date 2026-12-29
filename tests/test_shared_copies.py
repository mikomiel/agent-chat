"""The packages' byte-identical copies of ``integrations/shared/``, and the lib files that are not shared yet.

A package has no install step, so a shared module lives once in ``integrations/shared/`` and each package ships a
byte-identical copy in ``lib/``. ``MANIFEST`` lists each module and its copies. A ``lib/`` file name that two or more
packages ship must be in ``MANIFEST`` or in ``EXEMPT`` with the reason it is not shared. Moving a module into
``shared/`` is then two one-line edits: delete its ``EXEMPT`` row, add its ``MANIFEST`` row.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INTEGRATIONS = ROOT / "integrations"
SHARED = INTEGRATIONS / "shared"
PACKAGES = sorted(path.parent.name for path in INTEGRATIONS.glob("*/package.json"))

# A source in integrations/shared/ and the packages that ship a byte-identical lib/<source>.
MANIFEST = {
    "notice.js": ["antigravity", "claude-code", "codex", "deepseek", "opencode", "pi"],
    "receipts.js": ["claude-code", "codex", "deepseek", "pi"],
    "reservation.js": ["antigravity", "claude-code", "deepseek", "pi"],
    "worker-core.js": ["antigravity", "claude-code", "codex", "deepseek", "opencode", "pi"],
    "config-core.js": ["antigravity", "claude-code", "codex", "deepseek", "opencode", "pi"],
    "policy.js": ["antigravity", "claude-code", "codex", "deepseek", "opencode", "pi"],
    "boot.js": ["antigravity", "claude-code", "codex", "deepseek", "opencode", "pi"],
    "ipc-core.js": ["antigravity", "claude-code", "codex"],
    "process.js": ["antigravity", "claude-code", "codex"],
    "trust.js": ["codex"],
}
# A package that ships no copy of a shared source, and why.
NO_COPY = {
    ("receipts.js", "antigravity"): "shows no sender receipts",
    ("receipts.js", "opencode"): "shows no sender receipts; its worker only lists receipts as a keepalive",
    ("reservation.js", "codex"): "a hook counts the monotonic clock; a wake, the larger of it and the wall clock",
    ("reservation.js", "opencode"): "counts the reservation on the monotonic clock",
    ("ipc-core.js", "deepseek"): "runs in the harness process, with no receiver socket",
    ("ipc-core.js", "opencode"): "runs in the harness process, with no receiver socket",
    ("ipc-core.js", "pi"): "runs in the harness process, with no receiver socket",
    ("process.js", "deepseek"): "runs in the harness process, with no owner process to watch",
    ("process.js", "opencode"): "runs in the harness process, with no owner process to watch",
    ("process.js", "pi"): "runs in the harness process, with no owner process to watch",
    ("trust.js", "antigravity"): "adopts shared trust checks with its canonical directory callers in a follow-up",
    ("trust.js", "claude-code"): "adopts shared trust checks with its canonical directory callers in a follow-up",
    ("trust.js", "deepseek"): "runs in the harness process, with no receiver socket",
    ("trust.js", "opencode"): "runs in the harness process, with no receiver socket",
    ("trust.js", "pi"): "runs in the harness process, with no receiver socket",
}
# The other files in integrations/shared/: the suites that each package's tests run. They are never copied.
SUPPORT = {
    "boot-suite.mjs",
    "config-suite.mjs",
    "ipc-suite.mjs",
    "notice-suite.mjs",
    "policy-suite.mjs",
    "worker-suite.mjs",
}
# A lib/ file name that two or more packages ship and that is not shared, and why.
EXEMPT = {
    "channel.js": "per-package constants (harness limits; Codex also holds its wake text)",
    "config.js": "names the variable and keeps the delegated-child opt-out over lib/config-core.js",
    "delivery.js": "package-specific host integration",
    "hook.js": "package-specific host integration",
    "ipc.js": "names the paths and keeps the directory check, path limit and trust rule over lib/ipc-core.js",
    "lifecycle.js": "package-specific host integration",
    "receiver.js": "package-specific host integration",
    "worker.js": "fixes the package's harness name over lib/worker-core.js; opencode's also narrows its operations",
}
# npm reads bundledDependencies as bundleDependencies.
DEPENDENCY_FIELDS = set(
    "dependencies devDependencies peerDependencies optionalDependencies bundleDependencies bundledDependencies".split()
)
PAIRS = sorted((name, package) for name in MANIFEST for package in PACKAGES)


def lib_files() -> dict[str, list[str]]:
    """Each name directly under a package's lib/, with the packages that have it."""
    found: dict[str, list[str]] = {}
    for package in PACKAGES:
        for entry in (INTEGRATIONS / package / "lib").iterdir():
            found.setdefault(entry.name, []).append(package)
    return found


LIB_FILES = lib_files()
DUPLICATED = sorted(name for name, packages in LIB_FILES.items() if len(packages) > 1)


@pytest.mark.parametrize(("name", "package"), PAIRS, ids=[f"{name}:{package}" for name, package in PAIRS])
def test_a_package_ships_a_byte_identical_copy_or_is_listed_without_one(name: str, package: str) -> None:
    copy = INTEGRATIONS / package / "lib" / name
    fix = f"copy integrations/shared/{name} over integrations/{package}/lib/{name}"
    if (name, package) in NO_COPY:
        assert not copy.exists() and not copy.is_symlink(), (
            f"integrations/{package}/lib/{name} exists, but NO_COPY says the package ships none: "
            "delete the file, or list the package in MANIFEST and drop its NO_COPY row"
        )
        return
    assert package in MANIFEST[name], f"integrations/{package} is in neither MANIFEST[{name!r}] nor NO_COPY: add it"
    assert copy.is_file() and not copy.is_symlink(), f"the copy is missing or is a link: {fix}"
    assert copy.read_bytes() == (SHARED / name).read_bytes(), f"the copy differs: {fix}"


def test_the_manifest_names_only_real_packages() -> None:
    named = {package for packages in MANIFEST.values() for package in packages} | {package for _, package in NO_COPY}
    assert named <= set(PACKAGES), f"MANIFEST or NO_COPY names {sorted(named - set(PACKAGES))}, which is not a package"
    unknown = sorted({name for name, _ in NO_COPY} - set(MANIFEST))
    assert not unknown, f"NO_COPY names {unknown}, which is not in MANIFEST: fix the name or drop the row"
    both = sorted((name, package) for name, package in NO_COPY if package in MANIFEST.get(name, []))
    assert not both, f"{both} are in MANIFEST and in NO_COPY: keep one"
    reasons = [*NO_COPY.values(), *EXEMPT.values()]
    assert all(reason.strip() for reason in reasons), "every NO_COPY and EXEMPT row needs a reason"


def test_shared_holds_only_manifest_sources_and_support_files() -> None:
    on_disk = {path.name for path in SHARED.iterdir()}
    listed = set(MANIFEST) | SUPPORT
    assert on_disk == listed, (
        f"integrations/shared/ holds unlisted {sorted(on_disk - listed)} and lacks listed {sorted(listed - on_disk)}: "
        "add a new file to MANIFEST (with its copies) or SUPPORT, and drop the row of a file that is gone"
    )


RUN_TIME_LOAD = re.compile(r"\b(?:import|require)\s*\(")
# A one-line static load: `import a from "x"`, `import { a } from "x"`, `export * from "x"`, or `import "x"`.
FROM_LOAD = re.compile(r"""\b(?:import|export)\b[^"'`;()=\n]*?\bfrom[ \t]*(["'])(.*?)\1""")
BARE_LOAD = re.compile(r"""\bimport[ \t]*(["'])(.*?)\1""")
IMPORT_LINE = re.compile(r"^[ \t]*(import)\b(?![ \t]*[.(])", re.MULTILINE)  # not import.meta, not import(
FROM_STRING = re.compile(r"""\bfrom\s*["']""")


def refused_loads(source: str) -> list[str]:
    """Why a source could not run from a package directory alone; empty when it can.

    The word "import" in prose is fine. An import over several lines, or a ``from "x"`` outside a one-line import or
    export, is refused: this check cannot classify it.
    """
    refused = [f"{match.group()} loads at run time" for match in RUN_TIME_LOAD.finditer(source)]
    loads = [match for pattern in (FROM_LOAD, BARE_LOAD) for match in pattern.finditer(source)]
    for load in loads:
        if not load[2].startswith(("node:", "./", "../")):
            refused.append(f"imports {load[2]!r}, which is not node: or relative")
    parsed = {load.start() for load in loads}
    for line in IMPORT_LINE.finditer(source):
        start = line.start(1)
        if start not in parsed:
            refused.append(f"has an import line it cannot parse: {source[start:].splitlines()[0]!r}")
    if len(FROM_STRING.findall(source)) != len(FROM_LOAD.findall(source)):
        refused.append('has a from "..." outside a one-line import or export')
    return refused


@pytest.mark.parametrize("name", sorted(MANIFEST))
def test_a_shared_source_loads_only_node_modules_and_relative_files(name: str) -> None:
    refused = refused_loads((SHARED / name).read_text(encoding="utf-8"))
    assert not refused, (
        f"integrations/shared/{name} {refused}: a package has no install step, so use one-line static imports of "
        "node: modules or ./ and ../ files, never import() or require(), in the source and in every copy"
    )


@pytest.mark.parametrize(
    ("source", "allowed"),
    [
        ('import { a } from "node:fs"', True),
        ('import "../c.js"', True),
        ('export * from "./d.js"', True),
        ("// Nothing starts on import.", True),
        ("const here = import.meta.url", True),
        ('import x from "fs"', False),
        ('import "left-pad"', False),
        ('export * from "pkg"', False),
        ('await import("./a.js")', False),
        ('require("node:fs")', False),
        ('import {\n  a,\n} from "node:fs"', False),
        ('export {\n  a,\n} from "pkg"', False),
    ],
)
def test_the_load_rule_accepts_what_a_package_carries_and_refuses_the_rest(source: str, allowed: bool) -> None:
    assert (refused_loads(source) == []) is allowed


def package_json(package: str) -> dict:
    return json.loads((INTEGRATIONS / package / "package.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("package", PACKAGES)
def test_a_package_declares_no_dependency(package: str) -> None:
    found = sorted(DEPENDENCY_FIELDS & package_json(package).keys())
    assert not found, f"integrations/{package}/package.json declares {found}: a package has no install step, drop them"


@pytest.mark.parametrize("package", PACKAGES)
def test_a_package_is_an_es_module_package(package: str) -> None:
    assert package_json(package).get("type") == "module", f'integrations/{package}/package.json needs "type": "module"'


@pytest.mark.parametrize("package", PACKAGES)
def test_a_package_tests_itself_with_node_test(package: str) -> None:
    command = package_json(package).get("scripts", {}).get("test")
    assert command == "node --test", f'integrations/{package}/package.json needs "scripts.test": "node --test"'


@pytest.mark.parametrize("name", DUPLICATED)
def test_a_lib_file_in_two_packages_is_shared_or_exempt(name: str) -> None:
    assert name in MANIFEST or name in EXEMPT, (
        f"lib/{name} is in {LIB_FILES[name]} and is neither shared nor exempt: move it to integrations/shared/ "
        "with a MANIFEST row, or add an EXEMPT row with a one-line reason"
    )


@pytest.mark.parametrize("name", sorted(EXEMPT))
def test_an_exemption_is_still_a_duplicated_file_that_is_not_shared(name: str) -> None:
    assert len(LIB_FILES.get(name, [])) > 1 and name not in MANIFEST, (
        f"EXEMPT lists {name}, but it is no longer in two or more packages' lib/ or is now shared: delete the row"
    )
