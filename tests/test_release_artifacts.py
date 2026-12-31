"""Every harness package is released at the product version, with the same rule.

``integrations/<harness>/`` is a self-contained package directory with
``package.json`` at its root, and every such directory ships at the version in
``pyproject.toml``. These tests enumerate the directories, so a package that
someone adds later is held to the rule without an edit here. They use no
network, no real ``npm`` or ``go`` and no build. Most read files or archives that the
tests write themselves, and the packing tests run ``pack`` against a stand-in
``npm`` that records what it was asked to pack. One group runs the install
block of ``integrations/README.md`` with ``bash``, ``curl`` (over ``file://``),
``tar`` and ``sha256sum``, or ``shasum`` on macOS, and is skipped when one of
them is missing.
``scripts/check_release_artifacts.py`` proves the built artifacts, and the
release workflow runs it.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import textwrap
import tomllib
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import yaml
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
INTEGRATIONS = ROOT / "integrations"
WORKFLOWS = ROOT / ".github" / "workflows"
PROJECT_VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
INSTALL_SECTION = "## Install a pinned release"


def load_script():
    path = ROOT / "scripts" / "check_release_artifacts.py"
    spec = importlib.util.spec_from_file_location("agent_chat_check_release_artifacts", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = load_script()
PACKAGES = script.package_directories(ROOT)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def release_please_entries() -> list[dict]:
    config = read_json(ROOT / "release-please-config.json")
    return config["packages"]["."]["extra-files"]


def glob_pattern(glob: str) -> re.Pattern[str]:
    """The release-please glob dialect used here: ``*`` stays inside one path segment.

    release-please matches with minimatch, where a leading ``*`` does not match
    a name that starts with a dot. Any other glob character is refused rather
    than guessed, so this test cannot report coverage that release-please would
    not give.
    """
    assert not re.search(r"[\[\]{}?!]|\*\*", glob), f"a glob form this test does not model: {glob}"
    segments = []
    for segment in glob.split("/"):
        parts = [re.escape(part) for part in segment.split("*")]
        segments.append(("(?!\\.)" if segment.startswith("*") else "") + "[^/]*".join(parts))
    return re.compile("/".join(segments))


def bumps_version(entry: dict, relative: str) -> bool:
    if entry.get("type") != "json" or entry.get("jsonpath") != "$.version":
        return False
    if entry["path"] == relative:
        return True
    return bool(entry.get("glob")) and glob_pattern(entry["path"]).fullmatch(relative) is not None


def covered(relative: str) -> bool:
    return any(bumps_version(entry, relative) for entry in release_please_entries())


def package_readme(package: Path) -> str:
    return (package / "README.md").read_text(encoding="utf-8")


def test_the_integrations_directory_holds_packages() -> None:
    """A parametrized test over no directory would be skipped, which proves nothing."""
    assert {path.name for path in PACKAGES} >= {"pi", "deepseek", "claude-code"}


def test_release_please_bumps_the_uv_lock_and_the_integration_manifests() -> None:
    """The whole list is pinned: the uv.lock entry unchanged, the four directory globs, then the deploy files.

    A glob names every package directory, so a new harness needs no edit here or
    in the config. ``path`` is matched against the target branch's tree by
    release-please itself, and ``test_every_package_version_is_bumped_by_release_please``
    proves each directory is matched.
    """
    assert release_please_entries() == [
        {
            "type": "toml",
            "path": "uv.lock",
            "jsonpath": "$.package[?(@.name.value=='sessionyard')].version",
        },
        {"type": "json", "path": ".claude-plugin/marketplace.json", "jsonpath": "$.plugins[0].source.url"},
        {"type": "json", "path": "integrations/*/package.json", "glob": True, "jsonpath": "$.version"},
        {"type": "json", "path": "integrations/*/.claude-plugin/plugin.json", "glob": True, "jsonpath": "$.version"},
        {"type": "json", "path": "integrations/*/.codex-plugin/plugin.json", "glob": True, "jsonpath": "$.version"},
        {"type": "json", "path": "integrations/*/plugin.json", "glob": True, "jsonpath": "$.version"},
        {"type": "generic", "path": "deploy/.env.example"},
        {"type": "generic", "path": "deploy/trial/compose.yaml"},
        {"type": "generic", "path": "deploy/podman/*.container", "glob": True},
    ]


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_every_directory_is_a_package_at_the_product_version(package: Path) -> None:
    manifest = read_json(package / "package.json")
    assert manifest["name"] == f"sessionyard-{package.name}", "npm pack names the release asset after the package name"
    assert manifest["version"] == PROJECT_VERSION
    assert manifest["private"] is True, "publishing to npm is a separate decision"
    assert manifest["engines"]["node"].startswith(">=")


def test_the_release_please_coverage_check_can_fail() -> None:
    """The glob model must refuse what release-please would not bump, or coverage proves nothing."""
    entry = {"type": "json", "path": "integrations/*/package.json", "glob": True, "jsonpath": "$.version"}
    assert bumps_version(entry, "integrations/codex/package.json")
    assert not bumps_version(entry, "integrations/codex/nested/package.json")
    assert not bumps_version(entry, "integrations/.hidden/package.json")
    assert not bumps_version(entry, "integrations/codex/package-lock.json")
    assert not bumps_version({**entry, "glob": False}, "integrations/codex/package.json")
    assert not bumps_version({**entry, "jsonpath": "$.name"}, "integrations/codex/package.json")
    assert not bumps_version({**entry, "type": "toml"}, "integrations/codex/package.json")
    assert bumps_version(
        {**entry, "path": "integrations/codex/package.json", "glob": False}, "integrations/codex/package.json"
    )


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_every_package_version_is_bumped_by_release_please(package: Path) -> None:
    assert covered(f"integrations/{package.name}/package.json")


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_files_allowlist_ships_everything_but_the_tests(package: Path) -> None:
    """Without ``files`` npm packs the tests; with a stale one it drops a new directory."""
    files = read_json(package / "package.json")["files"]
    assert files and all(isinstance(entry, str) for entry in files)
    names = {entry.rstrip("/") for entry in files}
    assert "README.md" in names
    for name in names:
        assert (package / name).exists(), f"files lists {name}, which is not in the package"
        assert name.split("/")[0] not in {"test", "tests", "node_modules"}
    top_level = {path.name for path in package.iterdir()} - {"package.json", "test", "node_modules"}
    assert top_level <= names, f"top-level paths missing from files: {sorted(top_level - names)}"


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_a_package_directory_holds_no_license_of_its_own(package: Path) -> None:
    """The pack step puts the one repository LICENSE into every tarball; a second copy would be shadowed."""
    own = [path.name for path in package.iterdir() if re.match(r"licen[cs]e", path.name, re.IGNORECASE)]
    assert own == []


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_each_package_reads_the_shared_opt_out_and_one_documented_config_variable(package: Path) -> None:
    config = (package / "lib" / "config.js").read_text(encoding="utf-8")
    assert "AGENT_CHAT_DELEGATED_CHILD" in config
    (variable,) = set(re.findall(r"AGENT_CHAT_[A-Z0-9]+_CONFIG", config))
    assert variable in package_readme(package)
    overview = (INTEGRATIONS / "README.md").read_text(encoding="utf-8")
    assert variable in overview, "the per-harness variable table in integrations/README.md lists it"
    assert "AGENT_CHAT_DELEGATED_CHILD" in overview


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_each_package_readme_names_its_release_asset_and_points_at_the_install_steps(package: Path) -> None:
    readme = package_readme(package)
    assert f"sessionyard-{package.name}-<version>.tgz" in readme
    # An absolute link: the tarball ships only the package README.
    guide = "https://github.com/mikomiel/sessionyard/blob/main/integrations/README.md"
    assert f"{guide}#install-a-pinned-release" in readme


class RenderedTargets(HTMLParser):
    """The ``href`` of each ``a`` and the ``src`` of each ``img`` in rendered HTML."""

    WANTED = {"a": "href", "img": "src"}

    def __init__(self) -> None:
        super().__init__()
        self.targets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.targets.extend(value for name, value in attrs if name == self.WANTED.get(tag) and value is not None)

    handle_startendtag = handle_starttag


def link_targets(text: str) -> list[str]:
    """Every link and image target in ``text`` as a CommonMark renderer with tables renders it.

    Reading the rendered HTML, not the parse tree, takes raw HTML links in and leaves out a link that only
    becomes text, such as one inside an image description.
    """
    parser = RenderedTargets()
    parser.feed(MarkdownIt("commonmark").enable("table").render(text))
    parser.close()
    return parser.targets


def climbs_out(path: str) -> bool:
    """Whether a relative path goes above its starting directory at any step, even to come back."""
    depth = 0
    for segment in path.split("/"):
        depth += -1 if segment == ".." else 0 if segment in {"", "."} else 1
        if depth < 0:
            return True
    return False


def shipped_tree(package: Path, destination: Path) -> Path:
    """The package as its tarball holds it, by the release check's own rule.

    ``check_tarball`` expects the tracked files of the package minus ``test/``, plus the repository ``LICENSE``
    that the pack step adds. Each is a regular file; nothing is followed, and every target stays in ``destination``.
    """
    # The pack step's own refusal: a link anywhere in the package, a linked directory included, stops it.
    script.refuse_special_files(package)
    prefix = f"{script.INTEGRATIONS}/{package.name}/"
    names = [
        name[len(prefix) :]
        for name in script.tracked_integration_files(ROOT)
        if name.startswith(prefix) and not name[len(prefix) :].startswith(script.UNSHIPPED_DIRECTORY)
    ]
    sources = {name: package / name for name in names} | {script.LICENSE: ROOT / script.LICENSE}
    for name, source in sources.items():
        script.require_regular(source)
        target = destination / name
        assert target.resolve().is_relative_to(destination.resolve()), name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return destination


def dead_links(tree: Path, text: str) -> list[str]:
    """Relative link targets in ``text`` that the extracted package ``tree`` cannot follow.

    The tarball holds the package under its own top directory, so a target may not leave the package at any step or
    name the package directory itself. The raw path goes to the file system of the shipped tree, not to ``pathlib``,
    which would drop a trailing slash or fold ``config.js/..`` or ``test/..`` that the tarball cannot follow.
    """
    dead = []
    for link in link_targets(text):
        # Split the URL first and decode only its path: an encoded `#` or `?` is part of the file name.
        parts = urlsplit(link)
        if parts.scheme or parts.netloc or not parts.path:
            continue
        path = unquote(parts.path)
        if (
            path.startswith("/")
            or climbs_out(path)
            or os.path.normpath(path) == "."
            or not os.path.exists(os.path.join(tree, path))
        ):
            dead.append(link)
    return dead


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_each_package_readme_links_by_relative_path_only_to_files_it_ships(package: Path, tmp_path: Path) -> None:
    """The tarball holds only the package; a relative link to anything else is dead there."""
    assert dead_links(shipped_tree(package, tmp_path / "package"), package_readme(package)) == []


def test_the_link_check_finds_each_kind_of_dead_link(tmp_path: Path) -> None:
    """A check that passes every README must still be able to fail."""
    package = shipped_tree(INTEGRATIONS / "pi", tmp_path / "package")
    live = (
        "[license](LICENSE) "
        "[a](lib/config.js) [b](lib/config.js#L1) [c](#configure) [d](https://example.com/x) [e](README.md)\n"
        '[f](lib/config.js "see [g](../README.md)")\n'
        "[h](lib/config.js?raw=1) [i](lib/con%66ig.js) [j](lib/) [k](lib/../README.md)\n"
        "![See [overview](../README.md)](lib/config.js)\n"
    )
    # A link inside a title is title text, not a link.
    expected = ["LICENSE", "lib/config.js", "lib/config.js#L1", "#configure", "https://example.com/x", "README.md"]
    expected += ["lib/config.js", "lib/config.js?raw=1", "lib/con%66ig.js", "lib/", "lib/../README.md"]
    expected.append("lib/config.js")
    assert sorted(link_targets(live)) == sorted(expected)
    assert dead_links(package, live) == []
    dead = {
        "a parent file": "[x](../README.md#notice-contract)",
        "the repository root": "[x](../../README.md)",
        "a missing file in a shipped directory": "[x](lib/notcie.js)",
        "a file the package does not ship": "[x](test/config.test.js)",
        "an angle-bracket target": "[x](<../README.md>)",
        "a titled link": '[x](../README.md "overview")',
        "a link with a single-quoted title": "[x](../README.md 'overview')",
        "a link with a parenthesized title": "[x](../README.md (overview))",
        "the package directory itself": "[x](./)",
        "a reference link": "[x][r]\n\n[r]: ../README.md",
        "a reference link in angle brackets": "[x][r]\n\n[r]: <../README.md>",
        "a reference link in a block quote": "> [x][r]\n>\n> [r]: ../README.md",
        "a link in a table cell": "| a |\n|---|\n| [x](../README.md) |",
        "an image": "![x](../logo.png)",
        "a raw HTML link": '<a href="../README.md">x</a>',
        "a raw HTML image": '<p><img src="../logo.png" alt="x"></p>',
        "an encoded number sign, which is part of the file name": "[x](lib/config.js%23missing)",
        "a file with a trailing slash": "[x](lib/config.js/)",
        "the parent of a file": "[x](lib/config.js/..)",
        "a path that leaves the package and comes back": "[x](../pi/lib/config.js)",
        "an absolute path": "[x](/integrations/pi/lib/config.js)",
        "a path through a directory the package does not ship": "[x](test/../README.md)",
    }
    for name, text in dead.items():
        assert dead_links(package, text + "\n") != [], name


def test_the_overview_documents_the_install_by_version_steps_and_the_compatibility_rule() -> None:
    overview = (INTEGRATIONS / "README.md").read_text(encoding="utf-8")
    assert INSTALL_SECTION in overview
    assert "SHA256SUMS" in overview
    # The guide checks one named line and extracts only after that passes.
    assert "--ignore-missing" not in overview
    assert "sha256sum --check --strict asset.sha256" in overview
    assert "tested only with the core of the same version" in overview


@pytest.mark.parametrize(
    "package",
    [path for path in PACKAGES if (path / ".claude-plugin" / "plugin.json").is_file()],
    ids=lambda path: path.name,
)
def test_a_claude_plugin_is_at_the_package_version_and_listed_in_the_marketplace(package: Path) -> None:
    plugin = read_json(package / ".claude-plugin" / "plugin.json")
    assert plugin["version"] == read_json(package / "package.json")["version"]
    assert covered(f"integrations/{package.name}/.claude-plugin/plugin.json")
    marketplace = read_json(ROOT / ".claude-plugin" / "marketplace.json")
    (entry,) = [item for item in marketplace["plugins"] if item["name"] == plugin["name"]]
    asset = script.ARCHIVES[package.name]
    # The asset of the release of this version. No checksum: the archive is built from the tag that holds this
    # file, and a published release of the repository is immutable.
    assert entry["source"] == {
        "source": "archive",
        "url": f"https://github.com/mikomiel/sessionyard/releases/download/v{PROJECT_VERSION}/{asset}",
    }
    # plugin.json wins when both set a version, and `claude plugin validate` warns.
    assert "version" not in entry


@pytest.mark.parametrize(
    "package",
    [path for path in PACKAGES if (path / ".codex-plugin" / "plugin.json").is_file()],
    ids=lambda path: path.name,
)
def test_a_codex_plugin_is_at_the_package_version_and_bumped_by_release_please(package: Path) -> None:
    plugin = read_json(package / ".codex-plugin" / "plugin.json")
    assert plugin["version"] == read_json(package / "package.json")["version"]
    assert covered(f"integrations/{package.name}/.codex-plugin/plugin.json")


@pytest.mark.parametrize(
    "package",
    [path for path in PACKAGES if (path / "plugin.json").is_file()],
    ids=lambda path: path.name,
)
def test_a_root_plugin_manifest_is_at_the_package_version_and_bumped_by_release_please(package: Path) -> None:
    assert read_json(package / "plugin.json")["version"] == read_json(package / "package.json")["version"]
    assert covered(f"integrations/{package.name}/plugin.json")


def test_the_marketplace_is_a_valid_catalog_of_release_archives() -> None:
    marketplace = read_json(ROOT / ".claude-plugin" / "marketplace.json")
    assert marketplace["name"] == "sessionyard"
    assert marketplace["owner"]["name"]
    names = [entry["name"] for entry in marketplace["plugins"]]
    assert names and len(names) == len(set(names))
    archived = [read_json(INTEGRATIONS / harness / ".claude-plugin" / "plugin.json") for harness in script.ARCHIVES]
    assert sorted(names) == sorted(manifest["name"] for manifest in archived)
    # release-please rewrites the version of the first entry only, so a second one needs its own extra-files row.
    assert len(names) == 1


def test_release_please_leaves_a_draft_and_its_tag() -> None:
    """Immutable releases: a published release accepts no asset, and a draft alone creates no tag to push."""
    config = read_json(ROOT / "release-please-config.json")
    for scope in (config, *config["packages"].values()):
        assert scope.get("draft", True) is True
        assert scope.get("force-tag-creation", True) is True
        assert "skip-github-release" not in scope
    assert config["draft"] is True
    assert config["force-tag-creation"] is True
    # release.yml starts only on vX.Y.Z, and a breaking change below 1.0 must not make 1.0.0.
    assert config["include-component-in-tag"] is False
    assert config["bump-minor-pre-major"] is True


def test_the_release_packs_every_directory_through_the_checked_command() -> None:
    document = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    steps = document["jobs"]["packages"]["steps"]
    runs = [step["run"] for step in steps if "run" in step]
    # One command packs and verifies. Release-finalize owns SHA256SUMS and release-python uploads the distributions.
    assert runs == [
        "python -m pip install --disable-pip-version-check uv==0.14.0",
        "uv build --out-dir dist\npython -I scripts/check_release_artifacts.py --pack dist\n",
        "rm dist/SHA256SUMS dist/*.whl dist/*.tar.gz dist/.gitignore",
    ]
    checkout, upload = steps[0], steps[-1]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    assert upload["uses"].startswith("actions/upload-artifact@")
    # release-finalize attaches only the artifacts whose name starts with `release-`.
    assert upload["with"]["name"].startswith("release-")
    assert upload["with"]["path"] == "dist/"
    assert upload["with"]["if-no-files-found"] == "error"
    # uv build writes a .gitignore into its output directory; an un-ignored path would leak into the sdist.
    assert subprocess.run(["git", "check-ignore", "-q", "dist/.gitignore"], cwd=ROOT, check=False).returncode == 0


# The artifact checker, against archives built here. A check that cannot fail proves nothing.

VERSION = "1.2.3"
HARNESSES = ("alpha", "beta")
LICENSE_TEXT = "the repository licence\n"


def write_tarball(path: Path, members: dict[str, str]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, text in members.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def tracked_files(harness: str) -> list[str]:
    return [
        f"integrations/{harness}/{name}" for name in ("package.json", "README.md", "lib/config.js", "test/a.test.js")
    ]


def tarball_members(harness: str, version: str = VERSION) -> dict[str, str]:
    package = {"name": f"sessionyard-{harness}", "version": version, "main": "./lib/config.js"}
    return {
        "package/package.json": json.dumps(package),
        "package/README.md": "readme",
        "package/lib/config.js": "export {}",
        "package/LICENSE": LICENSE_TEXT,
    }


def write_sums(dist: Path) -> None:
    lines = [f"{script.sha256(path)}  {path.name}\n" for path in sorted(dist.glob("*.tgz"))]
    (dist / script.SUMS).write_text("".join(lines), encoding="utf-8")


def write_source_package(root: Path, harness: str) -> None:
    base = root / "integrations" / harness
    for member, text in tarball_members(harness).items():
        if member == "package/LICENSE":
            continue
        target = base / member.removeprefix("package/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


@pytest.fixture
def release(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    root, dist = tmp_path / "root", tmp_path / "dist"
    dist.mkdir()
    root.mkdir()
    (root / "LICENSE").write_text(LICENSE_TEXT, encoding="utf-8")
    tracked: list[str] = []
    for harness in HARNESSES:
        write_source_package(root, harness)
        write_tarball(dist / script.tarball_name(harness, VERSION), tarball_members(harness))
        tracked.extend(tracked_files(harness))
    write_sums(dist)
    return root, dist, tracked


def problems(release: tuple[Path, Path, list[str]]) -> list[str]:
    root, dist, tracked = release
    return script.check_tarballs(root, dist, VERSION, tracked)


def test_a_complete_set_of_tarballs_passes(release: tuple[Path, Path, list[str]]) -> None:
    assert problems(release) == []


def test_a_source_only_directory_is_not_a_package(release: tuple[Path, Path, list[str]]) -> None:
    root, _, _ = release
    (root / "integrations" / "shared").mkdir()
    assert problems(release) == []
    (root / "integrations" / "gamma").mkdir()
    assert any("integrations/gamma: no package.json" in error for error in problems(release))


@pytest.mark.parametrize("name", sorted(script.SOURCE_ONLY))
def test_the_source_only_directory_holds_no_package(name: str) -> None:
    assert (INTEGRATIONS / name).is_dir(), "drop the exception once the directory is gone"
    assert not (INTEGRATIONS / name / "package.json").exists()


def test_a_directory_without_a_tarball_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    (dist / script.tarball_name("beta", VERSION)).unlink()
    assert any("no tarball sessionyard-beta-1.2.3.tgz" in error for error in problems(release))


def test_a_new_package_directory_must_be_packed(release: tuple[Path, Path, list[str]]) -> None:
    root, _, _ = release
    (root / "integrations" / "gamma").mkdir()
    (root / "integrations" / "gamma" / "package.json").write_text("{}", encoding="utf-8")
    assert any("no tarball sessionyard-gamma-1.2.3.tgz" in error for error in problems(release))


def test_a_directory_without_package_json_fails(release: tuple[Path, Path, list[str]]) -> None:
    root, _, _ = release
    (root / "integrations" / "gamma").mkdir()
    assert any("integrations/gamma: no package.json" in error for error in problems(release))


def test_a_tarball_of_a_removed_package_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    write_tarball(dist / script.tarball_name("gone", VERSION), tarball_members("gone"))
    write_sums(dist)
    assert any("unexpected tarball sessionyard-gone-1.2.3.tgz" in error for error in problems(release))


def test_a_tarball_at_another_version_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    write_tarball(dist / script.tarball_name("alpha", VERSION), tarball_members("alpha", "0.1.0"))
    write_sums(dist)
    assert any("package version is '0.1.0'" in error for error in problems(release))


def test_a_tarball_with_a_test_path_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    members = {**tarball_members("alpha"), "package/test/a.test.js": "test"}
    write_tarball(dist / script.tarball_name("alpha", VERSION), members)
    write_sums(dist)
    assert any("unexpected test/a.test.js" in error for error in problems(release))


def test_a_tarball_that_drops_a_tracked_file_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    members = tarball_members("alpha")
    del members["package/lib/config.js"]
    write_tarball(dist / script.tarball_name("alpha", VERSION), members)
    write_sums(dist)
    errors = problems(release)
    assert any("missing lib/config.js" in error for error in errors)
    assert any("declared entry point lib/config.js is not in the tarball" in error for error in errors)


Entry = tuple[tarfile.TarInfo, bytes]
X86, ARM = "lib/native/sessionyard-session-Linux-x86_64", "lib/native/sessionyard-session-Linux-aarch64"
MAC = "lib/native/sessionyard-session-Darwin-arm64"
WAIT_X86, WAIT_ARM = "lib/native/sessionyard-wait-Linux-x86_64", "lib/native/sessionyard-wait-Linux-aarch64"
WAIT_MAC = "lib/native/sessionyard-wait-Darwin-arm64"
GO_LICENSE = "lib/native/LICENSE-Go"
NATIVE = {X86: 0o755, ARM: 0o755, MAC: 0o755, GO_LICENSE: 0o644}
CLAUDE_NATIVE = {**NATIVE, WAIT_X86: 0o755, WAIT_ARM: 0o755}


def regular(name: str, text: str) -> Entry:
    return tarfile.TarInfo(name), text.encode("utf-8")


def special(name: str, kind: bytes, linkname: str = "") -> Entry:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info, b""


def write_alpha(
    release: tuple[Path, Path, list[str]], entries: list[Entry], fmt: int = tarfile.PAX_FORMAT, harness: str = "alpha"
) -> None:
    """Replace the alpha tarball with exactly these members; the tarfile module builds the bad ones."""
    _, dist, _ = release
    with tarfile.open(dist / script.tarball_name(harness, VERSION), "w:gz", format=fmt) as archive:
        for info, data in entries:
            info.size = len(data) if info.isreg() else 0
            archive.addfile(info, io.BytesIO(data) if info.isreg() else None)
    write_sums(dist)


def without(native: dict[str, int], name: str) -> dict[str, int]:
    return {path: mode for path, mode in native.items() if path != name}


def test_every_package_has_native_programs() -> None:
    """The pack step and the check read this mapping, so both would miss a package that it does not name."""
    assert set(script.NATIVE_PROGRAMS) == {package.name for package in PACKAGES}


@pytest.mark.parametrize(
    ("harness", "native", "expected"),
    [
        pytest.param("claude-code", CLAUDE_NATIVE, None, id="claude-complete"),
        pytest.param("claude-code", without(CLAUDE_NATIVE, ARM), f"missing {ARM}", id="claude-no-session"),
        pytest.param("claude-code", without(CLAUDE_NATIVE, WAIT_ARM), f"missing {WAIT_ARM}", id="claude-no-waiter"),
        pytest.param(
            "claude-code", {**CLAUDE_NATIVE, WAIT_X86: 0o644}, f"{WAIT_X86} has mode 0644, not 0755", id="claude-mode"
        ),
        pytest.param("codex", NATIVE, None, id="complete"),
        pytest.param("codex", without(NATIVE, X86), f"missing {X86}", id="no-program"),
        pytest.param("codex", without(NATIVE, MAC), f"missing {MAC}", id="no-program-for-macos"),
        pytest.param("codex", {**NATIVE, MAC: 0o644}, f"{MAC} has mode 0644, not 0755", id="wrong-mode-for-macos"),
        pytest.param("claude-code", {**CLAUDE_NATIVE, WAIT_MAC: 0o755}, f"unexpected {WAIT_MAC}", id="macos-waiter"),
        pytest.param("codex", without(NATIVE, GO_LICENSE), f"missing {GO_LICENSE}", id="no-go-licence"),
        pytest.param("codex", {**NATIVE, X86: 0o644}, f"{X86} has mode 0644, not 0755", id="wrong-mode"),
        pytest.param("codex", {**NATIVE, "lib/native/x": 0o755}, "unexpected lib/native/x", id="extra-file"),
        pytest.param("codex", {**NATIVE, WAIT_X86: 0o755}, f"unexpected {WAIT_X86}", id="waiter-of-claude-code"),
        pytest.param("alpha", {X86: 0o755}, f"unexpected {X86}", id="package-without-programs"),
    ],
)
def test_each_tarball_holds_exactly_the_native_programs_of_its_package(
    release: tuple[Path, Path, list[str]], harness: str, native: dict[str, int], expected: str | None
) -> None:
    root, _, tracked = release
    if harness not in HARNESSES:
        write_source_package(root, harness)
        tracked.extend(tracked_files(harness))
    entries = [regular(name, text) for name, text in tarball_members(harness).items()]
    for name, mode in native.items():
        info, data = regular(f"package/{name}", "x")
        info.mode = mode
        entries.append((info, data))
    write_alpha(release, entries, harness=harness)
    if harness in script.ARCHIVES:
        dist = release[1]
        script.write_archive(dist / script.tarball_name(harness, VERSION), dist / script.ARCHIVES[harness])
    errors = problems(release)
    assert errors == [] if expected is None else [error.partition(": ")[2] for error in errors] == [expected], errors


def claude_archive(release: tuple[Path, Path, list[str]]) -> Path:
    """Add the claude-code package with its programs, its tarball and its zip to the release."""
    root, dist, tracked = release
    write_source_package(root, "claude-code")
    tracked.extend(tracked_files("claude-code"))
    entries = [regular(name, text) for name, text in tarball_members("claude-code").items()]
    for name, mode in CLAUDE_NATIVE.items():
        info, data = regular(f"package/{name}", "x")
        info.mode = mode
        entries.append((info, data))
    write_alpha(release, entries, harness="claude-code")
    archive = dist / script.ARCHIVES["claude-code"]
    script.write_archive(dist / script.tarball_name("claude-code", VERSION), archive)
    return archive


def test_the_plugin_zip_holds_the_files_of_its_tarball_with_unix_modes(release: tuple[Path, Path, list[str]]) -> None:
    archive = claude_archive(release)
    assert problems(release) == []
    with zipfile.ZipFile(archive) as opened:
        entries = {info.filename: info for info in opened.infolist()}
    assert {info.create_system for info in entries.values()} == {3}
    assert entries[f"package/{X86}"].external_attr >> 16 == 0o100755
    assert entries["package/package.json"].external_attr >> 16 == 0o100644
    first = archive.read_bytes()
    script.write_archive(release[1] / script.tarball_name("claude-code", VERSION), archive)
    assert archive.read_bytes() == first, "one tarball gives one zip"


def lose_the_mode(info: zipfile.ZipInfo, data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    info.create_system = 0
    return [(info, data)]


def clear_the_execute_bit(info: zipfile.ZipInfo, data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    info.external_attr = 0o100644 << 16
    return [(info, data)]


def change_the_bytes(info: zipfile.ZipInfo, data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    return [(info, data + b"!")]


def drop(info: zipfile.ZipInfo, data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    return []


def add_a_file(info: zipfile.ZipInfo, data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    return [(info, data), (zipfile.ZipInfo("package/extra.js"), b"x")]


def repeat(info: zipfile.ZipInfo, data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    # A copy, because writestr records the offset of an entry in the object that it gets.
    return [(info, data), (copy.copy(info), data)]


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param(lose_the_mode, f"package/{X86} has the Unix mode 0, not 100755", id="not-a-unix-entry"),
        pytest.param(clear_the_execute_bit, f"package/{X86} has the Unix mode 100644, not 100755", id="mode"),
        pytest.param(change_the_bytes, f"package/{X86} differs from", id="bytes"),
        pytest.param(drop, f"missing package/{X86}", id="missing"),
        pytest.param(add_a_file, "unexpected package/extra.js", id="extra"),
        pytest.param(repeat, f"duplicate member package/{X86}", id="duplicate"),
    ],
)
def test_a_plugin_zip_that_differs_from_its_tarball_fails(
    release: tuple[Path, Path, list[str]], change, expected: str
) -> None:
    archive = claude_archive(release)
    with zipfile.ZipFile(archive) as opened:
        entries = [(info, opened.read(info)) for info in opened.infolist()]
    with zipfile.ZipFile(archive, "w") as rewritten:
        for info, data in entries:
            for new_info, new_data in change(info, data) if info.filename == f"package/{X86}" else [(info, data)]:
                rewritten.writestr(new_info, new_data)
    errors = problems(release)
    assert len(errors) == 1 and expected in errors[0], errors


def test_a_release_without_the_plugin_zip_or_with_a_broken_one_fails(release: tuple[Path, Path, list[str]]) -> None:
    archive = claude_archive(release)
    archive.write_bytes(b"not a zip")
    assert [error.partition(": ")[2].partition(": ")[0] for error in problems(release)] == [
        f"cannot compare it with {script.tarball_name('claude-code', VERSION)}"
    ]
    archive.unlink()
    assert [error.partition(": ")[2] for error in problems(release)] == [f"no archive {archive.name}"]


def test_only_the_named_zip_belongs_in_the_output_directory(tmp_path: Path) -> None:
    (tmp_path / script.ARCHIVES["claude-code"]).write_bytes(b"x")
    assert script.check_dist_entries(tmp_path, integrations_only=True) == []
    (tmp_path / "other.zip").write_bytes(b"x")
    assert script.check_dist_entries(tmp_path, integrations_only=True) == [f"{tmp_path}: unexpected file other.zip"]


def alpha_entries() -> list[Entry]:
    return [regular(name, text) for name, text in tarball_members("alpha").items()]


@pytest.mark.parametrize(
    ("kind", "linkname"),
    [
        pytest.param(tarfile.SYMTYPE, "/etc/passwd", id="symlink"),
        pytest.param(tarfile.LNKTYPE, "package/package.json", id="hardlink"),
        pytest.param(tarfile.CHRTYPE, "", id="character-device"),
        pytest.param(tarfile.BLKTYPE, "", id="block-device"),
        pytest.param(tarfile.FIFOTYPE, "", id="fifo"),
    ],
)
def test_a_tarball_member_that_is_not_a_file_or_a_directory_fails(
    release: tuple[Path, Path, list[str]], kind: bytes, linkname: str
) -> None:
    write_alpha(release, [*alpha_entries(), special("package/lib/extra.js", kind, linkname)])
    assert any(
        "member package/lib/extra.js is not a regular file or directory" in error for error in problems(release)
    )


def test_a_link_cannot_stand_in_for_a_tracked_file(release: tuple[Path, Path, list[str]]) -> None:
    entries = [entry for entry in alpha_entries() if entry[0].name != "package/lib/config.js"]
    write_alpha(release, [*entries, special("package/lib/config.js", tarfile.SYMTYPE, "/etc/passwd")])
    errors = problems(release)
    assert any("member package/lib/config.js is not a regular file or directory" in error for error in errors)
    assert any("missing lib/config.js" in error for error in errors)


def test_a_tarball_with_a_duplicate_member_fails(release: tuple[Path, Path, list[str]]) -> None:
    write_alpha(release, [*alpha_entries(), regular("package/lib/config.js", "export const changed = 1")])
    assert any("duplicate member package/lib/config.js" in error for error in problems(release))


def test_a_directory_member_is_allowed(release: tuple[Path, Path, list[str]]) -> None:
    directory = tarfile.TarInfo("package/lib")
    directory.type = tarfile.DIRTYPE
    write_alpha(release, [(directory, b""), *alpha_entries()])
    assert problems(release) == []


def test_the_package_root_directory_member_is_allowed(release: tuple[Path, Path, list[str]]) -> None:
    root_directory = tarfile.TarInfo("package")
    root_directory.type = tarfile.DIRTYPE
    write_alpha(release, [(root_directory, b""), *alpha_entries()])
    assert problems(release) == []


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("package/lib/./extra.js", id="dot-segment"),
        pytest.param("package/lib/../extra.js", id="dot-dot-segment"),
        pytest.param("package//lib/extra.js", id="empty-segment"),
        pytest.param("./package/lib/extra.js", id="leading-dot"),
        pytest.param("/package/lib/extra.js", id="leading-slash"),
        pytest.param("package\\lib\\extra.js", id="backslash"),
        pytest.param("package/lib/extra.js/", id="trailing-slash-on-a-file"),
    ],
)
def test_a_tarball_member_with_a_non_canonical_path_fails(release: tuple[Path, Path, list[str]], name: str) -> None:
    write_alpha(release, [*alpha_entries(), regular(name, "x")])
    assert any(f"member {name!r} has a non-canonical path" in error for error in problems(release))


def test_a_non_canonical_spelling_cannot_stand_in_for_a_tracked_file(release: tuple[Path, Path, list[str]]) -> None:
    entries = [entry for entry in alpha_entries() if entry[0].name != "package/lib/config.js"]
    write_alpha(release, [*entries, regular("package/lib/./config.js", "export {}")])
    errors = problems(release)
    assert any("has a non-canonical path" in error for error in errors)
    assert any("missing lib/config.js" in error for error in errors)


def directory(name: str) -> Entry:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    return info, b""


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(regular("package/lib/config.js", "a"), regular("package/lib/./config.js", "b"), id="files"),
        pytest.param(directory("package/lib"), directory("package/./lib"), id="directories"),
        pytest.param(directory("package/lib"), regular("package/lib/../lib", "b"), id="directory-and-file"),
    ],
)
def test_duplicates_are_compared_on_the_normalized_path(
    release: tuple[Path, Path, list[str]], first: Entry, second: Entry
) -> None:
    entries = [entry for entry in alpha_entries() if entry[0].name != first[0].name]
    write_alpha(release, [first, *entries, second])
    assert any(f"duplicate member {second[0].name} (path package/" in error for error in problems(release))


# tarfile strips the trailing slashes of a directory name, so these need the raw header names.
LONG_DIRECTORY = "package/lib/" + "d" * 110 + "//"


@pytest.mark.parametrize(
    ("fmt", "name"),
    [
        pytest.param(tarfile.USTAR_FORMAT, "package/lib//", id="ustar"),
        pytest.param(tarfile.PAX_FORMAT, "package/lib//", id="pax-header-only"),
        pytest.param(tarfile.PAX_FORMAT, LONG_DIRECTORY, id="pax-path-record"),
        pytest.param(tarfile.GNU_FORMAT, LONG_DIRECTORY, id="gnu-long-name"),
        pytest.param(tarfile.USTAR_FORMAT, "package/lib///", id="three-slashes"),
    ],
)
def test_a_directory_header_that_ends_in_more_than_one_slash_fails(
    release: tuple[Path, Path, list[str]], fmt: int, name: str
) -> None:
    write_alpha(release, [*alpha_entries(), directory(name)], fmt)
    # What tarfile hands over for these headers differs by format and by Python version.
    with tarfile.open(release[1] / script.tarball_name("alpha", VERSION)) as archive:
        assert not any(member.name.endswith("//") for member in archive.getmembers())
    assert any(f"member {name!r} has a non-canonical path" in error for error in problems(release))


@pytest.mark.parametrize("fmt", [tarfile.USTAR_FORMAT, tarfile.PAX_FORMAT, tarfile.GNU_FORMAT])
def test_a_directory_header_with_one_trailing_slash_is_allowed(
    release: tuple[Path, Path, list[str]], fmt: int
) -> None:
    write_alpha(release, [directory("package/lib"), *alpha_entries()], fmt)
    assert problems(release) == []


@pytest.mark.parametrize("fmt", [tarfile.USTAR_FORMAT, tarfile.PAX_FORMAT, tarfile.GNU_FORMAT])
def test_long_names_read_the_same_from_the_header_as_from_tarfile(
    release: tuple[Path, Path, list[str]], fmt: int
) -> None:
    """A ustar prefix, a pax path record and a GNU long name all reach the check unchanged."""
    root, _, tracked = release
    long_name = f"lib/{'d' * 90}/{'e' * 90}.js"
    source = root / "integrations" / "alpha" / long_name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("export {}", encoding="utf-8")
    tracked.append(f"integrations/alpha/{long_name}")
    write_alpha(release, [*alpha_entries(), regular(f"package/{long_name}", "export {}")], fmt)
    assert problems(release) == []


def test_a_tarball_whose_package_json_is_not_an_object_fails_cleanly(release: tuple[Path, Path, list[str]]) -> None:
    entries = [entry for entry in alpha_entries() if entry[0].name != "package/package.json"]
    write_alpha(release, [*entries, regular("package/package.json", "[]")])
    assert any("package.json is not a JSON object" in error for error in problems(release))


def test_an_odd_pi_field_in_package_json_does_not_crash_the_entry_point_check(
    release: tuple[Path, Path, list[str]],
) -> None:
    package = {"name": "sessionyard-alpha", "version": VERSION, "main": "./lib/config.js", "pi": "not an object"}
    encoded = json.dumps(package)
    (release[0] / "integrations" / "alpha" / "package.json").write_text(encoded, encoding="utf-8")
    entries = [entry for entry in alpha_entries() if entry[0].name != "package/package.json"]
    write_alpha(release, [*entries, regular("package/package.json", encoded)])
    assert problems(release) == []


def test_a_directory_named_like_a_tracked_file_fails(release: tuple[Path, Path, list[str]]) -> None:
    entries = [entry for entry in alpha_entries() if entry[0].name != "package/README.md"]
    write_alpha(release, [*entries, directory("package/README.md"), regular("package/README.md/extra", "x")])
    errors = problems(release)
    assert any("unexpected directory README.md" in error for error in errors)
    assert any("unexpected README.md/extra" in error for error in errors)
    assert any("missing README.md" in error for error in errors)


@pytest.mark.parametrize("name", ["package/lib/empty", "package/test", "package/elsewhere"])
def test_a_directory_member_must_be_an_ancestor_of_an_expected_file(
    release: tuple[Path, Path, list[str]], name: str
) -> None:
    write_alpha(release, [*alpha_entries(), directory(name)])
    assert any(f"unexpected directory {name.removeprefix('package/')}" in error for error in problems(release))


def test_every_tarball_ships_the_repository_license(release: tuple[Path, Path, list[str]]) -> None:
    entries = [entry for entry in alpha_entries() if entry[0].name != "package/LICENSE"]
    write_alpha(release, entries)
    assert any("missing LICENSE" in error for error in problems(release))
    write_alpha(release, [*entries, regular("package/LICENSE", "another licence\n")])
    assert any("LICENSE differs from the repository LICENSE" in error for error in problems(release))
    root, _, _ = release
    (root / "LICENSE").unlink()
    assert any("LICENSE is missing, so the tarball LICENSE check would prove nothing" in e for e in problems(release))


def test_the_sums_must_match_the_tarballs(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    (dist / script.tarball_name("alpha", VERSION)).write_bytes(b"changed")
    assert any("wrong digest for sessionyard-alpha-1.2.3.tgz" in error for error in problems(release))
    (dist / script.SUMS).unlink()
    assert any(f"no {script.SUMS}" in error for error in problems(release))


ALPHA = script.tarball_name("alpha", VERSION)


def alpha_digest(release: tuple[Path, Path, list[str]]) -> str:
    return script.sha256(release[1] / ALPHA)


@pytest.mark.parametrize(
    "bad_line",
    [
        pytest.param("{digest_upper}  {name}", id="uppercase-digest"),
        pytest.param("{digest_short}  {name}", id="short-digest"),
        pytest.param("{digest} {name}", id="one-space"),
        pytest.param("{digest}   {name}", id="three-spaces"),
        pytest.param("{digest} *{name}", id="binary-mode"),
        pytest.param("{digest}  *{name}", id="star-in-the-name"),
        pytest.param("{digest}  ./{name}", id="path-in-the-name"),
        pytest.param("{digest}  {name} ", id="trailing-space"),
        pytest.param("{digest}  {name}\r", id="carriage-return"),
        pytest.param("{digest}  {name}\0", id="nul-byte"),
        pytest.param("{digest}  na me.tgz", id="space-in-the-name"),
        pytest.param("{digest}  na\\me.tgz", id="backslash-in-the-name"),
        pytest.param("", id="blank-line"),
        pytest.param("not a checksum line", id="free-text"),
    ],
)
def test_a_malformed_sums_line_fails(release: tuple[Path, Path, list[str]], bad_line: str) -> None:
    _, dist, _ = release
    digest = alpha_digest(release)
    line = bad_line.format(digest=digest, digest_upper=digest.upper(), digest_short=digest[:-1], name=ALPHA)
    sums = dist / script.SUMS
    sums.write_text(sums.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")
    assert any(
        f"{script.SUMS}: line 3 is not '<64 lowercase hex digits>  <file name>'" in e for e in problems(release)
    )


def test_a_sums_file_with_windows_line_endings_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    sums = dist / script.SUMS
    sums.write_bytes(sums.read_bytes().replace(b"\n", b"\r\n"))
    assert sum("is not '<64 lowercase hex digits>" in error for error in problems(release)) == 2


@pytest.mark.parametrize("wrong_digest", [False, True])
def test_a_repeated_sums_line_fails_and_never_overwrites_the_first(
    release: tuple[Path, Path, list[str]], wrong_digest: bool
) -> None:
    _, dist, _ = release
    digest = "0" * 64 if wrong_digest else alpha_digest(release)
    sums = dist / script.SUMS
    sums.write_text(sums.read_text(encoding="utf-8") + f"{digest}  {ALPHA}\n", encoding="utf-8")
    assert any(f"{script.SUMS}: line 3 repeats {ALPHA}" in error for error in problems(release))


def test_an_empty_or_unreadable_sums_file_fails(release: tuple[Path, Path, list[str]]) -> None:
    _, dist, _ = release
    (dist / script.SUMS).write_text("", encoding="utf-8")
    errors = problems(release)
    assert any("line 1 is not" in error for error in errors)
    assert any(f"{script.SUMS}: no line for {ALPHA}" in error for error in errors)
    (dist / script.SUMS).write_bytes(b"\xff\xfe")
    assert any(f"{script.SUMS}: cannot read the file" in error for error in problems(release))


@pytest.mark.parametrize("damage", ["crc", "length", "truncated"])
def test_a_damaged_gzip_stream_fails_even_when_the_sums_match_the_damaged_bytes(
    release: tuple[Path, Path, list[str]], damage: str
) -> None:
    write_alpha(release, alpha_entries())
    _, dist, _ = release
    tarball = dist / ALPHA
    data = bytearray(tarball.read_bytes())
    if damage == "crc":
        data[-8] ^= 0xFF  # the CRC32 field of the gzip trailer
    elif damage == "length":
        data[-1] ^= 0xFF  # the ISIZE field of the gzip trailer
    else:
        del data[-20:]
    tarball.write_bytes(data)
    write_sums(dist)
    errors = problems(release)
    assert any(f"{ALPHA}: cannot read the archive" in error for error in errors)
    assert not any("wrong digest" in error for error in errors), "the sums were rewritten over the damaged bytes"


@pytest.mark.parametrize(
    ("lie", "message"),
    [
        pytest.param(lambda names: names[:-1], "the headers hold", id="one-member-fewer"),
        pytest.param(lambda names: [*names[:-1], "package/other.js"], "has the header name", id="another-name"),
    ],
)
def test_a_header_walk_that_disagrees_with_tarfile_fails_closed(
    release: tuple[Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch, lie, message: str
) -> None:
    real = script.header_names
    monkeypatch.setattr(script, "header_names", lambda path: lie(real(path)))
    errors = problems(release)
    assert any(f"{ALPHA}: cannot read the archive" in error and message in error for error in errors)


def write_sdist(dist: Path, names: list[str]) -> None:
    write_tarball(dist / "sessionyard-1.2.3.tar.gz", {f"sessionyard-1.2.3/{name}": "x" for name in names})


def write_wheel(dist: Path, names: list[str]) -> None:
    with zipfile.ZipFile(dist / "sessionyard-1.2.3-py3-none-any.whl", "w") as archive:
        for name in names:
            archive.writestr(name, "x")


def test_the_sdist_must_hold_every_tracked_integration_file(tmp_path: Path) -> None:
    tracked = [*tracked_files("alpha"), *tracked_files("beta")]
    write_sdist(tmp_path, ["pyproject.toml", *tracked])
    assert script.check_sdist(tmp_path, tracked, expected_files=["pyproject.toml", *tracked]) == []
    write_sdist(tmp_path, ["pyproject.toml", *tracked[1:]])
    assert script.check_sdist(tmp_path, tracked, expected_files=["pyproject.toml", *tracked]) == [
        f"sessionyard-1.2.3.tar.gz: missing tracked file {tracked[0]}"
    ]
    assert script.check_sdist(tmp_path, [])


@pytest.mark.parametrize("kind", [tarfile.DIRTYPE, tarfile.SYMTYPE])
def test_the_sdist_needs_a_regular_file_not_a_directory_or_a_link_named_like_one(tmp_path: Path, kind: bytes) -> None:
    tracked = tracked_files("alpha")
    with tarfile.open(tmp_path / "sessionyard-1.2.3.tar.gz", "w:gz") as archive:
        for name in tracked[1:]:
            info = tarfile.TarInfo(f"sessionyard-1.2.3/{name}")
            archive.addfile(info, io.BytesIO(b""))
        info = tarfile.TarInfo(f"sessionyard-1.2.3/{tracked[0]}")
        info.type = kind
        info.linkname = "/etc/passwd" if kind == tarfile.SYMTYPE else ""
        archive.addfile(info)
    errors = script.check_sdist(tmp_path, tracked)
    assert f"sessionyard-1.2.3.tar.gz: missing tracked file {tracked[0]}" in errors
    if kind == tarfile.SYMTYPE:
        assert any("is not a regular file or directory" in error for error in errors)


def test_the_wheel_must_hold_no_integration_path(tmp_path: Path) -> None:
    meta = "Metadata-Version: 2.1\nName: sessionyard\nVersion: 1.2.3\n"
    with zipfile.ZipFile(tmp_path / "sessionyard-1.2.3-py3-none-any.whl", "w") as archive:
        archive.writestr("agent_chat/__init__.py", "x")
        archive.writestr("sessionyard-1.2.3.dist-info/METADATA", meta)
    assert script.check_wheel(tmp_path) == []
    write_wheel(tmp_path, ["agent_chat/__init__.py", "integrations/alpha/package.json"])
    assert "sessionyard-1.2.3-py3-none-any.whl: holds integrations/alpha/package.json" in script.check_wheel(tmp_path)
    write_wheel(tmp_path, ["sessionyard-1.2.3.dist-info/METADATA"])
    assert script.check_wheel(tmp_path)


def test_hardened_sdist_wheel_tarball_and_dist_checks(release: tuple[Path, Path, list[str]], tmp_path: Path) -> None:
    import stat

    meta = "Metadata-Version: 2.1\nName: sessionyard\nVersion: 1.2.3\n"
    sdist_dir, wheel_dir = tmp_path / "s", tmp_path / "w"
    sdist_dir.mkdir()
    wheel_dir.mkdir()
    tracked, sd = tracked_files("alpha"), sdist_dir / "sessionyard-1.2.3.tar.gz"
    write_tarball(sd, {**{f"sessionyard-1.2.3/{p}": "x" for p in tracked}, "sessionyard-1.2.3/PKG-INFO": meta})
    assert script.check_sdist(sdist_dir, tracked, project_name="sessionyard", version="1.2.3") == []
    write_tarball(sd, {f"sessionyard-1.2.3/{p}": "x" for p in (*tracked, "e.pth")})
    errs = script.check_sdist(sdist_dir, tracked, project_name="sessionyard", version="1.2.3")
    assert any("unexpected e.pth" in e for e in errs) and any("missing PKG-INFO" in e for e in errs)
    with tarfile.open(sd, "w:gz") as tf:
        for name in (f"sessionyard-1.2.3/{tracked[0]}", f"sessionyard-1.2.3/{tracked[0]}"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
        link = tarfile.TarInfo("sessionyard-1.2.3/l")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tf.addfile(link)
    errs = script.check_sdist(sdist_dir, tracked)
    assert any("duplicate member" in e for e in errs) and any("is not a regular file or directory" in e for e in errs)
    raw = bytearray(sd.read_bytes())
    raw[-8] ^= 0xFF
    sd.write_bytes(raw)
    assert any("cannot read the archive" in e for e in script.check_sdist(sdist_dir, tracked))

    full_pkg = ["agent_chat/__init__.py", "agent_chat/001.sql", *script.WHEEL_REQUIRED_ASSETS]
    di, whl = "sessionyard-1.2.3.dist-info", wheel_dir / "sessionyard-1.2.3-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        for name in full_pkg:
            zf.writestr(name, "x")
        for rel in script.WHEEL_DIST_INFO_FILES:
            zf.writestr(f"{di}/{rel}", meta if rel == "METADATA" else "x")
    assert script.check_wheel(whl.parent, project_name="sessionyard", version="1.2.3", expected_files=full_pkg) == []
    with pytest.warns(UserWarning, match="Duplicate name"), zipfile.ZipFile(whl, "w") as zf:
        for n in ("agent_chat/__init__.py", "agent_chat/__init__.py", "e.pth", "agent_chat/conftest.py", "tests/i.py"):
            zf.writestr(n, "x")
        zf.writestr(f"{di}/METADATA", "Metadata-Version: 2.1\nName: other\nVersion: 9.9.9\n")
        sym = zipfile.ZipInfo("agent_chat/link.py")
        sym.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(sym, "/etc/passwd")
    errs = script.check_wheel(whl.parent, project_name="sessionyard", version="1.2.3", expected_files=full_pkg)
    for needle in (
        "duplicate member", "is not a regular file", "unexpected e.pth", "unexpected agent_chat/conftest.py",
        "unexpected tests/i.py", "metadata declares other 9.9.9", "missing SQL migrations",
        "missing agent_chat/skills/sessionyard/SKILL.md", "missing agent_chat/web/index.html",
    ):
        assert any(needle in e for e in errs), (needle, errs)

    _, dist, _ = release
    bad_alpha = {**tarball_members("alpha"), "package/lib/config.js": "bad"}
    write_tarball(dist / script.tarball_name("alpha", VERSION), bad_alpha)
    write_sums(dist)
    assert any("lib/config.js differs from the source tree" in e for e in problems(release))
    (dist / "extra.txt").write_text("stray", encoding="utf-8")
    (dist / ".gitignore").write_text("*", encoding="utf-8")
    assert any("unexpected file extra.txt" in e for e in script.check_dist_entries(dist, integrations_only=False))
    assert any("unexpected file .gitignore" in e for e in script.check_dist_entries(dist, integrations_only=True))
    (dist / "extra.txt").unlink()
    assert script.check_dist_entries(dist, integrations_only=False) == []
    (dist / ".gitignore").write_text("other", encoding="utf-8")
    assert any("unexpected file .gitignore" in e for e in script.check_dist_entries(dist, integrations_only=False))


@pytest.mark.parametrize(
    "name",
    [
        "agent_chat/integrations/pi/package.json",
        "agent_chat/mcp/integrations/pi/package.json",
        "sessionyard/integrations",
        "agent_chat\\integrations\\pi\\package.json",
    ],
)
def test_the_wheel_holds_no_integrations_segment_anywhere(tmp_path: Path, name: str) -> None:
    write_wheel(tmp_path, ["agent_chat/__init__.py", name])
    assert f"sessionyard-1.2.3-py3-none-any.whl: holds {name}" in script.check_wheel(tmp_path)


def test_a_path_that_only_contains_the_word_integrations_is_not_an_integrations_segment(tmp_path: Path) -> None:
    write_wheel(
        tmp_path, ["agent_chat/__init__.py", "agent_chat/integrations_notes.py", "agent_chat/myintegrations/x"]
    )
    assert script.check_wheel(tmp_path) == []


def test_an_artifact_that_is_a_link_fails(release: tuple[Path, Path, list[str]], tmp_path: Path) -> None:
    _, dist, _ = release
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    tarball = dist / script.tarball_name("alpha", VERSION)
    tarball.rename(elsewhere / tarball.name)
    tarball.symlink_to(elsewhere / tarball.name)
    write_sums(dist)
    assert any(f"{tarball.name} is not a regular file" in error for error in problems(release))
    tarball.unlink()
    (elsewhere / tarball.name).rename(tarball)
    write_sums(dist)
    sums = dist / script.SUMS
    sums.rename(elsewhere / script.SUMS)
    sums.symlink_to(elsewhere / script.SUMS)
    assert any(f"{script.SUMS} is a link" in error for error in problems(release))
    write_wheel(dist, ["agent_chat/__init__.py"])
    wheel = next(dist.glob("*.whl"))
    wheel.rename(elsewhere / wheel.name)
    wheel.symlink_to(elsewhere / wheel.name)
    assert any(f"{wheel.name} is not a regular file" in error for error in script.check_wheel(dist) if error)


def test_a_missing_or_doubled_distribution_fails(tmp_path: Path) -> None:
    assert script.check_wheel(tmp_path)
    assert script.check_sdist(tmp_path, tracked_files("alpha"))
    write_sdist(tmp_path, tracked_files("alpha"))
    write_tarball(tmp_path / "other-1.tar.gz", {})
    assert script.check_sdist(tmp_path, tracked_files("alpha"))


# Packing, against a stand-in for npm that records what it was asked to pack.

FAKE_NPM = """#!{python}
import os, pathlib, sys, tarfile
assert "--ignore-scripts" in sys.argv, sys.argv
staged = pathlib.Path(sys.argv[sys.argv.index("--ignore-scripts") + 1])
dist = pathlib.Path(sys.argv[sys.argv.index("--pack-destination") + 1])
seen = sorted(path.relative_to(staged).as_posix() for path in staged.rglob("*"))
log = pathlib.Path(os.environ["FAKE_NPM_LOG"]) / (staged.name + ".log")
log.write_text("\\n".join(seen) + "\\n=== LICENSE\\n" + (staged / "LICENSE").read_text())
native = sorted((staged / "lib" / "native").glob("*"))
log.with_suffix(".native").write_text("".join(path.read_text() for path in native))
with tarfile.open(dist / f"sessionyard-{{staged.name}}-1.2.3.tgz", "w:gz") as tarball:
    for path in sorted(staged.rglob("*")):
        if path.is_file():
            tarball.add(path, arcname="package/" + path.relative_to(staged).as_posix())
"""


@pytest.fixture
def fake_npm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir, log = tmp_path / "bin", tmp_path / "npm-log"
    bin_dir.mkdir()
    log.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(FAKE_NPM.format(python=sys.executable), encoding="utf-8")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NPM_LOG", str(log))
    return log


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "LICENSE").parent.mkdir()
    (root / "LICENSE").write_text(LICENSE_TEXT, encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "sessionyard"\nversion = "1.2.3"\n', encoding="utf-8")
    for harness in HARNESSES:
        (root / "integrations" / harness / "lib").mkdir(parents=True)
        (root / "integrations" / harness / "package.json").write_text("{}", encoding="utf-8")
        (root / "integrations" / harness / "lib" / "config.js").write_text("export {}", encoding="utf-8")
    return root


def test_pack_stages_each_directory_with_the_license_and_leaves_the_source_alone(
    repository: Path, fake_npm: Path, tmp_path: Path
) -> None:
    # npm install leaves links under node_modules; the copy never takes that directory.
    (repository / "integrations" / "alpha" / "node_modules" / ".bin").mkdir(parents=True)
    (repository / "integrations" / "alpha" / "node_modules" / ".bin" / "tool").symlink_to("../tool.js")
    dist = tmp_path / "dist"
    script.pack(repository, dist)
    for harness in HARNESSES:
        listing, _, license_text = (fake_npm / f"{harness}.log").read_text(encoding="utf-8").partition("=== LICENSE\n")
        assert listing.split() == ["LICENSE", "lib", "lib/config.js", "package.json"]
        assert license_text == LICENSE_TEXT
        assert not (repository / "integrations" / harness / "LICENSE").exists(), "the source tree is never written"
    sums = (dist / script.SUMS).read_text(encoding="utf-8").splitlines()
    assert [line.split("  ")[1] for line in sums] == ["sessionyard-alpha-1.2.3.tgz", "sessionyard-beta-1.2.3.tgz"]
    assert script.check_sums(dist, {path.name: path for path in dist.glob("*.tgz")}) == []


FAKE_GO = """#!{python}
import os, pathlib, sys
if sys.argv[1] == "env":
    print(os.environ["FAKE_GOROOT"])
    raise SystemExit
program = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
command = pathlib.Path(sys.argv[-1]).name
answer = "something-else" if command == os.environ["FAKE_BAD_PROBE"] else command
program.write_text("#!/bin/sh\\necho " + answer + "\\n")
names = ("GOOS", "GOARCH", "CGO_ENABLED", "GOTOOLCHAIN", "GOFLAGS")
with open(os.environ["FAKE_GO_LOG"], "a") as log:
    log.write(" ".join([os.environ[name] for name in names] + sys.argv[1:4] + sys.argv[-1:]) + "\\n")
"""


def set_host(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    system, machine = host.split("-")
    monkeypatch.setattr(script.platform, "system", lambda: system)
    monkeypatch.setattr(script.platform, "machine", lambda: machine)


@pytest.fixture
def fake_go(repository: Path, fake_npm: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``go`` beside the fake ``npm``, two packages with programs, and a build host that is Linux x86_64."""
    for harness in ("claude-code", "codex"):
        package = repository / "integrations" / harness
        (package / "lib").mkdir(parents=True)
        (package / "package.json").write_text("{}", encoding="utf-8")
    go = tmp_path / "bin" / "go"
    go.write_text(FAKE_GO.format(python=sys.executable), encoding="utf-8")
    go.chmod(0o755)
    (tmp_path / "goroot").mkdir()
    (tmp_path / "goroot" / "LICENSE").write_text("go licence", encoding="utf-8")
    monkeypatch.setenv("FAKE_GOROOT", str(tmp_path / "goroot"))
    monkeypatch.setenv("FAKE_GO_LOG", str(tmp_path / "go.log"))
    monkeypatch.setenv("FAKE_BAD_PROBE", "")
    set_host(monkeypatch, "Linux-x86_64")
    return tmp_path / "go.log"


def test_pack_builds_each_program_once_and_copies_it_into_the_staged_copies_only(
    repository: Path, fake_go: Path, fake_npm: Path, tmp_path: Path
) -> None:
    script.pack(repository, tmp_path / "dist")
    for harness, native in (("claude-code", CLAUDE_NATIVE), ("codex", NATIVE)):
        listing = (fake_npm / f"{harness}.log").read_text(encoding="utf-8").partition("=== LICENSE\n")[0].split()
        assert listing == sorted(["LICENSE", "lib", "lib/native", *native, "package.json"])
        assert not (repository / "integrations" / harness / "lib" / "native").exists(), "the source is never written"
    assert "native" not in (fake_npm / "alpha.log").read_text(encoding="utf-8")
    assert sorted(fake_go.read_text(encoding="utf-8").splitlines()) == [
        f"{system} {arch} 0 local -mod=readonly build -trimpath -buildvcs=false ./cmd/{command}"
        for system, arch, command in (
            ("darwin", "arm64", "sessionyard-session"),
            ("linux", "amd64", "sessionyard-session"),
            ("linux", "amd64", "sessionyard-wait"),
            ("linux", "arm64", "sessionyard-session"),
            ("linux", "arm64", "sessionyard-wait"),
        )
    ]


def test_pack_writes_the_plugin_zip_from_the_claude_code_tarball(
    repository: Path, fake_go: Path, fake_npm: Path, tmp_path: Path
) -> None:
    dist = tmp_path / "dist"
    script.pack(repository, dist)
    assert [path.name for path in dist.glob("*.zip")] == ["sessionyard-claude-code.zip"]
    archive = dist / script.ARCHIVES["claude-code"]
    assert script.check_archive(archive, dist / script.tarball_name("claude-code", "1.2.3")) == []
    with zipfile.ZipFile(archive) as opened:
        modes = {info.filename: info.external_attr >> 16 for info in opened.infolist()}
    assert {name for name, mode in modes.items() if mode & 0o111} == {
        f"package/{name}" for name in CLAUDE_NATIVE if name != GO_LICENSE
    }


@pytest.mark.parametrize(
    ("host", "command", "refused"),
    [
        ("Linux-x86_64", "sessionyard-session", True),
        ("Linux-x86_64", "sessionyard-wait", True),
        ("Darwin-arm64", "sessionyard-session", True),
        ("Darwin-arm64", "sessionyard-wait", False),
        ("Darwin-x86_64", "sessionyard-session", False),
    ],
)
def test_pack_probes_each_program_that_fits_the_host(
    repository: Path,
    fake_go: Path,
    fake_npm: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    command: str,
    refused: bool,
) -> None:
    monkeypatch.setenv("FAKE_BAD_PROBE", command)
    set_host(monkeypatch, host)
    if refused:
        with pytest.raises(SystemExit, match=f"{command}-{host} probe returned 0 and 'something-else"):
            script.pack(repository, tmp_path / "dist")
        assert list(fake_npm.iterdir()) == [], "npm never ran"
    else:
        script.pack(repository, tmp_path / "dist")


@pytest.mark.parametrize("harness", ["claude-code", "codex", "alpha"])
def test_pack_takes_no_locally_built_file(
    repository: Path, fake_go: Path, fake_npm: Path, tmp_path: Path, harness: str
) -> None:
    """A checkout can hold programs that its user built. Each file there, also one with the right name, stays out."""
    native = repository / "integrations" / harness / "lib" / "native"
    native.mkdir()
    for name in (Path(X86).name, Path(GO_LICENSE).name, "sessionyard-session-Other-machine", "notes.txt"):
        (native / name).write_text("built locally", encoding="utf-8")
    script.pack(repository, tmp_path / "dist")
    log = (fake_npm / f"{harness}.log").read_text(encoding="utf-8")
    listing = log.partition("=== LICENSE\n")[0].split()
    expected = {"claude-code": CLAUDE_NATIVE, "codex": NATIVE, "alpha": {}}[harness]
    assert [name for name in listing if name.startswith("lib/native/")] == sorted(expected)
    packed = (fake_npm / f"{harness}.native").read_text(encoding="utf-8")
    assert "built locally" not in packed and ("sessionyard-session" in packed) == bool(expected)
    assert (native / "notes.txt").read_text(encoding="utf-8") == "built locally", "the source is never written"


def test_pack_takes_another_directory_named_native(repository: Path, fake_npm: Path, tmp_path: Path) -> None:
    other = repository / "integrations" / "alpha" / "lib" / "other" / "native"
    other.mkdir(parents=True)
    (other / "a.js").write_text("export {}", encoding="utf-8")
    script.pack(repository, tmp_path / "dist")
    assert "lib/other/native/a.js" in (fake_npm / "alpha.log").read_text(encoding="utf-8")


# The build of a checkout: the programs of this host go into the package directories themselves.


def native_files(repository: Path, harness: str) -> dict[str, int]:
    native = repository / "integrations" / harness / "lib" / "native"
    return {f"lib/native/{path.name}": path.stat().st_mode & 0o777 for path in native.iterdir()}


@pytest.mark.parametrize(
    ("host", "session", "waiter"),
    [("Linux-x86_64", X86, WAIT_X86), ("Linux-aarch64", ARM, WAIT_ARM), ("Darwin-arm64", MAC, None)],
)
@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_the_checkout_build_writes_the_programs_of_this_host(
    repository: Path,
    fake_go: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    session: str,
    waiter: str | None,
    umask: int,
) -> None:
    set_host(monkeypatch, host)
    before = os.umask(umask)
    try:
        for _ in range(2):  # again after an update
            script.build_checkout(repository)
    finally:
        os.umask(before)
    expected = {session: 0o755 & ~umask, GO_LICENSE: 0o644 & ~umask}
    assert native_files(repository, "codex") == expected
    assert native_files(repository, "claude-code") == expected | ({} if waiter is None else {waiter: 0o755 & ~umask})
    assert not (repository / "integrations" / "alpha" / "lib" / "native").exists()
    program = repository / "integrations" / "codex" / session
    probe = subprocess.run([program, "probe"], capture_output=True, text=True, check=True)
    assert probe.stdout == "sessionyard-session\n"
    assert (repository / "integrations" / "codex" / GO_LICENSE).read_text(encoding="utf-8") == "go licence"


def test_the_checkout_build_replaces_a_program_and_never_writes_into_it(
    repository: Path, fake_go: Path, tmp_path: Path
) -> None:
    """A process can still run the old file."""
    program = repository / "integrations" / "codex" / X86
    program.parent.mkdir()
    program.write_text("old", encoding="utf-8")
    other = tmp_path / "other"
    other.hardlink_to(program)
    with program.open(encoding="utf-8") as running:
        script.build_checkout(repository)
        assert running.read() == "old"
    assert other.read_text(encoding="utf-8") == "old"
    assert native_files(repository, "codex") == {X86: 0o755, GO_LICENSE: 0o644}


def test_a_failed_checkout_build_leaves_no_temporary_file(
    repository: Path, fake_go: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script.build_checkout(repository)

    def full(*_args: object) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(script.os, "replace", full)
    with pytest.raises(OSError, match="no space left"):
        script.build_checkout(repository)
    for harness in ("claude-code", "codex"):
        assert {X86, GO_LICENSE} <= set(native_files(repository, harness)) <= {X86, WAIT_X86, GO_LICENSE}


@pytest.mark.parametrize(
    "plant",
    [
        pytest.param(lambda native, outside: native.symlink_to(outside), id="native-is-a-link"),
        pytest.param(lambda native, outside: native.write_text("x"), id="native-is-a-file"),
        pytest.param(
            lambda native, outside: (native.parent.rmdir(), native.parent.symlink_to(outside)), id="lib-is-a-link"
        ),
        pytest.param(
            lambda native, outside: (native.mkdir(), (native / Path(X86).name).symlink_to(outside / "keep")),
            id="program-is-a-link",
        ),
        pytest.param(
            lambda native, outside: (native.mkdir(), os.mkfifo(native / Path(X86).name)), id="program-is-a-fifo"
        ),
        pytest.param(
            lambda native, outside: (native / Path(X86).name).mkdir(parents=True), id="program-is-a-directory"
        ),
        pytest.param(
            lambda native, outside: (native.mkdir(), (native / Path(GO_LICENSE).name).symlink_to(outside / "gone")),
            id="licence-is-a-dangling-link",
        ),
    ],
)
def test_the_checkout_build_refuses_what_is_in_the_way(repository: Path, fake_go: Path, tmp_path: Path, plant) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep", encoding="utf-8")
    plant(repository / "integrations" / "codex" / "lib" / "native", outside)
    with pytest.raises(SystemExit, match="integrations/codex/lib.* is not a "):
        script.build_checkout(repository)
    assert not fake_go.exists(), "refused before a program was built"
    assert not (repository / "integrations" / "claude-code" / "lib" / "native").exists(), "and before one was written"
    assert [(path.name, path.read_text(encoding="utf-8")) for path in outside.iterdir()] == [("keep", "keep")]


def test_the_checkout_build_names_an_unsupported_host(
    repository: Path, fake_go: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_host(monkeypatch, "Darwin-x86_64")
    supported = "Darwin-arm64, Linux-aarch64, Linux-x86"
    with pytest.raises(SystemExit, match=f"no native program for Darwin-x86_64.*{supported}"):
        script.build_checkout(repository)
    assert not fake_go.exists()


def test_the_checkout_build_needs_a_usable_go(
    repository: Path, fake_go: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    go = tmp_path / "bin" / "go"
    # A Go that is older than go.mod answers `go env` and refuses the build. A broken one refuses both.
    for answer in ('[ "$1" = env ] && echo "$FAKE_GOROOT" && exit', ":"):
        go.write_text(f"#!/bin/sh\n{answer}\necho 'go.mod requires go >= 1.27.5' >&2\nexit 1\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="go cannot build the native programs: go.mod requires go >= 1.27.5"):
            script.build_checkout(repository)
        assert not (repository / "integrations" / "codex" / "lib" / "native").exists()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(SystemExit, match="go is not on PATH"):
        script.build_checkout(repository)


def test_the_command_line_of_the_checkout_build(
    repository: Path, fake_go: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(script, "ROOT", repository)
    for wrong in (["--build-native", "dist"], ["--build-native", "--pack"], ["--pack"], []):
        with pytest.raises(SystemExit) as refused:
            script.main(wrong)
        assert refused.value.code == 2, wrong
    assert not fake_go.exists()
    assert script.main(["--build-native"]) == 0
    assert "Linux-x86_64" in capsys.readouterr().out
    assert X86 in native_files(repository, "codex")


def test_git_ignores_the_programs_of_a_checkout() -> None:
    for package in PACKAGES:
        path = f"integrations/{package.name}/{X86}"
        assert subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=False).returncode == 0, path


@pytest.mark.parametrize("package", PACKAGES, ids=lambda path: path.name)
def test_each_package_readme_names_the_checkout_build(package: Path) -> None:
    readme = " ".join(package_readme(package).split())
    assert "python3 scripts/check_release_artifacts.py --build-native" in readme
    assert "Run it again after each update of the checkout" in readme
    if package.name in ("antigravity", "codex"):  # these harnesses run an installed copy of the plugin
        assert "install the plugin again" in readme


def make_fifo(path: Path) -> None:
    os.mkfifo(path)


def link_license(package: Path, outside: Path) -> None:
    (package / "LICENSE").symlink_to(outside)


def link_other_file(package: Path, outside: Path) -> None:
    (package / "lib" / "link.js").symlink_to(outside)


def link_directory(package: Path, outside: Path) -> None:
    (package / "vendored").symlink_to(outside.parent, target_is_directory=True)


def link_dangling(package: Path, outside: Path) -> None:
    (package / "LICENSE").symlink_to(outside.parent / "does-not-exist")


@pytest.mark.parametrize(
    "plant",
    [
        pytest.param(link_license, id="license-link"),
        pytest.param(link_other_file, id="file-link"),
        pytest.param(link_directory, id="directory-link"),
        pytest.param(link_dangling, id="dangling-license-link"),
        pytest.param(lambda package, outside: make_fifo(package / "lib" / "pipe"), id="fifo"),
    ],
)
def test_pack_refuses_a_link_or_special_file_and_never_writes_through_it(
    repository: Path, fake_npm: Path, tmp_path: Path, plant
) -> None:
    outside = tmp_path / "outside" / "target.txt"
    outside.parent.mkdir()
    outside.write_text("keep", encoding="utf-8")
    plant(repository / "integrations" / "alpha", outside)
    with pytest.raises(SystemExit, match="not a regular file or a directory"):
        script.pack(repository, tmp_path / "dist")
    assert outside.read_text(encoding="utf-8") == "keep"
    assert sorted(path.name for path in outside.parent.iterdir()) == ["target.txt"]
    assert list(fake_npm.iterdir()) == [], "npm never ran"


def test_the_staged_license_is_created_exclusively(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A link that appears in the copy after the walk and the copy is still not written through."""
    package, scratch = tmp_path / "alpha", tmp_path / "scratch"
    (package / "lib").mkdir(parents=True)
    scratch.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    license_file = tmp_path / "LICENSE"
    license_file.write_text(LICENSE_TEXT, encoding="utf-8")
    staged = script.stage_package(package, scratch, license_file)
    assert (staged / "LICENSE").read_text(encoding="utf-8") == LICENSE_TEXT
    assert outside.read_text(encoding="utf-8") == "keep"

    copytree, second = shutil.copytree, tmp_path / "second-scratch"

    def copy_then_plant_a_link(source: Path, destination: Path, *args, **options) -> Path:
        # copytree calls itself for each subdirectory; plant the link in the top of the copy only.
        result = copytree(source, destination, *args, **options)
        if Path(destination) == second / "alpha":
            (Path(destination) / "LICENSE").symlink_to(outside)
        return result

    second.mkdir()
    monkeypatch.setattr(script.shutil, "copytree", copy_then_plant_a_link)
    with pytest.raises(SystemExit, match="holds no LICENSE of its own"):
        script.stage_package(package, second, license_file)
    assert outside.read_text(encoding="utf-8") == "keep"


def test_pack_refuses_a_license_that_the_package_already_holds(
    repository: Path, fake_npm: Path, tmp_path: Path
) -> None:
    own = repository / "integrations" / "alpha" / "LICENSE"
    own.write_text("a second licence", encoding="utf-8")
    with pytest.raises(SystemExit, match="holds no LICENSE of its own"):
        script.pack(repository, tmp_path / "dist")
    assert own.read_text(encoding="utf-8") == "a second licence"


def test_pack_refuses_a_link_in_the_output_directory(repository: Path, fake_npm: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / script.SUMS).symlink_to(outside)
    with pytest.raises(SystemExit, match="is a link"):
        script.pack(repository, dist)
    assert outside.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("dangling", [False, True], ids=["link-to-a-directory", "dangling-link"])
def test_pack_refuses_an_output_directory_that_is_a_link(
    repository: Path, fake_npm: Path, tmp_path: Path, dangling: bool
) -> None:
    real = tmp_path / "real"
    if not dangling:
        real.mkdir()
    dist = tmp_path / "dist"
    dist.symlink_to(real, target_is_directory=not dangling)
    with pytest.raises(SystemExit, match="is a link"):
        script.pack(repository, dist)
    assert not real.exists() or list(real.iterdir()) == [], "nothing is written through the link"
    assert list(fake_npm.iterdir()) == [], "npm never ran"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs fifos")
@pytest.mark.parametrize("name", ["sessionyard-x-0.8.0.tgz", script.SUMS])
def test_pack_refuses_a_fifo_named_like_an_artifact_without_opening_it(
    fake_npm: Path, tmp_path: Path, name: str
) -> None:
    """A regression would block on open(); a child process with a timeout turns that into a failure."""
    dist = tmp_path / "dist"
    dist.mkdir()
    os.mkfifo(dist / name)
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_release_artifacts.py"), "--pack", str(dist)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=tmp_path,
    )
    assert result.returncode != 0
    assert f"{dist / name} is not a regular file" in result.stderr
    assert list(fake_npm.iterdir()) == [], "refused before npm ran or anything was staged"


def test_pack_refuses_a_tarball_with_another_hard_link(repository: Path, fake_npm: Path, tmp_path: Path) -> None:
    dist, backup = tmp_path / "dist", tmp_path / "backup.tgz"
    dist.mkdir()
    backup.write_bytes(b"released bytes")
    # The name the fake npm writes: without the refusal, the pack would change the backup.
    os.link(backup, dist / "sessionyard-alpha-1.2.3.tgz")
    with pytest.raises(SystemExit, match="has another hard link"):
        script.pack(repository, dist)
    assert backup.read_bytes() == b"released bytes"
    assert list(fake_npm.iterdir()) == [], "npm never ran"


def test_write_sums_refuses_a_tarball_that_is_not_a_regular_file(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "sessionyard-x-0.8.0.tgz").mkdir(parents=True)
    with pytest.raises(SystemExit, match="is not a regular file"):
        script.write_sums(dist)
    assert not (dist / script.SUMS).exists()


def test_the_sums_file_is_replaced_and_never_written_through(tmp_path: Path) -> None:
    dist, outside = tmp_path / "dist", tmp_path / "outside.txt"
    dist.mkdir()
    write_tarball(dist / "sessionyard-alpha-1.2.3.tgz", {"package/package.json": "{}"})
    outside.write_text("keep", encoding="utf-8")
    (dist / script.SUMS).symlink_to(outside)
    script.write_sums(dist)
    assert outside.read_text(encoding="utf-8") == "keep"
    assert not (dist / script.SUMS).is_symlink()
    assert (dist / script.SUMS).read_text(encoding="utf-8").endswith("  sessionyard-alpha-1.2.3.tgz\n")
    assert [path.name for path in dist.iterdir() if path.name.startswith("SHA256SUMS.")] == []


@pytest.mark.parametrize(("umask", "mode"), [(0o022, 0o644), (0o002, 0o644), (0o000, 0o644), (0o077, 0o600)])
def test_the_sums_file_is_at_most_0644_and_honours_a_tighter_umask(tmp_path: Path, umask: int, mode: int) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    write_tarball(dist / "sessionyard-alpha-1.2.3.tgz", {"package/package.json": "{}"})
    previous = os.umask(umask)
    try:
        script.write_sums(dist)
    finally:
        os.umask(previous)
    assert (dist / script.SUMS).stat().st_mode & 0o777 == mode


# The install guide, executed. A block that nobody runs drifts from the checker that guards the same file.

SHASUM = "/usr/bin/shasum"
INSTALL_TOOLS = ("bash", "curl", "tar", SHASUM if sys.platform == "darwin" else "sha256sum")
MISSING_TOOLS = [tool for tool in INSTALL_TOOLS if shutil.which(tool) is None]
GUIDE_BASE_URL = "https://github.com/mikomiel/sessionyard/releases/download/v${version}"
PI_ASSET = f"sessionyard-pi-{VERSION}.tgz"
needs_install_tools = pytest.mark.skipif(bool(MISSING_TOOLS), reason=f"the install block needs {MISSING_TOOLS}")


def install_block() -> str:
    """The one fenced bash block of the install section, as the guide prints it."""
    section = (INTEGRATIONS / "README.md").read_text(encoding="utf-8").split(INSTALL_SECTION, 1)[1]
    (block,) = re.findall(r"^   ```bash\n(.*?)^   ```$", section, flags=re.DOTALL | re.MULTILINE)
    return textwrap.dedent(block)


def make_release(directory: Path) -> Path:
    """A local stand-in for the release download directory: two tarballs and their SHA256SUMS."""
    directory.mkdir()
    write_tarball(directory / PI_ASSET, {"package/package.json": "{}", "package/lib/config.js": "export {}"})
    write_tarball(directory / f"sessionyard-deepseek-{VERSION}.tgz", {"package/package.json": "{}"})
    write_sums(directory)
    return directory


def run_install(
    tmp_path: Path, release_dir: Path, path: str = os.environ["PATH"]
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """Run the guide's block over ``file://`` and return the result, the target and the scratch directory."""
    block = install_block()
    assert GUIDE_BASE_URL in block, "the block no longer downloads from the release URL that this test replaces"
    parent, scratch = tmp_path / "install", tmp_path / "scratch"
    parent.mkdir(exist_ok=True)
    scratch.mkdir()
    block = (
        block.replace(GUIDE_BASE_URL, f"file://{release_dir}")
        .replace("<version>", VERSION)
        .replace("<absolute-directory>", str(parent))
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", block],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
        env={**os.environ, "PATH": path, "TMPDIR": str(scratch), "LC_ALL": "C"},
    )
    return result, parent / f"sessionyard-pi-{VERSION}", scratch


def pi_line(release_dir: Path) -> str:
    return f"{script.sha256(release_dir / PI_ASSET)}  {PI_ASSET}\n"


def other_lines(release_dir: Path) -> str:
    return "".join(
        line
        for line in (release_dir / script.SUMS).read_text(encoding="utf-8").splitlines(True)
        if PI_ASSET not in line
    )


def tamper(release_dir: Path) -> None:
    (release_dir / PI_ASSET).write_bytes(b"tampered after the sums were written")


def repeat_line(release_dir: Path) -> None:
    sums = release_dir / script.SUMS
    sums.write_text(sums.read_text(encoding="utf-8") + pi_line(release_dir), encoding="utf-8")


def drop_line(release_dir: Path) -> None:
    (release_dir / script.SUMS).write_text(other_lines(release_dir), encoding="utf-8")


def repeat_in_binary_mode(release_dir: Path) -> None:
    sums = release_dir / script.SUMS
    digest = pi_line(release_dir).split()[0]
    sums.write_text(sums.read_text(encoding="utf-8") + f"{digest} *{PI_ASSET}\n", encoding="utf-8")


def only_binary_mode(release_dir: Path) -> None:
    digest = pi_line(release_dir).split()[0]
    (release_dir / script.SUMS).write_text(other_lines(release_dir) + f"{digest} *{PI_ASSET}\n", encoding="utf-8")


def uppercase_digest(release_dir: Path) -> None:
    digest = pi_line(release_dir).split()[0].upper()
    (release_dir / script.SUMS).write_text(other_lines(release_dir) + f"{digest}  {PI_ASSET}\n", encoding="utf-8")


def windows_line_endings(release_dir: Path) -> None:
    sums = release_dir / script.SUMS
    sums.write_bytes(sums.read_bytes().replace(b"\n", b"\r\n"))


def append_to_sums(release_dir: Path, tail: bytes) -> None:
    sums = release_dir / script.SUMS
    sums.write_bytes(sums.read_bytes() + tail)


def mixed_line_endings(release_dir: Path) -> None:
    """One clean record for the tarball, and a second one for it that ends in CRLF."""
    append_to_sums(release_dir, pi_line(release_dir).rstrip("\n").encode() + b"\r\n")


def crlf_on_another_line(release_dir: Path) -> None:
    """The record for the chosen tarball is clean; only a record for another file ends in CRLF."""
    append_to_sums(release_dir, f"{'0' * 64}  sessionyard-other-{VERSION}.tgz\r\n".encode())


def carriage_return_inside_a_line(release_dir: Path) -> None:
    append_to_sums(release_dir, f"{'0' * 64}  sessionyard-ot\rher-{VERSION}.tgz\n".encode())


def stray_text_for_another_file(release_dir: Path) -> None:
    append_to_sums(release_dir, b"this is not a checksum line\n")


def binary_mode_for_another_file(release_dir: Path) -> None:
    append_to_sums(release_dir, f"{'0' * 64} *sessionyard-other-{VERSION}.tgz\n".encode())


def blank_line(release_dir: Path) -> None:
    append_to_sums(release_dir, b"\n")


def nul_byte_line(release_dir: Path) -> None:
    append_to_sums(release_dir, f"{'0' * 64}  sessionyard-other-{VERSION}.tgz\0\n".encode())


def drop_sums(release_dir: Path) -> None:
    (release_dir / script.SUMS).unlink()


def drop_tarball(release_dir: Path) -> None:
    (release_dir / PI_ASSET).unlink()


@needs_install_tools
@pytest.mark.parametrize(
    "distributions",
    [(), (f"sessionyard-{VERSION}-py3-none-any.whl", f"sessionyard-{VERSION}.tar.gz")],
    ids=["tarballs-only", "with-the-distributions"],
)
def test_the_install_block_extracts_a_verified_tarball_and_cleans_up(tmp_path: Path, distributions) -> None:
    release_dir = make_release(tmp_path / "release")
    # Up to v0.9.3 the sums name the tarballs only. Later releases list the wheel and the sdist in the same file.
    for name in distributions:
        append_to_sums(release_dir, f"{'0' * 64}  {name}\n".encode())
    result, target, scratch = run_install(tmp_path, release_dir)
    assert result.returncode == 0, result.stderr
    assert (target / "package.json").is_file() and (target / "lib" / "config.js").is_file()
    assert not (target / "package").exists(), "--strip-components=1 removes the package/ directory"
    assert list(scratch.iterdir()) == [], "the temporary download directory is removed"


@needs_install_tools
@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(tamper, "FAILED", id="tampered-tarball"),
        pytest.param(repeat_line, "exactly one line", id="duplicate-line"),
        pytest.param(drop_line, "exactly one line", id="missing-line"),
        pytest.param(repeat_in_binary_mode, "outside the GNU text form", id="binary-mode-duplicate"),
        pytest.param(only_binary_mode, "outside the GNU text form", id="binary-mode-only"),
        pytest.param(uppercase_digest, "outside the GNU text form", id="uppercase-digest"),
        pytest.param(windows_line_endings, "outside the GNU text form", id="windows-line-endings"),
        pytest.param(mixed_line_endings, "outside the GNU text form", id="mixed-line-endings"),
        pytest.param(crlf_on_another_line, "outside the GNU text form", id="crlf-on-another-line"),
        pytest.param(carriage_return_inside_a_line, "outside the GNU text form", id="carriage-return-inside-a-line"),
        pytest.param(stray_text_for_another_file, "outside the GNU text form", id="stray-text-for-another-file"),
        pytest.param(binary_mode_for_another_file, "outside the GNU text form", id="binary-mode-for-another-file"),
        pytest.param(blank_line, "outside the GNU text form", id="blank-line"),
        pytest.param(nul_byte_line, "outside the GNU text form", id="nul-byte-line"),
        pytest.param(drop_sums, "curl", id="missing-sums-file"),
        pytest.param(drop_tarball, "curl", id="missing-tarball"),
    ],
)
def test_the_install_block_extracts_nothing_when_a_check_fails(tmp_path: Path, mutate, message: str) -> None:
    release_dir = make_release(tmp_path / "release")
    mutate(release_dir)
    result, target, scratch = run_install(tmp_path, release_dir)
    assert result.returncode != 0
    assert message in result.stdout + result.stderr
    assert not target.exists(), "nothing is extracted after a failed check"
    assert list(scratch.iterdir()) == [], "the temporary download directory is removed"


@needs_install_tools
@pytest.mark.skipif(shutil.which(SHASUM) is None, reason=f"needs {SHASUM}")
@pytest.mark.parametrize("damaged", [False, True])
def test_the_install_block_checks_with_shasum_on_macos(tmp_path: Path, damaged: bool) -> None:
    """The route of macOS on each system: `uname` names Darwin, and a `sha256sum` that is there takes no part."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, body in (("uname", "echo Darwin"), ("sha256sum", "exit 0")):
        (tools / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    release_dir = make_release(tmp_path / "release")
    if damaged:
        tamper(release_dir)
    result, target, _ = run_install(tmp_path, release_dir, f"{tools}:{os.environ['PATH']}")
    assert (result.returncode != 0, target.exists()) == (damaged, not damaged), result.stderr
    assert f"{PI_ASSET}: {'FAILED' if damaged else 'OK'}" in result.stdout


@needs_install_tools
def test_the_install_block_leaves_an_existing_target_alone(tmp_path: Path) -> None:
    release_dir = make_release(tmp_path / "release")
    target = tmp_path / "install" / f"sessionyard-pi-{VERSION}"
    target.mkdir(parents=True)
    (target / "keep.txt").write_text("mine", encoding="utf-8")
    result, _, _ = run_install(tmp_path, release_dir)
    assert result.returncode != 0 and "must not exist yet" in result.stderr
    assert [path.name for path in target.iterdir()] == ["keep.txt"]


@needs_install_tools
@pytest.mark.parametrize("dangling", [False, True], ids=["link-to-a-directory", "dangling-link"])
def test_the_install_block_will_not_extract_through_a_link(tmp_path: Path, dangling: bool) -> None:
    release_dir = make_release(tmp_path / "release")
    elsewhere = tmp_path / "elsewhere"
    if not dangling:
        elsewhere.mkdir()
    target = tmp_path / "install" / f"sessionyard-pi-{VERSION}"
    target.parent.mkdir()
    target.symlink_to(elsewhere, target_is_directory=not dangling)
    result, _, _ = run_install(tmp_path, release_dir)
    assert result.returncode != 0 and "must not exist yet" in result.stderr
    assert not elsewhere.exists() or list(elsewhere.iterdir()) == [], "nothing is extracted through the link"


def test_the_install_guide_names_its_requirements_and_the_macos_route() -> None:
    section = (INTEGRATIONS / "README.md").read_text(encoding="utf-8").split(INSTALL_SECTION, 1)[1]
    assert "bash" in section and "GNU coreutils" in section and "sha256sum" in section
    # No Homebrew step: macOS checks with its own program. The quickstart has the same two lines.
    assert "brew" not in section
    (route,) = [line.strip() for line in install_block().splitlines() if SHASUM in line]
    assert route.startswith('if [ "$(uname -s)" = Darwin ]; then sha256sum() {')
    quickstart = (ROOT / "docs" / "quickstart.md").read_text(encoding="utf-8")
    for block in (install_block(), quickstart):
        lines = [line.strip() for line in block.splitlines()]
        assert lines.index("sha256sum --check --strict asset.sha256") == lines.index(route) + 1
