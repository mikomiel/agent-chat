import errno
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_chat import instance_file
from agent_chat.instance_file import prepare_instance
from agent_chat.models import ChatError

#: Windows has no mode; test_private_files_windows.py reads the access list of a new record there.
MODES = os.name != "nt"


def test_instance_secret_is_private_persistent_and_hidden_in_repr(tmp_path):
    boot = uuid4()
    first = prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    path = tmp_path / f"{boot}.json"
    assert not MODES or stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(first.token) == 64
    assert first.token not in repr(first)
    assert json.loads(path.read_text())["token"] == first.token
    assert prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test") == first
    resumed = prepare_instance(tmp_path, "native", uuid4(), server_origin="https://chat.test")
    assert resumed.token != first.token
    assert resumed.boot_id != first.boot_id


def test_read_instance_distinguishes_missing_from_unsafe(tmp_path, open_to_others):
    missing = tmp_path / f"{uuid4()}.json"
    with pytest.raises(ChatError, match="^BINDING_FILE_MISSING$"):
        instance_file.read_instance(missing)
    with pytest.raises(ChatError, match="^BINDING_FILE_MISSING$"):
        instance_file.read_instance(tmp_path / "gone" / missing.name)

    boot = uuid4()
    prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    record = tmp_path / f"{boot}.json"
    open_to_others(record)
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        instance_file.read_instance(record)


def test_read_instance_refuses_a_symlink_as_unsafe(tmp_path):
    target = tmp_path / "target"
    target.write_text("unrelated")
    link = tmp_path / f"{uuid4()}.json"
    link.symlink_to(target)
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        instance_file.read_instance(link)


def test_mismatched_or_partial_file_is_not_overwritten(tmp_path):
    boot = uuid4()
    prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    path = tmp_path / f"{boot}.json"
    original = path.read_bytes()
    with pytest.raises(ChatError, match="^BINDING_FILE_CONFLICT$"):
        prepare_instance(tmp_path, "another-native", boot, server_origin="https://chat.test")
    assert path.read_bytes() == original
    path.write_bytes(b'{"partial":')
    with pytest.raises(ChatError, match="^BINDING_FILE_INVALID$"):
        prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    assert path.read_bytes() == b'{"partial":'


@pytest.mark.parametrize("target", ["parent", "file"])
def test_unsafe_permissions_are_refused(tmp_path, open_to_others, target):
    boot = uuid4()
    prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    path = tmp_path if target == "parent" else tmp_path / f"{boot}.json"
    open_to_others(path)
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")


def test_symlink_file_is_never_followed(tmp_path):
    boot = uuid4()
    target = tmp_path / "other"
    target.write_text("unrelated")
    (tmp_path / f"{boot}.json").symlink_to(target)
    with pytest.raises((OSError, ChatError)) as refused:
        prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    if os.name == "nt":  # the open gives the link itself, and the check refuses it
        assert refused.value.code == "BINDING_FILE_UNSAFE"
    else:
        assert refused.value.errno == errno.ELOOP
    assert target.read_text() == "unrelated"


def test_write_failure_is_not_returned_as_persisted(monkeypatch, tmp_path):
    import agent_chat.instance_file as instance_file

    def fail_sync(_fd):
        raise OSError("synthetic persistence failure")

    boot = uuid4()
    with monkeypatch.context() as patch:
        patch.setattr(instance_file.os, "fsync", fail_sync)
        with pytest.raises(OSError, match="synthetic persistence failure"):
            prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    # A retry must reuse the bytes, and must complete fsync before returning.
    written = json.loads((tmp_path / f"{boot}.json").read_text())
    assert prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test").token == written["token"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no sync of a directory")
def test_a_new_record_whose_directory_cannot_be_synced_is_removed_and_an_older_one_stays(monkeypatch, tmp_path):
    sync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic directory failure")
        sync(fd)

    older, new = uuid4(), uuid4()
    kept = prepare_instance(tmp_path, "native", older, server_origin="https://chat.test")
    with monkeypatch.context() as patch:
        patch.setattr(instance_file.os, "fsync", fail_directory)
        for boot in (older, new):
            with pytest.raises(OSError, match="synthetic directory failure"):
                prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    assert [path.name for path in tmp_path.iterdir()] == [f"{older}.json"]
    assert prepare_instance(tmp_path, "native", older, server_origin="https://chat.test") == kept


def _age(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=os.name == "nt")  # Windows can only follow


def test_sweep_unlinks_only_stale_sibling_records(tmp_path):
    origin = "https://chat.test"
    own, stale, fresh = (prepare_instance(tmp_path, f"n{i}", uuid4(), server_origin=origin) for i in range(3))
    beyond = instance_file.SWEEP_STALE_SECONDS
    _age(tmp_path / f"{own.boot_id}.json", 10 * beyond)  # own file is never swept, however old
    _age(tmp_path / f"{stale.boot_id}.json", beyond + 60)
    _age(tmp_path / f"{fresh.boot_id}.json", beyond - 60)
    other = tmp_path / "notes.txt"
    other.write_text("keep")
    wrong_case = tmp_path / f"{uuid4()}.json".upper()
    wrong_case.write_text("{}")
    target = tmp_path / "target"
    target.write_text("unrelated")
    link = tmp_path / f"{uuid4()}.json"
    link.symlink_to(target)
    folder = tmp_path / f"{uuid4()}.json"
    folder.mkdir()
    for path in (other, wrong_case, target, link, folder):
        _age(path, 10 * beyond)
    assert instance_file.sweep_stale(tmp_path, own.boot_id) == 1
    assert not (tmp_path / f"{stale.boot_id}.json").exists()
    assert (tmp_path / f"{own.boot_id}.json").exists() and (tmp_path / f"{fresh.boot_id}.json").exists()
    assert other.exists() and wrong_case.exists() and link.is_symlink() and target.exists() and folder.is_dir()
    # Content is never read: a stale record that is not even JSON goes the same way.
    junk = tmp_path / f"{uuid4()}.json"
    junk.write_bytes(b"not json")
    _age(junk, beyond + 60)
    assert instance_file.sweep_stale(tmp_path, own.boot_id) == 1 and not junk.exists()


def test_sweep_examines_a_bounded_number_of_names(tmp_path):
    for _ in range(instance_file.SWEEP_NAMES + 20):
        path = tmp_path / f"{uuid4()}.json"
        path.write_text("{}")
        _age(path, 10 * instance_file.SWEEP_STALE_SECONDS)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == instance_file.SWEEP_NAMES
    assert len(list(tmp_path.glob("*.json"))) == 20
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 20
    assert list(tmp_path.iterdir()) == []


def test_sweep_cursor_persists_across_processes(tmp_path):
    tmp_path.chmod(0o700)
    for i in range(instance_file.SWEEP_NAMES + 10):
        (tmp_path / f"00000000-0000-4000-8000-{i:012x}.json").write_text("{}")
    stale = [tmp_path / f"ffffffff-0000-4000-8000-{i:012x}.json" for i in range(5)]
    for path in stale:
        path.write_text("{}")
        _age(path, 10 * instance_file.SWEEP_STALE_SECONDS)
    repo = str(Path(__file__).resolve().parents[2])
    code = (
        "import sys; from pathlib import Path; from uuid import UUID; "
        "from agent_chat.instance_file import sweep_stale; "
        "print(sweep_stale(Path(sys.argv[1]), UUID(sys.argv[2])))"
    )
    env = {**os.environ, "PYTHONPATH": repo, "PYTHONDONTWRITEBYTECODE": "1"}
    def run() -> int:
        done = subprocess.run(
            [sys.executable, "-c", code, str(tmp_path), str(uuid4())],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return int(done.stdout.strip())
    assert run() == 0
    cursor = tmp_path / ".sweep-cursor"
    assert not MODES or stat.S_IMODE(cursor.stat().st_mode) == 0o600
    assert all(path.exists() for path in stale)
    assert run() == len(stale)
    assert not any(path.exists() for path in stale)
    assert not cursor.exists()


@pytest.mark.skipif(sys.platform in ("darwin", "win32"), reason="macOS and Windows have only Unicode file names")
def test_sweep_goes_on_after_a_page_that_ends_with_a_name_that_is_not_utf8(tmp_path):
    tmp_path.chmod(0o700)
    for i in range(instance_file.SWEEP_NAMES - 1):
        (tmp_path / f"00000000-0000-4000-8000-{i:012x}.json").write_text("{}")
    Path(os.fsdecode(os.fsencode(tmp_path) + b"/1\xff")).write_text("")
    stale = tmp_path / "ffffffff-0000-4000-8000-000000000000.json"
    stale.write_text("{}")
    _age(stale, 10 * instance_file.SWEEP_STALE_SECONDS)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0
    assert [name for name in os.listdir(tmp_path) if name.startswith(".")] == [".sweep-cursor"]
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1 and not stale.exists()


@pytest.mark.parametrize("kind", ["symlink", "mode", "corrupt", "too_long"])
def test_sweep_ignores_unsafe_sweep_cursor(tmp_path, open_to_others, kind):
    tmp_path.chmod(0o700)
    stale = tmp_path / f"{uuid4()}.json"
    stale.write_text("{}")
    _age(stale, 10 * instance_file.SWEEP_STALE_SECONDS)
    cursor = tmp_path / ".sweep-cursor"
    target = tmp_path / "target.txt"
    target.write_text("ffffffff-0000-4000-8000-000000000000.json\n")
    if kind == "symlink":
        cursor.symlink_to(target)
    elif kind == "mode":
        cursor.write_text("ffffffff-0000-4000-8000-000000000000.json\n")
        open_to_others(cursor)
    elif kind == "corrupt":
        cursor.write_bytes(b"\xff\xfe/bad\0\n")
    else:
        cursor.write_text("a" * 81 + "\n")
    directory_fd = instance_file._directory(tmp_path)
    try:
        assert instance_file._read_sweep_cursor(directory_fd) == ""
    finally:
        os.close(directory_fd)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1
    assert not stale.exists()
    assert target.exists() and target.read_text() == "ffffffff-0000-4000-8000-000000000000.json\n"


def test_sweep_cursor_clears_stale_entries_behind_many_fresh_files(tmp_path):
    stale = []
    for i in range(320):
        path = tmp_path / f"{uuid4()}.json"
        path.write_text("{}")
        if i < 20:
            stale.append(path)
            _age(path, 10 * instance_file.SWEEP_STALE_SECONDS)
    own = uuid4()
    for _ in range(3):
        instance_file.sweep_stale(tmp_path, own)
    assert not any(path.exists() for path in stale)


def test_sweep_and_touch_ignore_an_unusable_directory(tmp_path, open_to_others):
    boot = uuid4()
    assert instance_file.sweep_stale(tmp_path / "missing", boot) == 0
    instance_file.touch_instance(tmp_path / "missing", boot)
    stale = tmp_path / f"{uuid4()}.json"
    stale.write_text("{}")
    _age(stale, 10 * instance_file.SWEEP_STALE_SECONDS)
    open_to_others(tmp_path)  # not private: refused as every other directory use is
    assert instance_file.sweep_stale(tmp_path, boot) == 0 and stale.exists()


def test_sweep_survives_a_failing_directory_listing_or_close(tmp_path, monkeypatch):
    stale = tmp_path / f"{uuid4()}.json"
    stale.write_text("{}")
    _age(stale, 10 * instance_file.SWEEP_STALE_SECONDS)
    real_listdir, real_close = os.listdir, os.close

    def failing_listdir(_target):
        raise OSError(errno.EIO, "listing failed")

    monkeypatch.setattr(os, "listdir", failing_listdir)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and stale.exists()
    monkeypatch.setattr(os, "listdir", real_listdir)

    def failing_close(descriptor):
        real_close(descriptor)
        raise OSError(errno.EIO, "close failed")

    monkeypatch.setattr(os, "close", failing_close)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1 and not stale.exists()


@pytest.mark.parametrize(
    ("error", "close_fails"),
    [(TimeoutError("worker interrupted"), False), (OSError(errno.EROFS, "read-only"), False),
     (TimeoutError("worker interrupted"), True)],
)
def test_discard_never_raises_and_always_closes(tmp_path, monkeypatch, error, close_fails):
    boot_id = uuid4()
    prepare_instance(tmp_path, "native", boot_id, server_origin="http://127.0.0.1:1")
    real_close = os.close
    closed: list[int] = []

    def failing_unlink(*args, **kwargs):
        raise error

    def failing_close(fd):
        real_close(fd)
        closed.append(fd)
        if close_fails:
            raise OSError(errno.EBADF, "close failed")

    monkeypatch.setattr(instance_file.os, "unlink", failing_unlink)
    monkeypatch.setattr(instance_file.os, "close", failing_close)
    instance_file.discard_instance(tmp_path, boot_id)  # neither the unlink failure nor the close failure is raised
    assert len(closed) == 1
    assert (tmp_path / f"{boot_id}.json").exists()  # a failed removal leaves the file


def test_touch_advances_only_the_own_record_and_never_follows_a_link(tmp_path):
    first = prepare_instance(tmp_path, "a", uuid4(), server_origin="https://chat.test")
    second = prepare_instance(tmp_path, "b", uuid4(), server_origin="https://chat.test")
    for record in (first, second):
        _age(tmp_path / f"{record.boot_id}.json", 600)
    instance_file.touch_instance(tmp_path, first.boot_id)
    assert (tmp_path / f"{first.boot_id}.json").stat().st_mtime > time.time() - 60
    assert (tmp_path / f"{second.boot_id}.json").stat().st_mtime < time.time() - 500
    target = tmp_path / "target"
    target.write_text("x")
    _age(target, 600)
    link_boot = uuid4()
    (tmp_path / f"{link_boot}.json").symlink_to(target)
    instance_file.touch_instance(tmp_path, link_boot)
    assert target.stat().st_mtime < time.time() - 500


ORIGIN = "https://chat.test"
HALF = instance_file.SWEEP_STALE_SECONDS / 2


class _HeldSweep:
    """A sibling's sweep on a clock the test moves, whose unlinks wait for `release`: a process paused before them."""

    def __init__(self, directory, monkeypatch):
        self.directory, self.offset, self.held = directory, 0.0, []
        self.unlink = os.unlink
        monkeypatch.setattr(instance_file, "time", SimpleNamespace(time=lambda: time.time() + self.offset))
        monkeypatch.setattr(os, "unlink", lambda name, *, dir_fd=None: self.held.append(Path(name).name))

    def run(self):
        instance_file.sweep_stale(self.directory, uuid4())

    def release(self):
        for name in self.held:
            try:
                self.unlink(self.directory / name)
            except FileNotFoundError:
                pass
        self.held.clear()


def _record(directory, age):
    secret = prepare_instance(directory, "native", uuid4(), server_origin=ORIGIN)
    path = directory / f"{secret.boot_id}.json"
    _age(path, age)
    return secret, path


def test_a_join_refuses_a_record_that_a_paused_sweep_already_read_as_stale(tmp_path, monkeypatch):
    secret, path = _record(tmp_path, instance_file.SWEEP_STALE_SECONDS + 60)
    before = path.stat().st_mtime_ns
    sweep = _HeldSweep(tmp_path, monkeypatch)
    sweep.run()
    assert sweep.held == [path.name]
    for _ in range(2):  # a refusal that refreshed the record would let the second attempt accept it
        with pytest.raises(ChatError, match="^STALE_INSTANCE$"):
            prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN)
        assert path.stat().st_mtime_ns == before
    sweep.release()
    assert not path.exists()


def test_a_join_accepts_and_refreshes_only_a_record_younger_than_half_the_sweep_limit(tmp_path):
    secret, path = _record(tmp_path, HALF - 60)
    assert prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN) == secret
    assert path.stat().st_mtime > time.time() - 60
    _age(path, HALF + 60)
    with pytest.raises(ChatError, match="^STALE_INSTANCE$"):
        prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN)


@pytest.mark.parametrize("released", ["at-once", "after-the-join"])
@pytest.mark.parametrize(
    ("age", "pause"),
    [(instance_file.SWEEP_STALE_SECONDS + 60, 0.0), (HALF - 60, HALF + 200)],
    ids=["stale-before-the-join", "stale-while-the-join-is-paused"],
)
def test_no_interleaving_with_a_sweep_leaves_a_join_without_its_record(tmp_path, monkeypatch, age, pause, released):
    """Pause the join before each of its file system calls in turn, and let a sibling sweep in that pause."""
    real = {name: getattr(os, name) for name in ("open", "fstat", "fsync", "utime", "close")}
    pauses = []  # (the call the join was paused before, whether the sweep then read the record as stale)
    refusals = 0

    def join_paused_before(number, patch):
        """The joined secret or None, its record's path, and whether the join got as far as that call."""
        secret, path = _record(tmp_path, age)
        sweep = _HeldSweep(tmp_path, patch)
        remaining = [number]

        def restore():
            for name, function in real.items():
                patch.setattr(os, name, function)

        def hook(name):
            def call(*args, **kwargs):
                if remaining[0] == 0:
                    restore()  # the sweep and the rest of the join run on the real calls
                    sweep.offset = pause
                    sweep.run()
                    pauses.append((name, bool(sweep.held)))
                    if released == "at-once":
                        sweep.release()
                remaining[0] -= 1
                return real[name](*args, **kwargs)

            return call

        for name in real:
            patch.setattr(os, name, hook(name))
        try:
            joined = prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN)
        except ChatError as error:
            assert error.code == "STALE_INSTANCE", pauses[-1:]
            joined = None
        restore()
        sweep.release()
        return joined, path, remaining[0] < 0

    for number in range(50):
        with monkeypatch.context() as patch:
            joined, path, reached = join_paused_before(number, patch)
        if joined is None:
            refusals += 1
        else:
            assert path.exists(), f"the join runs without its record: {pauses[-1:]}"
            assert instance_file.read_instance(path) == joined
        path.unlink(missing_ok=True)
        if not reached:
            break
    else:
        pytest.fail("the join never ran to its end without a pause")
    opened = {"open"} if os.name != "nt" else set()  # Windows opens with a call of its own
    assert {"fstat", "close"} | opened <= {name for name, _stale in pauses}
    assert refusals and any(stale for _name, stale in pauses)


def test_a_clock_that_steps_back_after_the_sweep_read_it_does_not_hide_a_stale_record(tmp_path, monkeypatch):
    secret, path = _record(tmp_path, instance_file.SWEEP_STALE_SECONDS + 60)
    sweep = _HeldSweep(tmp_path, monkeypatch)
    sweep.run()
    assert sweep.held == [path.name]
    sweep.offset = -(HALF - 60)
    with pytest.raises(ChatError, match="^STALE_INSTANCE$"):
        prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN)


@pytest.mark.parametrize("replaced", [False, True])
def test_a_young_record_that_goes_while_the_join_refreshes_it_is_refused(tmp_path, monkeypatch, replaced):
    secret, path = _record(tmp_path, 0)
    real = instance_file.touch

    def remove_first(target, *args, **kwargs):
        content = path.read_bytes()
        path.unlink()
        if replaced:
            path.write_bytes(content)
            path.chmod(0o600)
        real(target, *args, **kwargs)

    monkeypatch.setattr(instance_file, "touch", remove_first)
    with pytest.raises(ChatError, match="^STALE_INSTANCE$"):
        prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN)


def test_a_timeout_while_a_join_refreshes_its_record_ends_the_join(tmp_path, monkeypatch):
    secret, _path = _record(tmp_path, 0)

    def alarm(*_args, **_kwargs):
        raise TimeoutError("worker interrupted")

    monkeypatch.setattr(instance_file, "touch", alarm)
    with pytest.raises(TimeoutError, match="worker interrupted"):
        prepare_instance(tmp_path, "native", secret.boot_id, server_origin=ORIGIN)


def test_a_record_removed_while_a_reader_opens_it_is_missing_and_not_unsafe(tmp_path, monkeypatch):
    _secret, path = _record(tmp_path, 0)
    real = os.fdopen

    def remove_after_open(*args, **kwargs):
        path.unlink()
        return real(*args, **kwargs)

    monkeypatch.setattr(os, "fdopen", remove_after_open)
    with pytest.raises(ChatError, match="^BINDING_FILE_MISSING$"):
        instance_file.read_instance(path)
