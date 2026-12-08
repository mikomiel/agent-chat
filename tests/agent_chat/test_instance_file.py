import contextlib
import errno
import fcntl
import gc
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from agent_chat import instance_file
from agent_chat.instance_file import prepare_instance
from agent_chat.models import ChatError

ROOT = Path(__file__).resolve().parents[2]


def test_instance_secret_is_private_persistent_and_hidden_in_repr(tmp_path):
    boot = uuid4()
    first = prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    path = tmp_path / f"{boot}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(first.token) == 64
    assert first.token not in repr(first)
    assert json.loads(path.read_text())["token"] == first.token
    assert prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test") == first
    resumed = prepare_instance(tmp_path, "native", uuid4(), server_origin="https://chat.test")
    assert resumed.token != first.token
    assert resumed.boot_id != first.boot_id


def test_read_instance_distinguishes_missing_from_unsafe(tmp_path):
    missing = tmp_path / f"{uuid4()}.json"
    with pytest.raises(ChatError, match="^BINDING_FILE_MISSING$"):
        instance_file.read_instance(missing)
    with pytest.raises(ChatError, match="^BINDING_FILE_MISSING$"):
        instance_file.read_instance(tmp_path / "gone" / missing.name)

    boot = uuid4()
    prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    record = tmp_path / f"{boot}.json"
    record.chmod(0o644)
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
def test_unsafe_permissions_are_refused(tmp_path, target):
    boot = uuid4()
    prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
    path = tmp_path if target == "parent" else tmp_path / f"{boot}.json"
    path.chmod(0o755 if target == "parent" else 0o644)
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")


def test_symlink_file_is_never_followed(tmp_path):
    boot = uuid4()
    target = tmp_path / "other"
    target.write_text("unrelated")
    (tmp_path / f"{boot}.json").symlink_to(target)
    with pytest.raises(OSError) as refused:
        prepare_instance(tmp_path, "native", boot, server_origin="https://chat.test")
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


def _age(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


def test_sweep_unlinks_only_stale_sibling_records(tmp_path):
    origin = "https://chat.test"
    own, stale, fresh = (prepare_instance(tmp_path, f"n{i}", uuid4(), server_origin=origin) for i in range(3))
    instance_file.release_instance(stale)  # its owner has exited; the owners of the others still hold their records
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
    assert len(list(tmp_path.iterdir())) == 20


def test_sweep_and_touch_ignore_an_unusable_directory(tmp_path):
    boot = uuid4()
    assert instance_file.sweep_stale(tmp_path / "missing", boot) == 0
    instance_file.touch_instance(tmp_path / "missing", boot)
    stale = tmp_path / f"{uuid4()}.json"
    stale.write_text("{}")
    _age(stale, 10 * instance_file.SWEEP_STALE_SECONDS)
    tmp_path.chmod(0o755)  # not private: refused as every other directory use is
    assert instance_file.sweep_stale(tmp_path, boot) == 0 and stale.exists()


def test_sweep_survives_a_failing_directory_listing_or_close(tmp_path, monkeypatch):
    stale = tmp_path / f"{uuid4()}.json"
    stale.write_text("{}")
    _age(stale, 10 * instance_file.SWEEP_STALE_SECONDS)
    real_listdir, real_close = os.listdir, os.close

    def failing_listdir(target):
        if isinstance(target, int):
            raise OSError(errno.EIO, "listing failed")
        return real_listdir(target)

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
    secret = prepare_instance(tmp_path, "native", boot_id, server_origin="http://127.0.0.1:1")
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
    instance_file.discard_instance(tmp_path, secret)  # neither the unlink failure nor the close failure is raised
    assert len(closed) == 1  # the directory; the lock is a file object that closes itself
    assert secret.lock is not None and secret.lock.closed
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


# The sweep and an adoption meet on one record. Each test below pauses one of them at a seam on `os` or `fcntl` and
# runs the other to the end, so that every interleaving is exact and none is raced.
ORIGIN = "https://chat.test"
FD_DIRECTORY = "/proc/self/fd"  # Linux, the only platform this package supports


def _stale_record(tmp_path, damage=None):
    """The record that an earlier attempt of one boot left, damaged if asked, untouched for two hours.

    The earlier attempt has ended, so it holds nothing: its lock is given up, as the kernel does when a process ends.
    """
    boot = uuid4()
    instance_file.release_instance(prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN))
    path = tmp_path / f"{boot}.json"
    if damage is not None:
        damage(path)
    _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
    return boot, path


def _token(path):
    return json.loads(path.read_text())["token"]


def _live(path):
    return path.stat().st_mtime > time.time() - 60


def _descriptors(directory):
    """The descriptors of this process that point into `directory`: a socket that another thread closes is not one."""
    found = set()
    for name in os.listdir(FD_DIRECTORY):
        try:
            target = os.readlink(f"{FD_DIRECTORY}/{name}")
        except FileNotFoundError:
            continue  # the listing's own descriptor, closed again
        if target == str(directory.resolve()) or target.startswith(f"{directory.resolve()}/"):
            found.add(int(name))
    return found


@contextlib.contextmanager
def _bounded(seconds=5):
    """Fail instead of hanging: a read that waits on a FIFO or on a lock is the defect these tests look for."""

    def expired(_signum, _frame):
        raise AssertionError(f"blocked for {seconds} seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _opens(monkeypatch):
    """The `(name, flags)` of every open relative to a directory descriptor, which is how the module opens a record."""
    opened, real_open = [], os.open

    def tracking(path, flags, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            opened.append((path, flags))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", tracking)
    return opened


def _after_the_sweeps_check(monkeypatch, path, action):
    """Run `action` once, right after the sweep's first stat of `path`: between its age check and its removal."""
    real_stat, ran = os.stat, []

    def stat_then_act(target, *args, **kwargs):
        result = real_stat(target, *args, **kwargs)
        if target == path.name and kwargs.get("dir_fd") is not None and not ran:
            ran.append(target)
            action()
        return result

    monkeypatch.setattr(os, "stat", stat_then_act)
    return ran


def _before_the_first_lock(monkeypatch, action):
    """Run `action` once, just before the first `flock`: after a sweep opened its record and before it locks it."""
    real_flock, ran = fcntl.flock, []

    def act_then_lock(fd, operation):
        if not ran:
            ran.append(operation)
            action()
        return real_flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", act_then_lock)
    return ran


def _replace(path, content="fresh"):
    """Another file takes the name, as a removal and a new join would do between two calls of a sweep."""
    new = path.with_name("new")
    new.write_text(content)
    new.chmod(0o600)
    os.replace(new, path)


def test_a_sweep_that_has_checked_a_record_leaves_it_when_a_retry_adopts_it_first(tmp_path, monkeypatch):
    """Fails on bcbf962: the sweep unlinked the record by name after a retry of its boot had adopted it."""
    boot, path = _stale_record(tmp_path)
    adopted = []
    ran = _after_the_sweeps_check(
        monkeypatch, path, lambda: adopted.append(prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN))
    )
    removed = instance_file.sweep_stale(tmp_path, uuid4())
    assert ran
    assert path.exists(), "the sweep removed the record that a retry had adopted"
    assert removed == 0 and _token(path) == adopted[0].token


def test_a_retry_that_waits_for_the_lock_creates_the_record_that_the_sweep_removed(tmp_path, monkeypatch):
    """Fails on bcbf962: the retry adopted a record that the sweep then removed, so its secret had no file."""
    boot, path = _stale_record(tmp_path)
    earlier = _token(path)
    waiting, outcome = threading.Event(), {}
    real_flock, real_unlink = fcntl.flock, os.unlink

    def flock(fd, operation):
        if operation == fcntl.LOCK_SH:
            waiting.set()
        return real_flock(fd, operation)

    def retry():
        try:
            outcome["secret"] = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
        except BaseException as error:  # the test thread reports it
            outcome["error"] = error

    retrying = threading.Thread(target=retry, daemon=True)

    def unlink(target, *args, **kwargs):
        if not retrying.ident:  # the sweep's own removal, with its exclusive lock held: the retry runs up to the lock
            retrying.start()
            deadline = time.monotonic() + 5
            while retrying.is_alive() and not waiting.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.2)  # long enough for it to block in the lock; the outcome is the same if it is a moment late
        return real_unlink(target, *args, **kwargs)

    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(os, "unlink", unlink)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1
    retrying.join(timeout=5)
    assert not retrying.is_alive() and "error" not in outcome, outcome
    secret = outcome["secret"]
    assert path.exists(), "the retry returned the secret of a record that the sweep removed"
    assert _token(path) == secret.token and secret.token != earlier


@pytest.mark.parametrize("operation", [fcntl.LOCK_SH, fcntl.LOCK_EX], ids=["shared", "exclusive"])
def test_the_sweep_skips_a_record_that_another_descriptor_holds_locked(tmp_path, operation):
    """Fails on bcbf962: the sweep took no lock, so it removed a record in the middle of an adoption."""
    _boot, path = _stale_record(tmp_path)
    holder = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(holder, operation)
        assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()
    finally:
        os.close(holder)  # closing releases the lock
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1 and not path.exists()  # nobody holds it now


def test_the_sweep_leaves_a_file_that_took_the_name_after_it_opened_the_record(tmp_path, monkeypatch):
    """The record goes and a fresh file takes its name between the sweep's open and its lock."""
    _boot, path = _stale_record(tmp_path)
    ran = _before_the_first_lock(monkeypatch, lambda: _replace(path))
    removed = instance_file.sweep_stale(tmp_path, uuid4())
    assert ran, "the sweep took no lock"
    assert (removed, path.read_text()) == (0, "fresh")


@pytest.mark.parametrize("kind", ["fifo", "symlink"])
def test_the_sweep_leaves_a_fifo_or_a_link_that_took_the_name_after_its_check(tmp_path, monkeypatch, kind):
    """Fails on bcbf962: the sweep unlinked whatever stood under the name. A FIFO must not make its open wait."""
    _boot, path = _stale_record(tmp_path)
    target = tmp_path / "target"
    target.write_text("unrelated")

    def swap():
        path.unlink()
        if kind == "fifo":
            os.mkfifo(path, 0o600)
        else:
            path.symlink_to(target)
        _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)  # old, so that only its kind can keep the sweep off it

    _after_the_sweeps_check(monkeypatch, path, swap)
    with _bounded():
        removed = instance_file.sweep_stale(tmp_path, uuid4())
    assert removed == 0
    assert (path.is_fifo() if kind == "fifo" else path.is_symlink()) and target.read_text() == "unrelated"


def test_the_sweep_opens_neither_a_fifo_nor_a_link_nor_a_folder_nor_a_fresh_or_own_record(tmp_path, monkeypatch):
    own, fresh = (prepare_instance(tmp_path, name, uuid4(), server_origin=ORIGIN) for name in ("own", "fresh"))
    fifo, link, folder = (tmp_path / f"{uuid4()}.json" for _ in range(3))
    os.mkfifo(fifo, 0o600)
    link.symlink_to(tmp_path / "missing")
    folder.mkdir()
    for path in (tmp_path / f"{own.boot_id}.json", fifo, link, folder):
        _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
    opened = _opens(monkeypatch)
    with _bounded():
        assert instance_file.sweep_stale(tmp_path, own.boot_id) == 0
    assert opened == []
    assert fifo.is_fifo() and link.is_symlink() and folder.is_dir() and (tmp_path / f"{fresh.boot_id}.json").exists()


def test_a_retry_refuses_a_fifo_named_like_its_record_without_waiting_on_it(tmp_path, monkeypatch):
    boot = uuid4()
    path = tmp_path / f"{boot}.json"
    os.mkfifo(path, 0o600)
    opened = _opens(monkeypatch)
    with _bounded(), pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert path.is_fifo()
    reads = [flags for name, flags in opened if name == path.name and not flags & os.O_CREAT]
    assert len(reads) == 1 and reads[0] & os.O_NONBLOCK and reads[0] & os.O_NOFOLLOW


def test_a_reader_never_waits_for_a_lock(tmp_path):
    boot = uuid4()
    secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    instance_file.release_instance(secret)  # the owner's shared lock would make the exclusive lock below wait forever
    path = tmp_path / f"{boot}.json"
    holder = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with _bounded():
            assert instance_file.read_instance(path) == secret
    finally:
        os.close(holder)


def test_adopting_a_record_marks_it_live_under_a_lock_and_holds_that_lock_until_released(tmp_path, monkeypatch):
    """Fails on bcbf962: the adoption only read the record, so a sweep could not tell it from an orphan."""
    boot, path = _stale_record(tmp_path)
    token, before = _token(path), _descriptors(tmp_path)
    real_utime, marked = os.utime, []

    def utime_under_the_lock(target, *args, **kwargs):
        probe = os.open(path, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):  # the retry holds a lock now, so no one else can lock it exclusively
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        marked.append(target)
        return real_utime(target, *args, **kwargs)

    monkeypatch.setattr(os, "utime", utime_under_the_lock)
    adopted = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert adopted.token == token
    assert marked, "the retry did not mark the record live"
    assert _live(path)
    assert adopted.lock is not None and _descriptors(tmp_path) == before | {adopted.lock.fileno()}  # the lock stays
    instance_file.release_instance(adopted)
    assert _descriptors(tmp_path) == before


REFUSALS = [
    pytest.param("BINDING_FILE_CONFLICT", "another-native", ORIGIN, None, id="other-native-id"),
    pytest.param("BINDING_FILE_CONFLICT", "native", "https://other.test", None, id="other-origin"),
    pytest.param("BINDING_FILE_UNSAFE", "native", ORIGIN, lambda path: path.chmod(0o644), id="unsafe-mode"),
    pytest.param(
        "BINDING_FILE_UNSAFE", "native", ORIGIN, lambda path: os.link(path, path.with_name("twin")), id="second-link"
    ),
    pytest.param(
        "BINDING_FILE_INVALID", "native", ORIGIN, lambda path: path.write_bytes(b'{"partial":'), id="partial"
    ),
]


@pytest.mark.parametrize(("code", "native", "origin", "damage"), REFUSALS)
def test_a_refused_adoption_neither_marks_the_record_live_nor_leaves_a_descriptor(
    tmp_path, code, native, origin, damage
):
    boot, path = _stale_record(tmp_path, damage)
    mtime, before = path.stat().st_mtime_ns, _descriptors(tmp_path)
    with pytest.raises(ChatError, match=f"^{code}$"):
        prepare_instance(tmp_path, native, boot, server_origin=origin)
    assert path.stat().st_mtime_ns == mtime
    assert _descriptors(tmp_path) == before


@pytest.mark.parametrize("module", [fcntl, os], ids=["lock", "mark"])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("worker interrupted"),
        OSError(errno.ENOLCK, "no memory for a lock"),
        OSError(errno.EROFS, "read-only file system"),
    ],
    ids=["alarm", "ENOLCK", "EROFS"],
)
def test_an_adoption_that_cannot_lock_or_mark_the_record_fails_and_leaves_it_as_it_was(
    tmp_path, monkeypatch, module, error
):
    """Fails on bcbf962: the adoption took no lock and marked nothing, so there was no step for these to end.

    ENOLCK says that the kernel had no memory for this lock, not that the file system has none: a sweep can take its
    own a moment later. The alarm is a TimeoutError without an errno.
    """
    boot, path = _stale_record(tmp_path)
    mtime, before = path.stat().st_mtime_ns, _descriptors(tmp_path)

    def fail(*_args, **_kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(module, "flock" if module is fcntl else "utime", fail)
        with pytest.raises(OSError) as raised:
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert raised.value is error  # nothing wrapped it
    assert path.stat().st_mtime_ns == mtime and _descriptors(tmp_path) == before


def test_the_sweep_leaves_a_record_that_it_cannot_lock(tmp_path, monkeypatch):
    _boot, path = _stale_record(tmp_path)
    before = _descriptors(tmp_path)

    def fail(_fd, _operation):
        raise OSError(errno.ENOLCK, "no memory for a lock")

    monkeypatch.setattr(fcntl, "flock", fail)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()
    assert _descriptors(tmp_path) == before


def test_an_alarm_in_the_directory_check_leaves_no_descriptor(tmp_path, monkeypatch):
    """Fails on bcbf962: the directory was opened before the check that the alarm interrupts, and stayed open."""
    boot, _path = _stale_record(tmp_path)
    before = _descriptors(tmp_path)

    def alarm(_fd):
        raise TimeoutError("worker interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", alarm)
        with pytest.raises(TimeoutError):
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert _descriptors(tmp_path) == before


def test_a_record_that_changes_on_every_try_ends_as_a_conflict(tmp_path, monkeypatch):
    """The retry creates its record again a few times only: a name that never settles is a conflict, not a spin."""
    boot, path = _stale_record(tmp_path)
    real_flock, replaced = fcntl.flock, []

    def replace_then_lock(fd, operation):
        _replace(path, "{}")  # before the retry's lock lands, every time
        replaced.append(operation)
        return real_flock(fd, operation)

    before = _descriptors(tmp_path)
    monkeypatch.setattr(fcntl, "flock", replace_then_lock)
    with pytest.raises(ChatError, match="^BINDING_FILE_CONFLICT$"):
        prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert len(replaced) == instance_file.ADOPT_TRIES
    assert _descriptors(tmp_path) == before


def test_a_record_removed_before_the_retry_opens_it_is_created_again(tmp_path, monkeypatch):
    """Fails on bcbf962: a sweep that removed the record just after the create failed ended the retry in ENOENT."""
    boot, path = _stale_record(tmp_path)
    real_open, ran = os.open, []

    def remove_then_open(target, flags, *args, **kwargs):
        if target == path.name and not flags & os.O_CREAT and not ran:
            ran.append(target)
            path.unlink()  # the sweep took it between the failed create and this open
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", remove_then_open)
    secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert ran and _token(path) == secret.token


@pytest.mark.parametrize("ending", ["removed", "locked", "adopted", "replaced", "not-a-file", "unlink-fails"])
def test_the_sweep_leaves_no_descriptor_open_however_a_candidate_ends(tmp_path, monkeypatch, ending):
    boot, path = _stale_record(tmp_path)
    holder = None
    if ending == "locked":
        holder = os.open(path, os.O_RDONLY)
        fcntl.flock(holder, fcntl.LOCK_SH)
    elif ending == "adopted":

        def adopt():  # the retry marks the record and gives its lock up, so only the age check stops the sweep
            instance_file.release_instance(prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN))

        _after_the_sweeps_check(monkeypatch, path, adopt)
    elif ending == "replaced":
        _before_the_first_lock(monkeypatch, lambda: _replace(path))
    elif ending == "not-a-file":
        _after_the_sweeps_check(monkeypatch, path, lambda: (path.unlink(), os.mkfifo(path, 0o600)))
    elif ending == "unlink-fails":

        def read_only(*_args, **_kwargs):
            raise OSError(errno.EROFS, "read-only file system")

        monkeypatch.setattr(os, "unlink", read_only)
    try:
        before = _descriptors(tmp_path)
        with _bounded():
            instance_file.sweep_stale(tmp_path, uuid4())
        assert _descriptors(tmp_path) == before
    finally:
        if holder is not None:
            os.close(holder)


# The process that owns a record holds it shared for as long as it uses it. A sweep takes the record only under an
# exclusive lock, so it never takes one that its owner holds, and the age of the file decides only about the rest.


@pytest.mark.parametrize("owner", ["created", "adopted"])
def test_a_record_that_its_owner_holds_survives_the_sweep_however_old_and_goes_once_given_up(tmp_path, owner):
    """Fails on ebf5145: the sweep went by the age alone, so it took the record of a live owner that was silent."""
    boot, path = _stale_record(tmp_path)  # nobody holds it
    if owner == "created":
        path.unlink()
    held = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)  # a new record, or the saved one, live
    _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)  # then two hours of silence, with its owner alive
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()
    instance_file.release_instance(held)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1 and not path.exists()


def test_the_lock_goes_with_the_process_that_owns_the_record_even_when_it_is_killed(tmp_path):
    """The kernel drops a lock with its process, so a record whose owner was killed ages out like any other."""
    # The child keeps its secret in a variable: a secret that nothing refers to closes its lock when it is collected.
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from uuid import uuid4\n"
        "from agent_chat.instance_file import prepare_instance\n"
        "boot = uuid4()\n"
        "secret = prepare_instance(Path(sys.argv[1]), 'native', boot, server_origin='https://chat.test')\n"
        "print(boot, flush=True)\n"
        "sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=ROOT, env={}
    ) as owner:
        try:
            assert owner.stdout is not None
            with _bounded(20):
                boot = owner.stdout.readline().decode().strip()
            path = tmp_path / f"{boot}.json"
            _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
            assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()  # its owner is alive
            owner.kill()  # SIGKILL: no handler runs and nothing is cleaned up
            owner.wait(timeout=10)
            assert instance_file.sweep_stale(tmp_path, uuid4()) == 1 and not path.exists()
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=10)


def test_a_discard_leaves_the_record_that_a_retry_of_the_same_boot_holds(tmp_path):
    """Fails on ebf5145: a predecessor's teardown removed by name the record that a retry had just adopted."""
    boot = uuid4()
    path = tmp_path / f"{boot}.json"
    predecessor = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    retry = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)  # adopts it: both hold it shared
    assert retry.token == predecessor.token
    assert predecessor.lock is not None and retry.lock is not None
    instance_file.discard_instance(tmp_path, predecessor)
    assert path.exists(), "the predecessor removed the record that the retry holds"
    assert predecessor.lock.closed and not retry.lock.closed
    instance_file.discard_instance(tmp_path, predecessor)  # a repeat, as the worker makes after a failed end
    assert path.exists() and _token(path) == retry.token
    _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()  # the retry still holds it
    instance_file.discard_instance(tmp_path, retry)
    assert not path.exists()  # nobody else held it


def test_a_discard_leaves_a_file_that_took_the_name_after_the_record_was_taken(tmp_path):
    """Fails on ebf5145: the removal went by the name alone, so it took a file that had replaced the record."""
    secret = prepare_instance(tmp_path, "native", uuid4(), server_origin=ORIGIN)
    path = tmp_path / f"{secret.boot_id}.json"
    _replace(path)  # an unlocked process removed the record, and another file took the name
    instance_file.discard_instance(tmp_path, secret)
    assert path.read_text() == "fresh"


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("worker interrupted"),
        OSError(errno.ENOLCK, "no memory for a lock"),
        OSError(errno.EBADF, "not open for writing"),
    ],
    ids=["alarm", "ENOLCK", "EBADF"],
)
def test_a_discard_whose_lock_conversion_fails_leaves_the_file(tmp_path, monkeypatch, error):
    """A failed exclusive lock proves nothing about other holders: on some network file systems a read-only descriptor
    takes a shared lock and fails an exclusive one (EBADF), while a retry still holds the record."""
    secret = prepare_instance(tmp_path, "native", uuid4(), server_origin=ORIGIN)
    path, tried = tmp_path / f"{secret.boot_id}.json", []

    def fail(_fd, operation):
        tried.append(operation)
        raise error

    monkeypatch.setattr(fcntl, "flock", fail)
    instance_file.discard_instance(tmp_path, secret)
    assert tried == [fcntl.LOCK_EX | fcntl.LOCK_NB]
    assert path.exists()
    assert secret.lock is not None and secret.lock.closed and _descriptors(tmp_path) == set()


@pytest.mark.parametrize("ending", ["removed", "held-by-a-retry", "unlink-fails", "directory-unsafe"])
def test_a_discard_leaves_no_descriptor_open_however_it_ends(tmp_path, monkeypatch, ending):
    boot = uuid4()
    secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    retry = None
    if ending == "held-by-a-retry":
        retry = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    elif ending == "unlink-fails":

        def read_only(*_args, **_kwargs):
            raise OSError(errno.EROFS, "read-only file system")

        monkeypatch.setattr(os, "unlink", read_only)
    elif ending == "directory-unsafe":
        tmp_path.chmod(0o755)
    with _bounded():
        instance_file.discard_instance(tmp_path, secret)
    assert secret.lock is not None and secret.lock.closed
    kept = {retry.lock.fileno()} if retry is not None and retry.lock is not None else set()
    assert _descriptors(tmp_path) == kept  # the retry keeps its own lock, and nothing else is open


def test_releasing_a_lock_twice_closes_nothing_else(tmp_path):
    """The number of a closed lock may be taken by another descriptor, which a repeat must not close."""
    directory = os.open(tmp_path, os.O_RDONLY)  # open first, so the lock cannot take this number
    secret = prepare_instance(tmp_path, "native", uuid4(), server_origin=ORIGIN)
    assert secret.lock is not None
    number = secret.lock.fileno()
    instance_file.release_instance(secret)
    other = fcntl.fcntl(directory, fcntl.F_DUPFD, number)  # another descriptor takes the number that the lock gave up
    os.close(directory)
    try:
        assert other == number
        instance_file.release_instance(secret)
        instance_file.discard_instance(tmp_path, secret)
        os.fstat(other)  # still open
        assert (tmp_path / f"{secret.boot_id}.json").exists()  # a repeat decides nothing about the file
    finally:
        os.close(other)


@pytest.mark.parametrize("how", ["created", "adopted"])
def test_a_child_process_inherits_no_lock(tmp_path, how):
    """The resolver child, or any other child, must not keep a record locked after its owner has let go of it."""
    boot, path = _stale_record(tmp_path)
    if how == "created":
        path.unlink()
    secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert secret.lock is not None and not os.get_inheritable(secret.lock.fileno())
    probe = (
        "import os\n"
        "try:\n"
        f"    os.fstat({secret.lock.fileno()})\n"
        "except OSError:\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n"
    )
    child = subprocess.run([sys.executable, "-c", probe], close_fds=False, check=False)
    assert child.returncode == 0, "the child kept the descriptor, and so the lock"
    instance_file.release_instance(secret)


@pytest.mark.parametrize(
    "error",
    [OSError(errno.ENOLCK, "no memory for a lock"), OSError(errno.EOPNOTSUPP, "not supported")],
    ids=["ENOLCK", "EOPNOTSUPP"],
)
def test_a_record_created_where_locks_fail_still_joins_without_a_lock_and_stays_after_its_discard(
    tmp_path, monkeypatch, error
):
    boot, before = uuid4(), _descriptors(tmp_path)
    path = tmp_path / f"{boot}.json"

    def fail(*_args):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", fail)
        secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
        assert secret.lock is None and _descriptors(tmp_path) == before
        assert instance_file.read_instance(path) == secret  # the record is complete
        with pytest.raises(OSError) as refused:  # a retry of the same boot cannot take it over without a lock
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
        assert refused.value is error and path.exists()
        _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
        assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()  # and no sweep removes anything
        instance_file.discard_instance(tmp_path, secret)
    assert path.exists()  # no lock proves that nobody else holds it


def test_a_creation_that_meets_a_sweeps_lock_waits_for_it_and_holds_the_record(tmp_path, monkeypatch):
    """Fails on 682102b: the creation's lock did not wait for the sweep's, so a live join held no lock on its record,
    and a later sweep removed the record once it was old."""
    boot = uuid4()
    path = tmp_path / f"{boot}.json"
    real_flock, sweep = fcntl.flock, []

    def flock(fd, operation):
        if operation & fcntl.LOCK_SH and not sweep:  # a sweep opened the new file first and holds it for its check
            sweep.append(os.open(path, os.O_RDONLY | os.O_NONBLOCK))
            real_flock(sweep[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
            threading.Timer(0.2, os.close, (sweep[0],)).start()  # it finds the record new and gives the lock up
        return real_flock(fd, operation)

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", flock)
        with _bounded():
            secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert sweep and secret.lock is not None
    _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0 and path.exists()
    instance_file.release_instance(secret)


def test_a_creation_whose_file_the_sweep_removed_before_its_lock_creates_it_again(tmp_path, monkeypatch):
    """Fails on e1a0332: a creation that stalled before its lock locked an unlinked file and returned its secret, so
    the join registered a record that no file held."""
    boot = uuid4()
    path = tmp_path / f"{boot}.json"
    real_flock, swept = fcntl.flock, []

    def flock(fd, operation):
        if operation & fcntl.LOCK_SH and not swept:  # the new file aged out before this lock and a sweep removed it
            swept.append(path.exists())
            path.unlink()
        return real_flock(fd, operation)

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", flock)
        with _bounded():
            secret = prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert swept == [True] and secret.lock is not None
    assert path.exists(), "the join returned the secret of a record that the sweep removed"
    assert _token(path) == secret.token
    instance_file.release_instance(secret)


def test_an_alarm_as_an_adoption_takes_its_descriptor_closes_it_once_and_keeps_no_lock(tmp_path, monkeypatch):
    """Fails on 6786c94: the adoption closed a number that its dropped wrapper closed too (EBADF over the alarm, or
    later a number that another descriptor had taken), and a failed handoff kept its lock with the exception (#222)."""
    boot, path = _stale_record(tmp_path)
    before, real = _descriptors(tmp_path), io.FileIO

    def alarm(*args, **kwargs):
        _owned = real(*args, **kwargs)  # owns the descriptor, and is dropped with the alarm's traceback
        raise TimeoutError("worker interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(io, "FileIO", alarm)
        with pytest.raises(TimeoutError) as raised:
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    others = [os.open(os.devnull, os.O_RDONLY) for _ in range(4)]  # they take the numbers that the join gave up
    try:
        del raised
        gc.collect()
        for other in others:
            os.fstat(other)  # still open: nothing closed its number a second time
    finally:
        for other in others:
            os.close(other)
    assert _descriptors(tmp_path) == before


def test_a_failed_adoption_keeps_no_lock_while_its_exception_lives(tmp_path, monkeypatch):
    """Fails on 6786c94 (#222): an alarm in the last step of an adoption left the shared lock with the exception."""
    boot, path = _stale_record(tmp_path)

    def alarm(*_args, **_kwargs):
        raise TimeoutError("worker interrupted")

    monkeypatch.setattr(instance_file, "replace", alarm)
    with pytest.raises(TimeoutError) as raised:
        prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    probe = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the exception still lives, and holds no lock
    finally:
        os.close(probe)
    del raised


def test_a_failed_close_of_the_directory_keeps_no_lock_while_its_exception_lives(tmp_path, monkeypatch):
    """(#222): the close of the directory is the last step of the join, and its failure left the shared lock."""
    boot = uuid4()
    path = tmp_path / f"{boot}.json"
    real_close, failure = os.close, OSError(errno.EIO, "close failed")

    def close(fd):
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        real_close(fd)  # the descriptor is gone, as after a close that reports an error
        if is_directory:
            raise failure

    with monkeypatch.context() as patch:
        patch.setattr(os, "close", close)
        with pytest.raises(OSError) as raised:
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert raised.value is failure
    probe = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the exception still lives, and holds no lock
    finally:
        os.close(probe)
    del raised


def test_a_retry_refuses_a_folder_named_like_its_record(tmp_path):
    boot, before = uuid4(), _descriptors(tmp_path)
    (tmp_path / f"{boot}.json").mkdir()
    with pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
        prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert _descriptors(tmp_path) == before


def test_an_alarm_after_the_creation_lock_closes_the_descriptor_once(tmp_path, monkeypatch):
    """Fails on 093740a: the dropped wrapper closed the descriptor, and the handler's second close raised EBADF over
    the alarm (or, later, could close a number that another descriptor had taken)."""
    boot, before = uuid4(), _descriptors(tmp_path)

    def alarm(*_args, **_kwargs):
        raise TimeoutError("worker interrupted")

    monkeypatch.setattr(instance_file, "replace", alarm)
    with pytest.raises(TimeoutError) as raised:
        prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    others = [os.open(os.devnull, os.O_RDONLY) for _ in range(4)]  # they take the numbers that the join gave up
    try:
        del raised  # drops the traceback, and with it any wrapper that still owns a number
        gc.collect()
        for other in others:
            os.fstat(other)  # still open: nothing closed its number a second time
    finally:
        for other in others:
            os.close(other)
    assert _descriptors(tmp_path) == before


def test_an_alarm_in_the_creation_lock_ends_the_join_leaves_no_descriptor_and_the_empty_file_fails_closed(
    tmp_path, monkeypatch
):
    """Fails on ebf5145: the creation took no lock, so no alarm could end it there.

    The record has not received a byte then. A retry of the same boot refuses the empty file as invalid, as it refuses
    a write that was cut short, and never overwrites it. Nobody holds it, so the sweep removes it once it is old.
    """
    boot, before = uuid4(), _descriptors(tmp_path)
    path = tmp_path / f"{boot}.json"
    alarm = TimeoutError("worker interrupted")

    def interrupted(*_args):
        raise alarm

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", interrupted)
        with pytest.raises(TimeoutError) as raised:
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert raised.value is alarm and _descriptors(tmp_path) == before
    assert path.read_bytes() == b""
    with pytest.raises(ChatError, match="^BINDING_FILE_INVALID$"):
        prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    assert path.read_bytes() == b"" and _descriptors(tmp_path) == before
    _age(path, 2 * instance_file.SWEEP_STALE_SECONDS)
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 1 and not path.exists()


def test_a_retry_refuses_a_fifo_that_another_process_holds_locked_without_waiting(tmp_path):
    """Fails on ebf5145: the adoption waited for the lock before it looked at what kind of file it had opened."""
    boot = uuid4()
    path = tmp_path / f"{boot}.json"
    os.mkfifo(path, 0o600)
    before = _descriptors(tmp_path)
    holder = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with _bounded(), pytest.raises(ChatError, match="^BINDING_FILE_UNSAFE$"):
            prepare_instance(tmp_path, "native", boot, server_origin=ORIGIN)
    finally:
        os.close(holder)
    assert path.is_fifo() and _descriptors(tmp_path) == before


def test_the_sweep_leaves_a_record_that_a_process_without_a_lock_touched_after_its_check(tmp_path, monkeypatch):
    """A process of an earlier release holds no lock: its touch is what the sweep reads again under its own lock."""
    boot, path = _stale_record(tmp_path)
    ran = _after_the_sweeps_check(monkeypatch, path, lambda: instance_file.touch_instance(tmp_path, boot))
    assert instance_file.sweep_stale(tmp_path, uuid4()) == 0
    assert ran and path.exists() and _live(path)
