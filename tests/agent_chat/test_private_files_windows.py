"""The rule for a private file on Windows.

`windows_access` judges the bytes of a security descriptor, so its tests run on each system. The tests with
`NEEDS_WINDOWS` use real files, icacls and the API, and only the CI job `windows` runs them.
"""

import ctypes
import os
import struct
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from agent_chat import instance_file, private_files
from agent_chat.contract import ChatError, HintedError
from agent_chat.instance_file import discard_instance, prepare_instance, read_instance, sweep_stale
from agent_chat.mcp import stdio
from agent_chat.private_files import open_private, windows_access
from agent_chat.producer import read_credential

NEEDS_WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="only Windows has these files and access lists")
ORIGIN = "https://chat.example.test"
USER, OTHER = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"
SYSTEM, ADMINISTRATORS, OWNER_RIGHTS = "S-1-5-18", "S-1-5-32-544", "S-1-3-4"
EVERYONE, CREATOR_OWNER = "S-1-1-0", "S-1-3-0"
ALLOWED, DENIED, INHERITED, INHERIT_ONLY, TO_ALL_BELOW = 0, 1, 0x10, 0x08, 0x03
OPEN = "has a Windows access list that allows access to others; icacls shows it"
NO_LIST = "has no Windows access list, so each user has access"


def identifier(text):
    _, _, authority, *parts = text.split("-")
    return struct.pack("<BB", 1, len(parts)) + int(authority).to_bytes(6, "big") + struct.pack(
        f"<{len(parts)}I", *map(int, parts)
    )


def entry(who, kind=ALLOWED, flags=0):
    body = struct.pack("<I", 0x001F01FF) + identifier(who)
    return struct.pack("<BBH", kind, flags, 4 + len(body)) + body


def descriptor(*entries, owner=USER, control=0x8004, count=None):
    """A self-relative security descriptor. `control` is SE_SELF_RELATIVE and SE_DACL_PRESENT."""
    name, body = identifier(owner), b"".join(entries)
    head = struct.pack("<BBHIIII", 1, 0, control, 20, 0, 0, 20 + len(name))
    size = struct.pack("<BBHHH", 2, 0, 8 + len(body), len(entries) if count is None else count, 0)
    return head + name + size + body


@pytest.mark.parametrize("directory", [False, True])
def test_only_the_user_the_system_and_the_administrators_may_have_access(directory):
    def judge(security):
        return windows_access(security, USER, directory=directory)

    trusted = [entry(who) for who in (USER, SYSTEM, ADMINISTRATORS, OWNER_RIGHTS)]
    for owner in (USER, SYSTEM, ADMINISTRATORS):
        assert judge(descriptor(*trusted, owner=owner)) is None
    for owner in (OTHER, OWNER_RIGHTS, EVERYONE):
        assert judge(descriptor(*trusted, owner=owner)) == "belongs to another user"
    assert judge(descriptor()) is None  # an empty list gives nobody access
    for who in (OTHER, EVERYONE, CREATOR_OWNER, "S-1-5-11", "S-1-5-32-545"):
        for flags in (0, INHERITED):
            assert judge(descriptor(*trusted, entry(who, flags=flags))) == OPEN
        for kind in (DENIED, 6, 10, 12):
            assert judge(descriptor(entry(who, kind), *trusted)) is None


def test_an_entry_only_for_inheritance_counts_in_a_directory_and_not_in_a_file():
    security = descriptor(entry(USER), entry(CREATOR_OWNER, flags=INHERIT_ONLY | TO_ALL_BELOW))
    assert windows_access(security, USER, directory=False) is None
    assert windows_access(security, USER, directory=True) == OPEN


def test_a_missing_list_gives_everyone_access():
    present = descriptor(entry(USER))
    absent = descriptor(entry(USER), control=0x8000)
    null = present[:16] + bytes(4) + present[20:]
    assert windows_access(absent, USER, directory=False) == windows_access(null, USER, directory=False) == NO_LIST


@pytest.mark.parametrize("kind", [2, 4, 5, 9, 11, 0x11, 0xFF])
def test_an_entry_that_is_neither_a_plain_grant_nor_a_denial_refuses(kind):
    """9 is a grant with a condition, 5 one for an object. This code reads neither, also when it names the user."""
    assert windows_access(descriptor(entry(USER, kind)), USER, directory=False) == OPEN


@pytest.mark.parametrize("security", [
    b"", descriptor(entry(USER))[:-4], descriptor(entry(USER), count=2), descriptor(entry(USER), control=0x0004),
    descriptor(struct.pack("<BBH", ALLOWED, 0, 0)), descriptor(struct.pack("<BBH", DENIED, 0, 4)),
    descriptor()[:20] + b"\2" + descriptor()[21:], bytes(20),
])
def test_a_form_that_is_not_known_raises(security):
    with pytest.raises((ValueError, struct.error)):
        windows_access(security, USER, directory=False)


def refusal(path, **rule):
    """The reason of a refusal. Neither the error nor its reason names the path."""
    with pytest.raises(HintedError, match="^SYNTHETIC$") as refused:
        os.close(open_private(path, "SYNTHETIC", **rule))
    assert str(path) not in refused.value.hint
    return refused.value.hint


def icacls(path, *arguments):
    subprocess.run(["icacls", str(path), *arguments], check=True, capture_output=True)


@pytest.fixture
def secret(tmp_path):
    path = tmp_path / "secret.json"
    path.write_text("{}", encoding="utf-8")
    return path


@NEEDS_WINDOWS
def test_a_link_a_wrong_type_and_a_second_name_are_refused(tmp_path, secret):
    os.close(open_private(secret, "SYNTHETIC", mode=0o600))  # a mode has no meaning on Windows
    os.close(open_private(tmp_path, "SYNTHETIC", mode=0o700, directory=True))
    link, folder_link, junction = tmp_path / "link.json", tmp_path / "folder-link", tmp_path / "junction"
    link.symlink_to(secret)
    folder_link.symlink_to(tmp_path, target_is_directory=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(tmp_path)], check=True, capture_output=True)
    reparse = "is a symbolic link, a junction or another reparse point"
    assert refusal(link) == f"the file {reparse}"
    for path in (folder_link, junction):
        assert refusal(path, directory=True) == f"the directory {reparse}"
    assert refusal(tmp_path) == "the file is not a regular file"
    assert refusal(secret, directory=True) == "the directory is not a directory"
    os.link(secret, tmp_path / "second.json")
    assert refusal(secret) == "the file has more than one hard link"
    with pytest.raises(FileNotFoundError):
        open_private(tmp_path / "missing.json", "SYNTHETIC")
    with pytest.raises(ValueError):
        open_private(f"{secret}\0", "SYNTHETIC")


@NEEDS_WINDOWS
def test_a_device_and_a_pipe_are_refused():
    assert refusal(r"\\.\NUL") == "the file is not a regular file"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateNamedPipeW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    name = rf"\\.\pipe\sessionyard-test-{uuid4()}"
    pipe = kernel.CreateNamedPipeW(ctypes.c_wchar_p(name), 3, 0, 1, 512, 512, 0, None)  # PIPE_ACCESS_DUPLEX
    assert pipe != ctypes.c_void_p(-1).value
    try:
        assert refusal(name) == "the file is not a regular file"
    finally:
        kernel.CloseHandle(pipe)


@NEEDS_WINDOWS
def test_an_access_list_that_lets_others_in_is_refused(tmp_path, secret):
    icacls(secret, "/grant", f"*{EVERYONE}:(R)")
    assert refusal(secret) == f"the file {OPEN}"
    icacls(secret, "/remove:g", f"*{EVERYONE}")
    icacls(secret, "/deny", "*S-1-5-32-546:(W)")  # a denial for Guests gives nobody access
    os.close(open_private(secret, "SYNTHETIC"))

    folder = tmp_path / "folder"
    folder.mkdir()
    icacls(folder, "/grant", f"*{EVERYONE}:(OI)(IO)(R)")  # no access to the directory, only to later files in it
    assert refusal(folder, directory=True) == f"the directory {OPEN}"
    inherited = folder / "inherited.json"
    inherited.write_text("{}", encoding="utf-8")
    assert refusal(inherited) == f"the file {OPEN}"


@NEEDS_WINDOWS
def test_another_owner_and_a_missing_list_are_refused(secret):
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    text = ctypes.c_wchar_p(str(secret))
    # SE_FILE_OBJECT, and DACL_SECURITY_INFORMATION without inheritance and without a list: the NULL list.
    change = ctypes.c_uint32(0x80000004)
    assert security.SetNamedSecurityInfoW(text, 1, change, None, None, None, None) == 0
    assert refusal(secret) == f"the file {NO_LIST}"
    icacls(secret, "/setowner", "*S-1-5-32-545")  # Users; it needs the restore privilege of an administrator
    assert refusal(secret) == "the file belongs to another user"


@NEEDS_WINDOWS
def test_what_cannot_be_read_and_a_volume_without_lists_are_refused(secret, monkeypatch):
    def volume(flags, result):
        def call(_handle, _name, _size, _serial, _length, answer, _system, _system_size):
            answer._obj.value = flags
            return result
        return call

    monkeypatch.setattr(private_files, "_GetVolumeInformation", volume(0, 1))
    assert refusal(secret) == "the file is on a Windows volume without access lists"
    unreadable = "the file has a Windows owner, access list or volume that cannot be read"
    monkeypatch.setattr(private_files, "_GetVolumeInformation", volume(8, 0))
    assert refusal(secret) == unreadable
    monkeypatch.undo()
    monkeypatch.setattr(private_files, "_GetKernelObjectSecurity", lambda *_arguments: 0)
    assert refusal(secret) == unreadable


@NEEDS_WINDOWS
def test_a_new_record_gets_its_own_list_when_it_is_created(tmp_path, monkeypatch):
    """The directory gives everyone access to each new file, and the record does not take that."""
    boot = uuid4()
    icacls(tmp_path, "/grant", f"*{EVERYONE}:(OI)(CI)(R)")
    folder = private_files._windows_open(tmp_path, private_files._GENERIC_READ)
    try:
        descriptor = private_files.create_private(f"{boot}.json", folder)
        try:
            private_files.check_private(descriptor, "SYNTHETIC")
        finally:
            os.close(descriptor)
        with pytest.raises(FileExistsError):
            private_files.create_private(f"{boot}.json", folder)
    finally:
        os.close(folder)
    shown = subprocess.run(["icacls", str(tmp_path / f"{boot}.json")], check=True, capture_output=True, text=True)
    assert shown.stdout.count(":(F)") == 3 and "(I)" not in shown.stdout


@NEEDS_WINDOWS
def test_an_open_directory_keeps_its_name_and_its_parents_keep_theirs(tmp_path):
    state = tmp_path / "parent" / "state"
    state.mkdir(parents=True)
    held = instance_file._directory(state)
    try:
        for path in (state, state.parent):
            with pytest.raises(PermissionError):
                path.rename(path.with_name("moved"))
        name, _ = private_files.locate("record.json", held)
        assert os.path.samefile(Path(name).parent, state)
    finally:
        os.close(held)
    state.rename(state.with_name("moved"))


@NEEDS_WINDOWS
def test_each_reader_refuses_a_file_or_directory_that_a_real_list_opens(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    boot = uuid4()
    prepare_instance(state, "native", boot, server_origin=ORIGIN)
    record = state / f"{boot}.json"
    for path, what in ((record, "the file"), (state, "the directory")):
        icacls(path, "/grant", f"*{EVERYONE}:(R)")
        with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$") as refused:
            read_instance(record)
        assert refused.value.hint == f"{what} {OPEN}"
        with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
            prepare_instance(state, "native", boot, server_origin=ORIGIN)
        if path == record:
            icacls(path, "/remove:g", f"*{EVERYONE}")
    os.utime(record, (1, 1))
    discard_instance(state, boot)
    assert sweep_stale(state, uuid4()) == 0
    assert record.exists(), "a refused directory is not changed"
    icacls(state, "/remove:g", f"*{EVERYONE}")
    assert read_instance(record).boot_id == boot
    discard_instance(state, boot)
    assert not record.exists()

    credential = tmp_path / "producer.json"
    credential.write_text("{}", encoding="utf-8")
    icacls(credential, "/grant", f"*{EVERYONE}:(R)")
    with pytest.raises(HintedError, match="^PRODUCER_CREDENTIAL_UNSAFE$") as refused:
        read_credential(credential)
    assert refused.value.hint == f"the file {OPEN}"
    stdio.StdioSession(str(credential))
    assert capsys.readouterr() == ("", f"sessionyard-mcp: CONFIG_INVALID: the file {OPEN}\n")
