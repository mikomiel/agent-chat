#!/usr/bin/env python3
"""Pack and verify the release artifacts: the Python distribution, one tarball per integration and the plugin zip.

    check_release_artifacts.py [--pack] [--integrations-only] <dist-dir>
    check_release_artifacts.py --build-native

``<dist-dir>`` holds what a release ships. ``uv build`` puts the sdist and the
wheel there. ``--pack`` first runs ``npm pack`` on every ``integrations/*/``
directory into it and writes ``SHA256SUMS`` over the tarballs. The release
workflow runs this one command before it uploads the tarballs, so the check proves
the packing that the release performs; the release writes its own ``SHA256SUMS``
over all its files. Run it over a ``uv build`` output
directory to check the sdist and the wheel as well. Directories are enumerated,
never listed: a new harness package is packed, and checked, when its directory
appears. ``npm pack`` runs on a copy of each directory that also holds the
repository ``LICENSE``, because npm packs only files inside the package
directory. The pack step refuses a link, device or fifo anywhere in a package
directory, a ``<dist-dir>`` that is a link, a link among the files already in
it and a ``*.tgz`` or ``SHA256SUMS`` there that is not a regular file (checked
with ``lstat`` before anything in it is read, so a fifo cannot block it). It
creates the copied ``LICENSE`` exclusively and replaces ``SHA256SUMS`` instead
of writing through it, so no write can reach a file outside the directories it
names. It also builds the native programs for Linux amd64 and arm64 and for macOS
arm64 with ``go``, each once, and runs ``probe`` on those that fit the build host.
Into every copy it puts the programs that ``NATIVE_PROGRAMS`` names for the
package, and the licence of the Go distribution. ``lib/native`` of the checkout is
never copied, so no program that somebody built there can get into a tarball.

For each package in ``ARCHIVES`` it also writes a zip from the tarball of that
package. The Claude Code marketplace installs the plugin from that release asset,
because an install from git has no native program. Claude Code reads the file mode
from the Unix attributes of a zip entry. ``SHA256SUMS`` of this step lists only the
tarballs; the release writes its own over all its files.

``--build-native`` is for a start from a checkout and makes no release artifact. It
builds the programs of this host into ``lib/native`` of each package of the
checkout, where git ignores them. It replaces each file with a rename, because a
running process can still use the old one, and it refuses a link or special file
in ``integrations/`` before it builds. Run it again after an update of the checkout.

The checks:

* the sdist holds every path from ``git ls-files integrations`` as a regular
  file, so a later ``include`` or ``exclude`` edit cannot drop a package
  silently;
* the wheel holds no path with an ``integrations`` segment anywhere, because a
  Node package inside the Python import tree is never a harness install
  source;
* there is exactly one ``sessionyard-<harness>-<version>.tgz`` per directory,
  and every artifact is a regular file, not a link;
* ``SHA256SUMS`` has one line per tarball in the GNU text form
  ``<64 lowercase hex digits><two spaces><tarball name>``, with LF line
  endings and a name of letters, digits and ``._+-`` only. A malformed line, a
  binary-mode ``*name`` record or a repeated name fails, and every digest must
  match its tarball;
* each tarball's gzip stream reads to the end, so a bad CRC or length trailer
  or a truncated stream is reported as unreadable;
* each tarball carries ``package.json`` at the product version, every declared
  entry point, the repository ``LICENSE`` byte for byte, every tracked file of
  its directory except ``test/``, the native programs of the package with mode
  0755, ``lib/native/LICENSE-Go``, and nothing else;
* each zip of ``ARCHIVES`` holds the files of its tarball and nothing else, each
  once, with the same bytes and, as a Unix entry, the same mode;
* each tarball member is a regular file or a directory (not a link, device or
  fifo), has a canonical path under ``package/`` (no ``.``, ``..`` or empty
  segment, no backslash, no leading slash, no trailing slash on a file, at most
  one on a directory) and appears once, with duplicates compared on the
  normalized path; a directory member must be an ancestor of an expected file.
  The path is read from the raw archive header, because tarfile strips the
  trailing slashes of a directory name before a check can see them.

``--integrations-only`` skips the sdist and wheel checks, for a directory that
holds only tarballs and the plugin zip. The script reads archive member names and
contents and the raw header names. It never extracts an archive.
Exit status 0 means every check passed.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import platform
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Iterator, Sequence
from email.parser import Parser
from pathlib import Path, PurePosixPath
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
INTEGRATIONS = "integrations"
SUMS = "SHA256SUMS"
LICENSE = "LICENSE"
TARBALL_PREFIX = "package/"
# What reading a damaged or truncated archive, or a bad package.json inside one, raises.
UNREADABLE = (tarfile.TarError, zipfile.BadZipFile, EOFError, OSError, ValueError)
# The only member types a tarball may hold: a regular file or a directory.
REGULAR_OR_DIRECTORY = (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
# A directory of a package that its tarball leaves out, by the release rule.
UNSHIPPED_DIRECTORY = "test/"
# One SHA256SUMS line in GNU text mode: the digest, two spaces, a plain file name. A binary-mode
# record is `<digest> *<name>`. The install guide in integrations/README.md checks every line of the
# file against this same pattern before it selects one, so change the two together.
SUMS_LINE = re.compile(r"(?P<digest>[0-9a-f]{64})  (?P<name>[A-Za-z0-9._+-]+)")
BLOCK = 512
# Member types after which tarfile reads no data block: link, symlink, device, directory, fifo.
HEADER_ONLY = (b"1", b"2", b"3", b"4", b"5", b"6")
# The packages that the Claude Code marketplace installs from a zip of the release, with the name of that asset.
# The name holds no version: the URL in .claude-plugin/marketplace.json has it in the tag, and the json updater of
# release-please replaces the first version inside a string and keeps the rest of the string.
ARCHIVES = {"claude-code": "sessionyard-claude-code.zip"}
# One time for every zip entry, so that one tarball gives one zip. A zip cannot hold an earlier one.
ZIP_TIME = (1980, 1, 1, 0, 0, 0)
# The "made by" system of a zip entry whose attributes hold a Unix mode.
ZIP_UNIX = 3
# What the pack step adds to a package: its native programs and the licence of the Go standard library in them.
NATIVE_DIRECTORY = "lib/native"
GO_LICENSE = f"{NATIVE_DIRECTORY}/LICENSE-Go"


class Program(NamedTuple):
    """One native program: its directory under ``cmd/``, its host, and the ``GOOS`` and ``GOARCH`` of that host."""

    command: str
    host: str
    system: str
    arch: str

    @property
    def path(self) -> str:
        """Its path in a package."""
        return f"{NATIVE_DIRECTORY}/{self.command}-{self.host}"


def programs_for(command: str, *systems: str) -> tuple[Program, ...]:
    """A command for each supported machine of these systems."""
    # A host is `uname -s`-`uname -m`. The packages look for exactly that name.
    hosts = (("Linux-x86_64", "amd64"), ("Linux-aarch64", "arm64"), ("Darwin-arm64", "arm64"))
    return tuple(
        Program(command, host, system, arch)
        for host, arch in hosts
        if (system := host.split("-")[0].lower()) in systems
    )


SESSION = programs_for("sessionyard-session", "linux", "darwin")
# The native programs of each package.
NATIVE_PROGRAMS = {
    "antigravity": SESSION,
    "claude-code": (*SESSION, *programs_for("sessionyard-wait", "linux")),
    "codex": SESSION,
    "deepseek": SESSION,
    "opencode": SESSION,
    "pi": SESSION,
}


def project_metadata(root: Path) -> tuple[str, str]:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return project["name"], project["version"]


def project_version(root: Path) -> str:
    return project_metadata(root)[1]


def normalize_dist_name(name: str, sep: str = "-") -> str:
    return re.sub(r"[-_.]+", sep, name).lower()


def _check_core_metadata(
    data: bytes, label: str, name: str | None, version: str | None, expected_tag: str, sep: str = "-"
) -> list[str]:
    try:
        msg = Parser().parsestr(data.decode("utf-8"), headersonly=True)
        meta = {k: vals[0].strip() if len(vals := msg.get_all(k) or []) == 1 else "" for k in ("Name", "Version")}
        if not all(meta.values()):
            raise ValueError("must declare single non-empty Name and Version headers")
    except UNREADABLE as error:
        return [f"{label}: invalid metadata: {error}"]
    got = f"{normalize_dist_name(meta['Name'], sep)}-{meta['Version']}"
    want = f"{normalize_dist_name(name, sep)}-{version}" if name and version else expected_tag
    return [f"{label}: metadata declares {meta['Name']} {meta['Version']}, not {want}"] if want and got != want else []


WHEEL_DIST_INFO_FILES = frozenset({"METADATA", "WHEEL", "entry_points.txt", "RECORD", "licenses/LICENSE"})
WHEEL_REQUIRED_ASSETS = ("agent_chat/web/index.html", "agent_chat/skills/sessionyard/SKILL.md")
PYTHON_PACKAGE = "agent_chat"


# Sources of the modules that packages copy into their own lib/, and the test suites: never packed, no package.json.
SOURCE_ONLY = frozenset({"shared"})


def package_directories(root: Path) -> list[Path]:
    """Every ``integrations/<harness>/`` directory, found by listing, never from a fixed list.

    The one named exception is ``SOURCE_ONLY``: ``integrations/shared`` holds the modules (``notice.js``,
    ``receipts.js``, ``reservation.js``, ``worker-core.js``, ``config-core.js``, ``policy.js``) that packages keep
    byte-identical copies of, and the test suites, so the code ships inside those tarballs, never alone.
    ``tests/test_shared_copies.py`` guards the copies.
    """
    base = root / INTEGRATIONS
    return sorted(path for path in base.iterdir() if path.is_dir() and path.name not in SOURCE_ONLY)


def git_tracked_files(root: Path, pathspec: str | None = None) -> list[str]:
    command = ["git", "ls-files", "-z"]
    if pathspec is not None:
        command.append(pathspec)
    result = subprocess.run(command, cwd=root, capture_output=True, text=True, check=True, timeout=60)
    return sorted(path for path in result.stdout.split("\0") if path)


def tracked_integration_files(root: Path) -> list[str]:
    return git_tracked_files(root, INTEGRATIONS)


def tarball_name(harness: str, version: str) -> str:
    return f"sessionyard-{harness}-{version}.tgz"


def refuse_special_files(directory: Path) -> None:
    """Stop unless ``directory`` holds only regular files and directories.

    A symbolic link, device, fifo or socket anywhere in it stops the pack. ``node_modules`` is
    skipped because the copy never takes it.
    """

    def check(path: Path) -> None:
        mode = os.lstat(path).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise SystemExit(f"{path} is not a regular file or a directory; a package directory holds only those")

    check(directory)
    for current, names, files in os.walk(directory):
        names[:] = [name for name in names if name != "node_modules"]
        for name in (*names, *files):
            check(Path(current, name))


def stage_package(directory: Path, scratch: Path, license_file: Path) -> Path:
    """Copy one package directory into ``scratch`` and add the repository ``LICENSE`` to the copy.

    ``lib/native`` stays behind: only the pack step fills it in the copy.
    Nothing is followed or preserved: a link anywhere in the directory stops the pack before the
    copy, and the ``LICENSE`` is created exclusively (``O_CREAT | O_EXCL`` never opens an existing
    path or link), so a ``LICENSE`` that the directory already holds stops it too.
    """
    refuse_special_files(directory)
    staged = scratch / directory.name
    native = directory / NATIVE_DIRECTORY

    def left_out(current: str, names: list[str]) -> set[str]:
        return {name for name in names if name == "node_modules" or Path(current, name) == native}

    shutil.copytree(directory, staged, ignore=left_out)
    try:
        with (staged / LICENSE).open("xb") as handle:
            handle.write(license_file.read_bytes())
    except FileExistsError:
        raise SystemExit(f"{directory / LICENSE} exists; a package directory holds no LICENSE of its own") from None
    return staged


def this_host() -> str:
    return f"{platform.system()}-{platform.machine()}"


def build_programs(root: Path, programs: set[Program], output: Path) -> None:
    """Build each program once into ``output``, add the Go licence, and probe the programs of this host."""
    go = shutil.which("go")
    if go is None:
        raise SystemExit("go is not on PATH; it is needed to build the native programs")
    (output / NATIVE_DIRECTORY).mkdir(parents=True)
    fixed = {"CGO_ENABLED": "0", "GOTOOLCHAIN": "local", "GOFLAGS": "-mod=readonly"}
    environment = {**os.environ, **fixed}
    asked = subprocess.run(
        [go, "env", "GOROOT"], cwd=root, env=environment, capture_output=True, text=True, check=False, timeout=60
    )
    if asked.returncode != 0:
        raise SystemExit(f"go cannot build the native programs: {asked.stderr.strip()}")
    (output / GO_LICENSE).write_bytes((Path(asked.stdout.strip()) / LICENSE).read_bytes())
    for wanted in sorted(programs):
        command, path = wanted.command, wanted.path
        program = output / path
        # -trimpath and -buildvcs=false keep the bytes independent of the checkout path and the git state.
        build = [go, "build", "-trimpath", "-buildvcs=false", "-ldflags=-s -w", "-o", str(program)]
        target = {"GOOS": wanted.system, "GOARCH": wanted.arch}
        built = subprocess.run(
            [*build, f"./cmd/{command}"],
            cwd=root,
            env={**environment, **target},
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=600,
        )
        if built.returncode != 0:  # for example a Go that is older than the version in go.mod
            raise SystemExit(f"go cannot build the native programs: {built.stderr.strip()}")
        program.chmod(0o755)
        if wanted.host == this_host():
            probe = subprocess.run([str(program), "probe"], capture_output=True, text=True, check=False, timeout=60)
            if probe.returncode != 0 or probe.stdout != f"{command}\n":
                raise SystemExit(f"{path} probe returned {probe.returncode} and {probe.stdout!r}, not {command!r}")


def require_regular(path: Path) -> None:
    """Stop unless ``path`` is a regular file. ``lstat`` never opens it, so a fifo cannot block this."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise SystemExit(f"{path} is not a regular file")


def replace_file(source: Path, target: Path, mode: int) -> None:
    """Put a copy of ``source`` at ``target`` with a rename. A process that runs the old file keeps it."""
    descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=".new-")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(source.read_bytes())
        os.chmod(name, allowed(mode))
        os.replace(name, target)
    except BaseException:
        os.unlink(name)
        raise


def build_checkout(root: Path) -> list[Path]:
    """Build the programs of this host into ``lib/native`` of each package, and return their paths."""
    host = this_host()
    native = {
        directory: [program for program in NATIVE_PROGRAMS.get(directory.name, ()) if program.host == host]
        for directory in package_directories(root)
    }
    wanted = {program for own in native.values() for program in own}
    if not wanted:
        supported = sorted({program.host for own in NATIVE_PROGRAMS.values() for program in own})
        raise SystemExit(f"there is no native program for {host}, only for {', '.join(supported)}")
    # Everything in the way is found before anything is built or written.
    refuse_special_files(root / INTEGRATIONS)
    for directory, own in native.items():
        target = directory / NATIVE_DIRECTORY
        if target.exists() and not target.is_dir():
            raise SystemExit(f"{target} is not a directory")
        for path in (GO_LICENSE, *(program.path for program in own)):
            if (directory / path).exists():
                require_regular(directory / path)
    written: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="sessionyard-native-") as built:
        build_programs(root, wanted, Path(built))
        for directory, own in native.items():
            if own:
                (directory / NATIVE_DIRECTORY).mkdir(parents=True, exist_ok=True)
                replace_file(Path(built, GO_LICENSE), directory / GO_LICENSE, 0o644)
            for program in own:
                replace_file(Path(built, program.path), directory / program.path, 0o755)
                written.append(directory / program.path)
    return written


def refuse_unsafe_artifacts(dist: Path) -> None:
    """Stop unless ``dist`` holds no link and every ``*.tgz``, ``*.zip`` and ``SHA256SUMS`` is a regular file.

    npm pack overwrites an existing tarball in place, so a tarball with a second hard link is
    refused too: repacking would silently change the other copy. ``SHA256SUMS`` is replaced, never
    written in place, so a hard link to it is harmless.
    """
    for child in dist.iterdir():
        if child.is_symlink():
            raise SystemExit(f"{child} is a link; npm pack and the sums file would write through it")
        if child.name.endswith((".tgz", ".zip")) or child.name == SUMS:
            require_regular(child)
        if child.name.endswith(".tgz") and os.lstat(child).st_nlink > 1:
            raise SystemExit(f"{child} has another hard link; npm pack would overwrite that copy too")


def allowed(mode: int) -> int:
    """``mode`` without what the umask takes away. A temporary file is created 0600 and needs this."""
    umask = os.umask(0)  # the only way to read it
    os.umask(umask)
    return mode & ~umask


def write_sums(dist: Path) -> None:
    """Write ``SHA256SUMS`` over the tarballs by replacing it, never by writing through a link."""
    tarballs = sorted(dist.glob("*.tgz"))
    for path in tarballs:
        require_regular(path)  # before any of them is opened and hashed
    lines = [f"{sha256(path)}  {path.name}\n" for path in tarballs]
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=dist, prefix=f"{SUMS}.", delete=False) as handle:
        handle.write("".join(lines))
    os.chmod(handle.name, allowed(0o644))  # never group- or world-writable; a tighter umask wins
    os.replace(handle.name, dist / SUMS)


def tarball_files(tarball: Path) -> dict[str, tuple[int, bytes]]:
    """The regular files of a tarball: the name to the type with the mode, and the bytes."""
    files: dict[str, tuple[int, bytes]] = {}
    with tarfile.open(tarball, "r:gz") as archive:
        for member in archive.getmembers():
            if member.isreg() and (handle := archive.extractfile(member)) is not None:
                files[member.name] = (stat.S_IFREG | (member.mode & 0o7777), handle.read())
    return files


def write_archive(tarball: Path, archive: Path) -> None:
    """Write the zip of a package from its tarball, so both hold the same files, and replace ``archive``.

    Each entry is a Unix entry with the mode of the file: without it Claude Code installs a program that
    cannot run. The names are sorted and the time is fixed.
    """
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as target:
        for name, (mode, data) in sorted(tarball_files(tarball).items()):
            info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = ZIP_UNIX
            info.external_attr = mode << 16
            target.writestr(info, data)
    with tempfile.NamedTemporaryFile(dir=archive.parent, prefix=f"{archive.name}.", delete=False) as handle:
        handle.write(content.getvalue())
    os.chmod(handle.name, allowed(0o644))
    os.replace(handle.name, archive)


def pack(root: Path, dist: Path) -> None:
    """Run ``npm pack`` on every package directory, write the zips and ``SHA256SUMS`` over the tarballs.

    npm packs only files inside the package directory, and the one ``LICENSE`` lives at the
    repository root. Each directory is therefore packed from a scratch copy that also holds that
    file, so the source tree is never written and a failed pack leaves nothing behind.
    """
    npm = shutil.which("npm")
    if npm is None:
        raise SystemExit("npm is not on PATH; it is needed to pack the integrations")
    license_file = root / LICENSE
    if not license_file.is_file():
        raise SystemExit(f"{license_file} is missing; every tarball ships it")
    # The output directory itself may not be a link either: checked before it is created or listed.
    if dist.is_symlink():
        raise SystemExit(f"{dist} is a link; npm pack and the sums file would write through it")
    dist.mkdir(parents=True, exist_ok=True)
    refuse_unsafe_artifacts(dist)
    directories = package_directories(root)
    native = {directory.name: NATIVE_PROGRAMS.get(directory.name, ()) for directory in directories}
    with (
        tempfile.TemporaryDirectory(prefix="sessionyard-pack-") as scratch,
        tempfile.TemporaryDirectory(prefix="sessionyard-native-") as built,
    ):
        if programs := {program for own in native.values() for program in own}:
            build_programs(root, programs, Path(built))
        for directory in directories:
            staged = stage_package(directory, Path(scratch), license_file)
            if own := native[directory.name]:
                (staged / NATIVE_DIRECTORY).mkdir(parents=True)
                for path in (GO_LICENSE, *(program.path for program in own)):
                    shutil.copy(Path(built, path), staged / path)  # with its mode
            subprocess.run(
                [npm, "pack", "--ignore-scripts", str(staged), "--pack-destination", str(dist), "--silent"],
                check=True,
                timeout=120,
            )
    for harness in sorted(ARCHIVES.keys() & native.keys()):
        write_archive(dist / tarball_name(harness, project_version(root)), dist / ARCHIVES[harness])
    write_sums(dist)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def regular_file(path: Path) -> bool:
    """A regular file and not a link: a link in the artifact directory can point anywhere."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def only_one(dist: Path, pattern: str, errors: list[str]) -> Path | None:
    found = sorted(dist.glob(pattern))
    if len(found) != 1:
        errors.append(f"{dist}: expected exactly one {pattern}, found {[path.name for path in found]}")
        return None
    if not regular_file(found[0]):
        errors.append(f"{dist}: {found[0].name} is not a regular file")
        return None
    return found[0]


def _validated_tar_entries(
    archive: tarfile.TarFile, path: Path, errors: list[str]
) -> list[tuple[tarfile.TarInfo, str]]:
    """Check raw headers, gzip trailer, duplicates, member types and canonical paths for a .tar.gz."""
    members = archive.getmembers()
    raw_names = header_names(path)
    # Both walks stop at the end-of-archive blocks, before the gzip trailer.
    read_to_the_end(path)
    if len(raw_names) != len(members):
        raise ValueError(f"the headers hold {len(raw_names)} members and tarfile reads {len(members)}")
    entries: list[tuple[tarfile.TarInfo, str]] = []
    seen: set[str] = set()
    for member, raw in zip(members, raw_names, strict=True):
        if raw.rstrip("/") != member.name.rstrip("/"):
            raise ValueError(f"member {member.name!r} has the header name {raw!r}")
        # A directory header may end in one slash, as GNU tar writes it. Nothing else may.
        spelled = raw.removesuffix("/") if member.isdir() else raw
        # Two spellings of one path (`package/lib`, `package/./lib`) are one member twice.
        normalized = posixpath.normpath(spelled)
        if normalized in seen:
            errors.append(f"{path.name}: duplicate member {spelled} (path {normalized})")
        seen.add(normalized)
        # A link, device or fifo never belongs in a release archive.
        if member.type not in REGULAR_OR_DIRECTORY:
            errors.append(f"{path.name}: member {member.name} is not a regular file or directory")
        elif not is_canonical(spelled):
            errors.append(f"{path.name}: member {raw!r} has a non-canonical path")
        else:
            entries.append((member, spelled))
    return entries


def check_sdist(
    dist: Path,
    tracked: Sequence[str],
    *,
    project_name: str | None = None,
    version: str | None = None,
    expected_files: Sequence[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if not tracked:
        return [f"git ls-files {INTEGRATIONS} lists nothing, so the sdist check would prove nothing"]
    if (sdist := only_one(dist, "*.tar.gz", errors)) is None:
        return errors
    expected_top = f"{normalize_dist_name(project_name)}-{version}" if project_name and version else None
    if expected_top and sdist.name != f"{expected_top}.tar.gz":
        errors.append(f"{sdist.name}: expected archive name {expected_top}.tar.gz")
    files, directories, tops, pkg_info = set(), set(), set(), None
    try:
        with tarfile.open(sdist, "r:gz") as archive:
            for member, spelled in _validated_tar_entries(archive, sdist, errors):
                if "/" not in spelled:
                    tops.add(spelled) if member.isdir() else errors.append(f"{sdist.name}: outside top dir: {spelled}")
                    continue
                top, relative = spelled.split("/", 1)
                tops.add(top)
                (directories if member.isdir() else files).add(relative)
                if member.isfile() and relative == "PKG-INFO":
                    handle = archive.extractfile(member)
                    pkg_info = handle.read() if handle is not None else None
    except UNREADABLE as error:
        return [f"{sdist.name}: cannot read the archive: {error}"]
    if expected_top and tops != {expected_top}:
        errors.append(f"{sdist.name}: top-level directories {sorted(tops)!r}, expected [{expected_top!r}]")
    elif len(tops) > 1:
        errors.append(f"{sdist.name}: multiple top-level directories {sorted(tops)!r}")
    required = set(tracked) | (set(expected_files) if expected_files is not None else set())
    allowed = required | {"PKG-INFO"}
    errors.extend(f"{sdist.name}: missing tracked file {p}" for p in sorted(required - files))
    errors.extend(f"{sdist.name}: unexpected {p}" for p in sorted(files - allowed))
    parents = {str(parent) for name in allowed for parent in PurePosixPath(name).parents} - {"."}
    errors.extend(f"{sdist.name}: unexpected directory {name}" for name in sorted(directories - parents))
    if pkg_info is None:
        errors.extend([f"{sdist.name}: missing PKG-INFO metadata"] if expected_top else [])
    else:
        tag = next(iter(tops)) if len(tops) == 1 else ""
        errors.extend(_check_core_metadata(pkg_info, sdist.name, project_name, version, tag))
    return errors


def check_wheel(
    dist: Path,
    *,
    project_name: str | None = None,
    version: str | None = None,
    expected_files: Sequence[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    if (wheel := only_one(dist, "*.whl", errors)) is None:
        return errors
    expected_slug = f"{normalize_dist_name(project_name, '_')}-{version}" if project_name and version else None
    expected_dist_info = f"{expected_slug}.dist-info" if expected_slug else None
    if expected_slug and not wheel.name.startswith(f"{expected_slug}-"):
        errors.append(f"{wheel.name}: expected filename prefix '{expected_slug}-'")
    files, seen, metadata_bytes = set(), set(), None
    try:
        with zipfile.ZipFile(wheel) as archive:
            if (bad_member := archive.testzip()) is not None:
                errors.append(f"{wheel.name}: bad CRC for {bad_member}")
            for info in archive.infolist():
                name, normalized = info.filename, posixpath.normpath(info.filename)
                if normalized in seen:
                    errors.append(f"{wheel.name}: duplicate member {name} (path {normalized})")
                seen.add(normalized)
                if INTEGRATIONS in name.replace("\\", "/").split("/"):
                    errors.append(f"{wheel.name}: holds {name}")
                if info.is_dir() or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG):
                    errors.append(f"{wheel.name}: member {name} is not a regular file")
                elif not is_canonical(name):
                    errors.append(f"{wheel.name}: member {name!r} has a non-canonical path")
                else:
                    files.add(name)
            dist_infos = {n.split("/", 1)[0] for n in files if "/" in n and n.split("/", 1)[0].endswith(".dist-info")}
            if expected_dist_info and dist_infos != {expected_dist_info}:
                errors.append(f"{wheel.name}: dist-info {sorted(dist_infos)!r}, expected [{expected_dist_info!r}]")
            elif len(dist_infos) > 1:
                errors.append(f"{wheel.name}: multiple dist-info directories {sorted(dist_infos)!r}")
            active = expected_dist_info or (next(iter(dist_infos)) if len(dist_infos) == 1 else None)
            if active and f"{active}/METADATA" in files:
                metadata_bytes = archive.read(f"{active}/METADATA")
    except UNREADABLE as error:
        return [f"{wheel.name}: cannot read the archive: {error}"]
    pkg_prefix = f"{PYTHON_PACKAGE}/"
    pkg_files = {name for name in files if name.startswith(pkg_prefix)}
    if not pkg_files:
        errors.append(f"{wheel.name}: holds no {pkg_prefix} path, so the integrations check would prove nothing")
    allowed_dist_info = {f"{active}/{rel}" for rel in WHEEL_DIST_INFO_FILES} if active else set()
    if expected_dist_info:
        errors.extend(f"{wheel.name}: missing {name}" for name in sorted(allowed_dist_info - files))
    if metadata_bytes is not None:
        tag = active.removesuffix(".dist-info") if active else ""
        errors.extend(_check_core_metadata(metadata_bytes, wheel.name, project_name, version, tag, "_"))
    if expected_files is not None:
        expected_pkg = set(expected_files)
        errors.extend(f"{wheel.name}: missing {n}" for n in sorted(expected_pkg - pkg_files))
        errors.extend(f"{wheel.name}: unexpected {n}" for n in sorted(files - expected_pkg - allowed_dist_info))
        errors.extend(
            f"{wheel.name}: missing {kind} under {pkg_prefix}"
            for suffix, kind in ((".py", "Python modules"), (".sql", "SQL migrations"))
            if not any(name.endswith(suffix) for name in pkg_files)
        )
        errors.extend(f"{wheel.name}: missing {name}" for name in WHEEL_REQUIRED_ASSETS if name not in pkg_files)
    else:
        errors.extend(
            f"{wheel.name}: unexpected {n}"
            for n in sorted(files - allowed_dist_info)
            if not n.startswith(pkg_prefix) or {"conftest.py", "test", "tests"} & set(n.split("/"))
        )
    return errors


def entry_points(package: dict) -> Iterator[str]:
    """The paths that a package.json names as loadable, relative to the package root."""

    def strings(value: object) -> Iterator[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)

    pi = package.get("pi")
    declared = [
        package.get("main"),
        package.get("exports"),
        package.get("bin"),
        pi.get("extensions") if isinstance(pi, dict) else None,
    ]
    for value in declared:
        for text in strings(value):
            yield str(PurePosixPath(text))


class Contents(NamedTuple):
    """What one tarball holds, relative to ``package/``."""

    files: set[str]
    directories: set[str]
    package: dict
    license: bytes | None
    modes: dict[str, int]
    payloads: dict[str, bytes]


def is_canonical(name: str) -> bool:
    """A member path with no ``.``, ``..`` or empty segment (so no leading or trailing slash) and no backslash."""
    return "\\" not in name and all(segment not in ("", ".", "..") for segment in name.split("/"))


def read_exactly(stream: gzip.GzipFile, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("the archive ends inside a member")
    return data


def skip(stream: gzip.GzipFile, size: int) -> None:
    while size > 0:
        chunk = stream.read(min(size, 1 << 20))
        if not chunk:
            raise ValueError("the archive ends inside a member")
        size -= len(chunk)


def header_text(field: bytes) -> str:
    return field.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")


def header_size(block: bytes) -> int:
    field = block[124:136]
    if field[0] == 0o200:
        return int.from_bytes(field[1:], "big")
    return int(field.split(b"\0", 1)[0].strip() or b"0", 8)


def pax_path(data: bytes) -> str | None:
    """The ``path`` record of a pax extended header, as the header spells it."""
    found = None
    position = 0
    while position < len(data):
        space = data.index(b" ", position)
        length = int(data[position:space])
        if length <= space - position + 1:
            raise ValueError("a pax record has an impossible length")
        key, _, value = data[space + 1 : position + length].removesuffix(b"\n").partition(b"=")
        if key == b"path":
            found = value.decode("utf-8", "surrogateescape")
        position += length
    return found


def read_to_the_end(path: Path) -> None:
    """Read the whole gzip stream: a bad CRC or length trailer, or a truncated stream, raises."""
    with gzip.open(path, "rb") as stream:
        while stream.read(1 << 20):
            pass


def header_names(path: Path) -> list[str]:
    """Every member name, spelled as its archive header spells it.

    tarfile strips the trailing slashes of a directory name before it returns the member, so a
    check on ``member.name`` cannot see ``package/lib//``. This reads the header blocks itself:
    the ustar name and prefix, a GNU long name or a pax ``path`` record. The caller compares the
    result with tarfile's members and stops on any disagreement, so a misread cannot pass.
    """
    names: list[str] = []
    override: str | None = None
    with gzip.open(path, "rb") as stream:
        while block := stream.read(BLOCK):
            if len(block) < BLOCK:
                raise ValueError("the archive ends inside a header")
            if block == bytes(BLOCK):
                break
            kind, size = block[156:157], header_size(block)
            if kind in (b"x", b"g", b"L", b"K"):
                data = read_exactly(stream, size)
                skip(stream, -size % BLOCK)
                if kind == b"x":
                    override = pax_path(data) or override
                elif kind == b"L":
                    override = header_text(data)
                elif kind == b"g" and pax_path(data) is not None:
                    raise ValueError("a global pax header that sets a path is not supported")
                continue
            prefix, name = header_text(block[345:500]), header_text(block[0:100])
            names.append(override if override is not None else f"{prefix}/{name}" if prefix else name)
            override = None
            if kind not in HEADER_ONLY:
                skip(stream, size + -size % BLOCK)
    return names


def read_tarball(path: Path, errors: list[str]) -> Contents:
    """The members under ``package/``, the parsed ``package.json``, ``LICENSE`` and file bytes of one tarball."""
    files: set[str] = set()
    directories: set[str] = set()
    wanted: dict[str, tarfile.TarInfo] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member, spelled in _validated_tar_entries(archive, path, errors):
            if member.isdir() and spelled == TARBALL_PREFIX.rstrip("/"):
                continue
            if not spelled.startswith(TARBALL_PREFIX):
                errors.append(f"{path.name}: member {spelled} is outside {TARBALL_PREFIX}")
            else:
                relative = spelled[len(TARBALL_PREFIX) :]
                (directories if member.isdir() else files).add(relative)
                if member.isfile():
                    wanted.setdefault(relative, member)

        def read(name: str) -> bytes | None:
            handle = archive.extractfile(wanted[name]) if name in wanted else None
            return handle.read() if handle is not None else None

        manifest, license_text = read("package.json"), read(LICENSE)
        modes = {name: member.mode & 0o7777 for name, member in wanted.items()}
        payloads = {
            name: data
            for name in wanted
            if not name.startswith(f"{NATIVE_DIRECTORY}/") and name != LICENSE and (data := read(name)) is not None
        }
    if manifest is None:
        errors.append(f"{path.name}: no package.json at the package root")
        return Contents(files, directories, {}, license_text, modes, payloads)
    package = json.loads(manifest.decode("utf-8"))
    if not isinstance(package, dict):
        raise ValueError("package.json is not a JSON object")
    return Contents(files, directories, package, license_text, modes, payloads)


def check_tarball(
    path: Path,
    harness: str,
    version: str,
    tracked: Sequence[str],
    license_text: bytes,
    source_dir: Path | None = None,
) -> list[str]:
    errors: list[str] = []
    try:
        files, directories, package, shipped_license, modes, payloads = read_tarball(path, errors)
    except UNREADABLE as error:
        return [f"{path.name}: cannot read the archive: {error}"]
    if package.get("name") != f"sessionyard-{harness}":
        errors.append(f"{path.name}: package name is {package.get('name')!r}, not sessionyard-{harness}")
    if package.get("version") != version:
        errors.append(f"{path.name}: package version is {package.get('version')!r}, not {version}")
    prefix = f"{INTEGRATIONS}/{harness}/"
    # The tracked files, minus the tests, plus the repository LICENSE that the pack step adds.
    expected = {
        name[len(prefix) :]
        for name in tracked
        if name.startswith(prefix) and not name[len(prefix) :].startswith(UNSHIPPED_DIRECTORY)
    }
    if not expected:
        errors.append(f"{path.name}: git tracks no file under {prefix}")
    expected.add(LICENSE)
    programs = {program.path for program in NATIVE_PROGRAMS.get(harness, ())}
    if programs:
        expected |= {*programs, GO_LICENSE}
    errors.extend(
        f"{path.name}: {name} has mode {modes[name]:04o}, not 0755"
        for name in sorted(programs)
        if name in modes and modes[name] != 0o755
    )
    errors.extend(f"{path.name}: missing {name}" for name in sorted(expected - files))
    errors.extend(f"{path.name}: unexpected {name}" for name in sorted(files - expected))
    # A directory member is only the parent of a file that belongs here; one named like a file does not count.
    parents = {str(parent) for name in expected for parent in PurePosixPath(name).parents} - {"."}
    errors.extend(f"{path.name}: unexpected directory {name}" for name in sorted(directories - parents))
    if shipped_license is not None and shipped_license != license_text:
        errors.append(f"{path.name}: {LICENSE} differs from the repository {LICENSE}")
    if source_dir is not None:
        for rel in sorted((expected - {LICENSE, GO_LICENSE} - programs) & files):
            expected_file = source_dir / rel
            if not regular_file(expected_file):
                errors.append(f"{path.name}: source {rel} is missing or not a regular file")
            elif payloads.get(rel) != expected_file.read_bytes():
                errors.append(f"{path.name}: {rel} differs from the source tree")
    for entry in sorted(set(entry_points(package))):
        if entry not in files and not any(name.startswith(f"{entry}/") for name in files):
            errors.append(f"{path.name}: declared entry point {entry} is not in the tarball")
    return errors


def check_archive(archive: Path, tarball: Path) -> list[str]:
    """The zip holds the files of its tarball and nothing else, with their bytes and their Unix modes."""
    try:
        wanted = tarball_files(tarball)
        with zipfile.ZipFile(archive) as opened:
            entries = [
                (info.filename, info.external_attr >> 16 if info.create_system == ZIP_UNIX else 0, opened.read(info))
                for info in opened.infolist()
            ]
    except UNREADABLE as error:
        return [f"{archive.name}: cannot compare it with {tarball.name}: {error}"]
    found = {name: (mode, data) for name, mode, data in entries}
    names = [name for name, _, _ in entries]
    errors = [f"{archive.name}: duplicate member {name}" for name in sorted(found) if names.count(name) > 1]
    errors.extend(f"{archive.name}: missing {name}" for name in sorted(wanted.keys() - found.keys()))
    errors.extend(f"{archive.name}: unexpected {name}" for name in sorted(found.keys() - wanted.keys()))
    for name in sorted(wanted.keys() & found.keys()):
        (mode, data), (found_mode, found_data) = wanted[name], found[name]
        if found_mode != mode:
            errors.append(f"{archive.name}: {name} has the Unix mode {found_mode:o}, not {mode:o}")
        if found_data != data:
            errors.append(f"{archive.name}: {name} differs from {tarball.name}")
    return errors


def check_tarballs(root: Path, dist: Path, version: str, tracked: Sequence[str]) -> list[str]:
    errors: list[str] = []
    harnesses: list[str] = []
    for directory in package_directories(root):
        if not (directory / "package.json").is_file():
            errors.append(f"{INTEGRATIONS}/{directory.name}: no package.json; every directory is a package")
        else:
            harnesses.append(directory.name)
    expected = {tarball_name(harness, version): harness for harness in harnesses}
    found: dict[str, Path] = {}
    for path in sorted(dist.glob("*.tgz")):
        if regular_file(path):
            found[path.name] = path
        else:
            errors.append(f"{dist}: {path.name} is not a regular file")
    errors.extend(f"{dist}: no tarball {name}" for name in sorted(expected.keys() - found.keys()))
    errors.extend(f"{dist}: unexpected tarball {name}" for name in sorted(found.keys() - expected.keys()))
    license_file = root / LICENSE
    if not license_file.is_file():
        errors.append(f"{license_file} is missing, so the tarball {LICENSE} check would prove nothing")
    else:
        license_text = license_file.read_bytes()
        for name in sorted(expected.keys() & found.keys()):
            h = expected[name]
            errors.extend(check_tarball(found[name], h, version, tracked, license_text, root / INTEGRATIONS / h))
    errors.extend(check_sums(dist, found))
    for harness in sorted(ARCHIVES.keys() & set(harnesses)):
        archive = dist / ARCHIVES[harness]
        if not regular_file(archive):
            errors.append(f"{dist}: no archive {archive.name}")
        elif (tarball := found.get(tarball_name(harness, version))) is not None:
            errors.extend(check_archive(archive, tarball))
    return errors


def check_dist_entries(dist: Path, *, integrations_only: bool) -> list[str]:
    errors: list[str] = []
    for child in sorted(dist.iterdir()):
        name = child.name
        if child.is_symlink():
            errors.append(f"{dist}: {name} is a link, not a regular file")
        elif not regular_file(child):
            errors.append(f"{dist}: unexpected non-file entry {name}")
        elif name == SUMS or name.endswith(".tgz") or name in ARCHIVES.values():
            continue
        elif not integrations_only and (
            name.endswith((".whl", ".tar.gz")) or (name == ".gitignore" and child.read_bytes() in (b"*", b"*\n"))
        ):
            continue
        else:
            errors.append(f"{dist}: unexpected file {name}")
    return errors


def check_sums(dist: Path, found: dict[str, Path]) -> list[str]:
    """``SHA256SUMS`` in GNU text mode, one line per tarball, each digest right."""
    sums = dist / SUMS
    if not sums.is_file():
        return [f"{dist}: no {SUMS}"]
    if sums.is_symlink():
        return [f"{dist}: {SUMS} is a link, not a regular file"]
    try:
        # Bytes, not read_text: universal newlines would turn a CRLF file into a clean one.
        text = sums.read_bytes().decode("utf-8")
    except UNREADABLE as error:
        return [f"{SUMS}: cannot read the file: {error}"]
    errors: list[str] = []
    listed: dict[str, str] = {}
    # Split on newlines only: a carriage return stays in the line and fails the match.
    for number, line in enumerate(text.removesuffix("\n").split("\n"), start=1):
        match = SUMS_LINE.fullmatch(line)
        if match is None:
            errors.append(f"{SUMS}: line {number} is not '<64 lowercase hex digits>  <file name>': {line!r}")
        elif match["name"] in listed:
            errors.append(f"{SUMS}: line {number} repeats {match['name']}")
        else:
            listed[match["name"]] = match["digest"]
    errors.extend(f"{SUMS}: no line for {name}" for name in sorted(found.keys() - listed.keys()))
    errors.extend(
        f"{SUMS}: line for {name}, which is not a tarball here" for name in sorted(listed.keys() - found.keys())
    )
    errors.extend(
        f"{SUMS}: wrong digest for {name}"
        for name in sorted(listed.keys() & found.keys())
        if listed[name] != sha256(found[name])
    )
    return errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dist_dir", type=Path, nargs="?", help="directory that holds the release artifacts")
    parser.add_argument(
        "--pack", action="store_true", help="run npm pack on every integrations/*/ into dist_dir first"
    )
    parser.add_argument(
        "--integrations-only",
        action="store_true",
        help="dist_dir holds only the tarballs and the plugin zip: skip the sdist and wheel checks",
    )
    parser.add_argument(
        "--build-native",
        action="store_true",
        help="build the native programs of this host into the packages of this checkout, and do nothing else",
    )
    args = parser.parse_args(argv)
    if args.build_native:
        if args.dist_dir is not None or args.pack or args.integrations_only:
            parser.error("--build-native takes no other argument")
        for path in build_checkout(ROOT):
            print(f"built {path.relative_to(ROOT)}")
        return 0
    if args.dist_dir is None:
        parser.error("dist_dir is required")
    dist: Path = args.dist_dir
    if args.pack:
        pack(ROOT, dist)
    if dist.is_symlink() or not dist.is_dir():
        print(f"{dist} is not a directory", file=sys.stderr)
        return 1
    project_name, version = project_metadata(ROOT)
    tracked = tracked_integration_files(ROOT)
    errors: list[str] = check_dist_entries(dist, integrations_only=args.integrations_only)
    if not args.integrations_only:
        all_tracked = git_tracked_files(ROOT)
        pkg_tracked = [path for path in all_tracked if path.startswith(f"{PYTHON_PACKAGE}/")]
        errors.extend(
            check_sdist(dist, tracked, project_name=project_name, version=version, expected_files=all_tracked)
        )
        errors.extend(check_wheel(dist, project_name=project_name, version=version, expected_files=pkg_tracked))
    errors.extend(check_tarballs(ROOT, dist, version, tracked))
    for error in errors:
        print(f"FAIL {error}", file=sys.stderr)
    if errors:
        return 1
    count = len(list(dist.glob("*.tgz")))
    print(
        f"OK {count} integration tarballs at {version}"
        + ("" if args.integrations_only else ", the sdist and the wheel")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
