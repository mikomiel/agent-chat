"""The one rule for a private file, its callers, and the access lists of macOS.

The tests with `NEEDS_MACOS` use the real `chmod +a` and the real library, and only the CI job `macos` runs them. The
tests with a library in the test run on each POSIX system: they show what a failed or odd answer does.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from agent_chat import cli, private_files
from agent_chat.contract import ChatError, HintedError
from agent_chat.instance_file import discard_instance, prepare_instance, read_instance, sweep_stale, touch_instance
from agent_chat.mcp import stdio
from agent_chat.private_files import open_private
from agent_chat.producer import _safe_script, read_credential

ORIGIN = "https://chat.example.test"
MACOS = sys.platform == "darwin"
NEEDS_MACOS = pytest.mark.skipif(not MACOS, reason="only macOS has access lists that the mode does not show")
ALLOWS = "has a macOS access list that allows access; /bin/ls -lde shows it, /bin/chmod -N removes it"
UNREADABLE = "has a macOS access list that cannot be read"
NO_OWNERS = "is on a macOS volume that ignores ownership"
DENY, ALLOW = 2, 1


def refusal(path: Path, **rule) -> str:
    """The reason of a refusal. Neither the error nor its reason names the path."""
    with pytest.raises(HintedError, match="^SYNTHETIC$") as refused:
        os.close(open_private(path, "SYNTHETIC", **rule))
    assert str(path) not in refused.value.hint
    return refused.value.hint


def private(path: Path) -> Path:
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)
    return path


def test_each_reason_is_fixed_and_a_private_file_opens(tmp_path, monkeypatch):
    path = private(tmp_path / "secret.json")
    os.close(open_private(path, "SYNTHETIC"))
    os.close(open_private(path, "SYNTHETIC", mode=0o600))
    path.chmod(0o400)
    os.close(open_private(path, "SYNTHETIC"))
    assert refusal(path, mode=0o600) == "the file must have mode 0600"
    path.chmod(0o640)
    assert refusal(path) == "the file gives access to its group or to others"
    path.chmod(0o600)
    second, link, fifo = tmp_path / "second.json", tmp_path / "link.json", tmp_path / "fifo.json"
    os.link(path, second)
    assert refusal(path) == "the file has more than one hard link"
    second.unlink()
    link.symlink_to(path)
    assert refusal(link) == "the path ends in a symbolic link"
    os.mkfifo(fifo, 0o600)  # a FIFO without a writer blocks an open without O_NONBLOCK
    assert refusal(fifo) == refusal(tmp_path) == "the file is not a regular file"
    with pytest.raises(FileNotFoundError):
        open_private(tmp_path / "missing.json", "SYNTHETIC")
    owner = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    assert refusal(path) == "the file belongs to another user"


def test_a_directory_has_the_same_rule(tmp_path):
    state, link = tmp_path / "state", tmp_path / "link"
    state.mkdir(mode=0o700)
    rule = {"mode": 0o700, "directory": True}
    os.close(open_private(state, "SYNTHETIC", **rule))
    link.symlink_to(state)
    expected = {"the path is not a directory, or ends in a symbolic link", "the path ends in a symbolic link"}
    assert refusal(link, **rule) in expected  # the systems differ in the error of the open
    assert refusal(private(tmp_path / "file"), **rule) in expected
    state.chmod(0o750)
    assert refusal(state, **rule) == "the directory must have mode 0700"


def test_a_refusal_closes_the_descriptor(tmp_path, monkeypatch):
    path = private(tmp_path / "secret.json")
    path.chmod(0o644)
    closed, close = [], os.close
    monkeypatch.setattr(private_files.os, "close", lambda descriptor: (closed.append(descriptor), close(descriptor)))
    refusal(path)
    assert len(closed) == 1


class Library:
    """Answers as the functions of Libc do, with one tag for each entry."""

    def __init__(self, tags=(), *, get=None, end=errno.EINVAL, tag_result=0, volume=0, volume_result=0):
        self.tags, self.get, self.end, self.tag_result = tags, get, end, tag_result
        self.volume, self.volume_result = volume, volume_result
        self.next, self.freed = 0, 0

    def acl_get_fd_np(self, _descriptor, kind):
        assert kind == 0x100
        if self.get is not None:
            ctypes.set_errno(self.get)
            return None
        return 1 << 40  # wider than an int

    def acl_get_entry(self, acl, which, entry):
        assert acl == 1 << 40 and which == (-1 if self.next else 0)
        if self.next == len(self.tags):
            ctypes.set_errno(self.end)
            return -1
        entry._obj.value = self.next = self.next + 1
        return 0

    def acl_get_tag_type(self, entry, tag):
        tag._obj.value = self.tags[entry.value - 1]
        return self.tag_result

    def acl_free(self, acl):
        assert acl == 1 << 40
        self.freed += 1

    def fstatfs(self, _descriptor, answer):
        ctypes.memmove(ctypes.addressof(answer) + 64, self.volume.to_bytes(4, sys.byteorder), 4)
        return self.volume_result


@pytest.fixture
def library(monkeypatch):
    def use(**answers):
        made = Library(**answers)
        monkeypatch.setattr(private_files, "MACOS", True)
        monkeypatch.setattr(private_files, "_system_library", lambda: made)
        return made

    return use


@pytest.mark.parametrize(("answers", "reason"), [
    pytest.param({"get": errno.ENOENT}, None, id="no-list"),
    pytest.param({"tags": ()}, None, id="empty-list"),
    pytest.param({"tags": (DENY,) * 128}, None, id="128-denials"),
    pytest.param({"tags": (ALLOW,)}, ALLOWS, id="allow"),
    pytest.param({"tags": (DENY, DENY, ALLOW)}, ALLOWS, id="allow-last"),
    pytest.param({"tags": (0,)}, ALLOWS, id="unknown-tag"),
    pytest.param({"tags": (DENY,) * 129}, UNREADABLE, id="too-many-entries"),
    pytest.param({"get": errno.EBADF}, UNREADABLE, id="no-answer"),
    pytest.param({"get": 0}, UNREADABLE, id="no-answer-and-no-error"),
    pytest.param({"tags": (DENY,), "end": errno.ENOMEM}, UNREADABLE, id="failed-entry"),
    pytest.param({"tags": (DENY,), "tag_result": -1}, UNREADABLE, id="failed-tag"),
    pytest.param({"volume": 0xFFFFFFFF ^ 0x00200000}, None, id="other-volume-options"),
    pytest.param({"volume": 0x00200000}, NO_OWNERS, id="ignored-ownership"),
    pytest.param({"volume_result": -1}, "is on a macOS volume whose options cannot be read", id="failed-volume"),
])
def test_only_a_list_that_reads_to_its_end_and_only_denies_passes(tmp_path, library, answers, reason):
    path = private(tmp_path / "secret.json")
    made = library(**answers)
    if reason is None:
        os.close(open_private(path, "SYNTHETIC"))
    else:
        assert refusal(path) == f"the file {reason}"
    assert made.freed == ("get" not in answers)


@pytest.mark.parametrize("error", [ImportError, AttributeError, OSError, ctypes.ArgumentError])
def test_a_missing_library_or_symbol_refuses(tmp_path, monkeypatch, error):
    def missing():
        raise error("synthetic")

    monkeypatch.setattr(private_files, "MACOS", True)
    monkeypatch.setattr(private_files, "_system_library", missing)
    assert refusal(private(tmp_path / "secret.json")) == f"the file {UNREADABLE}"
    assert refusal(tmp_path, directory=True) == f"the directory {UNREADABLE}"


def test_the_alarm_of_the_caller_passes_through_the_check(tmp_path, monkeypatch):
    def alarm():
        raise TimeoutError

    record = prepare_instance(tmp_path, "native", uuid4(), server_origin=ORIGIN)
    monkeypatch.setattr(private_files, "MACOS", True)
    monkeypatch.setattr(private_files, "_system_library", alarm)
    with pytest.raises(TimeoutError):
        read_instance(tmp_path / f"{record.boot_id}.json")


@pytest.mark.parametrize("opened", ["lease.py", "scripts"])
def test_a_lease_script_that_others_can_change_does_not_run(tmp_path, monkeypatch, opened):
    directory = tmp_path / "scripts"
    directory.mkdir(mode=0o700)
    script = private(directory / "lease.py")
    unsafe = (directory if opened == "scripts" else script).stat().st_ino
    monkeypatch.setattr(private_files, "MACOS", True)
    monkeypatch.setattr(private_files, "_ignores_ownership", lambda _descriptor: False)
    monkeypatch.setattr(private_files, "_acl_only_denies", lambda _descriptor: True)
    assert _safe_script(script)
    monkeypatch.setattr(private_files, "_acl_only_denies", lambda descriptor: os.fstat(descriptor).st_ino != unsafe)
    assert not _safe_script(script)


def status(monkeypatch, capsys, path):
    monkeypatch.setattr(sys, "argv", ["sessionyard", "status"])
    monkeypatch.setenv("AGENT_CHAT_INSTANCE_FILE", str(path))
    code = cli.main()
    output = capsys.readouterr()
    assert output.err == "" and str(path.parent) not in output.out
    return code, json.loads(output.out)


def test_the_cli_and_the_stdio_mode_say_why_they_refuse_a_file(tmp_path, monkeypatch, capsys):
    record = prepare_instance(tmp_path, "native", uuid4(), server_origin=ORIGIN)
    path = tmp_path / f"{record.boot_id}.json"
    path.chmod(0o644)
    assert status(monkeypatch, capsys, path) == (1, {"error": {
        "code": "BINDING_FILE_UNSAFE", "hint": "the file must have mode 0600",
    }})
    stdio.StdioSession(str(path))
    assert capsys.readouterr() == (
        "", "sessionyard-mcp: CONFIG_INVALID: the file gives access to its group or to others\n"
    )
    path.chmod(0o600)
    stdio.StdioSession(str(path))  # private, but no configuration: the code alone, in the answer of a tool
    assert capsys.readouterr() == ("", "")


def listing(path: Path) -> str:
    return subprocess.run(["/bin/ls", "-lde", str(path)], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def add_entry():
    """Add an entry with the chmod of the system and prove that it is there. A denied delete must go before pytest
    removes the directory."""
    changed = []

    def add(path: Path, entry: str, shown: str | None = None) -> None:
        changed.append(path)
        subprocess.run(["/bin/chmod", "+a", entry, str(path)], check=True)
        assert (shown or f"group:everyone {entry.split()[1]}") in listing(path)

    yield add
    for path in changed:
        if path.exists():
            subprocess.run(["/bin/chmod", "-N", str(path)], check=True)


@NEEDS_MACOS
@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_a_real_list_passes_only_when_it_denies(tmp_path, add_entry, directory):
    path = tmp_path / "state"
    path.mkdir(mode=0o700) if directory else private(path)
    what = "directory" if directory else "file"
    add_entry(path, "everyone deny delete")  # as on each home directory
    os.close(open_private(path, "SYNTHETIC", directory=directory))
    add_entry(path, "everyone allow read")
    assert refusal(path, directory=directory) == f"the {what} {ALLOWS}"
    subprocess.run(["/bin/chmod", "-N", str(path)], check=True)
    os.close(open_private(path, "SYNTHETIC", directory=directory))


@NEEDS_MACOS
def test_a_real_inherited_entry_refuses(tmp_path, add_entry):
    add_entry(tmp_path, "everyone allow read,file_inherit", "file_inherit")
    path = private(tmp_path / "secret.json")
    assert "inherited allow" in listing(path)
    assert refusal(path) == f"the file {ALLOWS}"


@NEEDS_MACOS
def test_a_real_volume_that_ignores_ownership_refuses(tmp_path):
    image, volume = tmp_path / "volume.dmg", tmp_path / "volume"
    volume.mkdir()
    hdiutil = "/usr/bin/hdiutil"
    subprocess.run([hdiutil, "create", "-size", "16m", "-fs", "HFS+", "-volname", "synthetic", str(image)], check=True)
    subprocess.run(
        [hdiutil, "attach", "-nobrowse", "-owners", "off", "-mountpoint", str(volume), str(image)], check=True
    )
    try:
        mounts = subprocess.run(["/sbin/mount"], check=True, capture_output=True, text=True).stdout
        assert any(f"{volume} (" in line and "noowners" in line for line in mounts.splitlines()), mounts
        assert refusal(private(volume / "secret.json")) == f"the file {NO_OWNERS}"
    finally:
        subprocess.run([hdiutil, "detach", "-force", str(volume)], check=True)


@NEEDS_MACOS
def test_the_real_library_reports_a_closed_descriptor(tmp_path):
    descriptor = os.open(tmp_path, os.O_RDONLY)
    os.close(descriptor)
    with pytest.raises(OSError):
        private_files._acl_only_denies(descriptor)


@NEEDS_MACOS
def test_each_reader_refuses_a_file_or_directory_that_a_real_list_opens(tmp_path, monkeypatch, capsys, add_entry):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    boot = uuid4()
    prepare_instance(state, "native", boot, server_origin=ORIGIN)
    record = state / f"{boot}.json"
    add_entry(record, "everyone allow read")
    unsafe = {"error": {"code": "BINDING_FILE_UNSAFE", "hint": f"the file {ALLOWS}"}}
    assert status(monkeypatch, capsys, record) == (1, unsafe)
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        prepare_instance(state, "native", boot, server_origin=ORIGIN)
    subprocess.run(["/bin/chmod", "-N", str(record)], check=True)

    add_entry(state, "everyone allow read")
    unsafe["error"]["hint"] = f"the directory {ALLOWS}"
    assert status(monkeypatch, capsys, record) == (1, unsafe)
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        prepare_instance(state, "native", uuid4(), server_origin=ORIGIN)
    os.utime(record, (1, 1))
    touch_instance(state, boot)
    discard_instance(state, boot)
    assert sweep_stale(state, uuid4()) == 0
    assert record.stat().st_mtime == 1, "a refused directory is not changed"
    subprocess.run(["/bin/chmod", "-N", str(state)], check=True)
    assert read_instance(record).boot_id == boot

    credential = private(tmp_path / "producer.json")
    add_entry(credential, "everyone allow read")
    with pytest.raises(HintedError, match="^PRODUCER_CREDENTIAL_UNSAFE$") as refused:
        read_credential(credential)
    assert refused.value.hint == f"the file {ALLOWS}"
    stdio.StdioSession(str(credential))
    assert capsys.readouterr() == ("", f"sessionyard-mcp: CONFIG_INVALID: the file {ALLOWS}\n")

    scripts = tmp_path / "scripts"
    scripts.mkdir(mode=0o700)
    script = private(scripts / "lease.py")
    for path in (script, scripts):
        assert _safe_script(script)
        add_entry(path, "everyone allow write")
        assert not _safe_script(script)
        subprocess.run(["/bin/chmod", "-N", str(path)], check=True)
