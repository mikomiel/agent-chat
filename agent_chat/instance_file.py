"""Persist one process's secret and destination; readers never rotate or discover it."""

import errno
import fcntl
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from .models import ChatError, Registration
from .protocol import token_digest, validate_origin

# Housekeeping bounds: a record untouched this long (far beyond the 90 s lease; a live worker touches it at
# every heartbeat) is an orphan, and a sweep looks at no more than this many directory names.
SWEEP_STALE_SECONDS = 3600
SWEEP_NAMES = 200
# A retry whose record a sweep removed while it waited for the lock creates the record again, this many times at most.
ADOPT_TRIES = 3
# What flock reports on a file system without BSD locks. The sweep cannot lock a file there either, so it leaves it.
_NO_LOCKS = frozenset({errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS, errno.EINVAL})


@dataclass(frozen=True)
class InstanceSecret:
    native_session_id: str
    boot_id: UUID
    token: str = field(repr=False)
    server_origin: str


def _directory(directory: Path) -> int:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise ChatError("BINDING_FILE_UNSAFE")
    return fd


def _open(directory_fd: int, name: str) -> int:
    """Open a record to read or lock it: never through a link, and never waiting on a FIFO."""
    return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory_fd)


def _names(directory_fd: int, name: str, held: os.stat_result) -> bool:
    """Whether `name` still refers to the file that `held` describes: a removal or a replacement says no."""
    try:
        named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return held.st_nlink > 0 and (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino)


def _record(fd: int, name: str, *, sync: bool = False) -> InstanceSecret:
    """Check and parse the record behind `fd`. The caller owns the descriptor and any lock on it."""
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ChatError("BINDING_FILE_UNSAFE")
    with os.fdopen(fd, "rb", closefd=False) as stream:
        content = stream.read(4097)
    if sync:
        os.fsync(fd)
    try:
        data = json.loads(content)
        if (
            len(content) > 4096
            or not isinstance(data, dict)
            or set(data) != {"native_session_id", "boot_id", "token", "server_origin"}
            or not all(isinstance(value, str) for value in data.values())
        ):
            raise ValueError("invalid binding record")
        registration = Registration(
            native_session_id=data["native_session_id"],
            boot_id=data["boot_id"],
            instance_token_hash=token_digest(data["token"]),
        )
        if name != f"{registration.boot_id}.json":
            raise ChatError("BINDING_FILE_CONFLICT")
        validate_origin(data["server_origin"])
        return InstanceSecret(
            registration.native_session_id, registration.boot_id, data["token"], data["server_origin"]
        )
    except (ValueError, UnicodeError):
        raise ChatError("BINDING_FILE_INVALID") from None


def _read(directory_fd: int, name: str) -> InstanceSecret:
    """Without a lock: a reader never waits on a sweep or on an adoption."""
    fd = _open(directory_fd, name)
    try:
        return _record(fd, name)
    finally:
        os.close(fd)


def read_instance(path: Path) -> InstanceSecret:
    """An explicit adapter-selected file, never a scan for the newest process.

    A missing record is ``BINDING_FILE_MISSING``. A record that exists but is
    unreadable, is not a regular single-link file, or fails its owner or mode
    check is ``BINDING_FILE_UNSAFE``. The two conditions have different
    recoveries, so every reader keeps them distinct.
    """
    try:
        if path.name != f"{UUID(path.stem)}.json":
            raise ValueError("invalid filename")
    except ValueError:
        raise ChatError("BINDING_FILE_INVALID") from None
    try:
        fd = _directory(path.parent)
    except FileNotFoundError:
        raise ChatError("BINDING_FILE_MISSING") from None
    except OSError:
        raise ChatError("BINDING_FILE_UNSAFE") from None
    try:
        try:
            return _read(fd, path.name)
        except FileNotFoundError:
            raise ChatError("BINDING_FILE_MISSING") from None
        except OSError:
            raise ChatError("BINDING_FILE_UNSAFE") from None
    finally:
        os.close(fd)


def _adopt(directory_fd: int, name: str, native_session_id: str, server_origin: str) -> InstanceSecret | None:
    """Take over the record that an earlier attempt of this boot left, and mark it live; None if a sweep removed it.

    A sweep removes a record only under an exclusive lock, so the shared lock held here keeps it off the record
    while this checks it and marks it. The wait is short: a sweep holds its lock for one stat and one unlink, and
    the worker's alarm bounds it. The record is marked only when this accepts it, so a refused record never looks live.
    """
    try:
        fd = _open(directory_fd, name)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
        except OSError as error:
            if error.errno not in _NO_LOCKS:
                raise  # the worker's alarm too: it is a TimeoutError without an errno
            # no locks on this file system: the sweep cannot take one either, so it never removes a record here
        if not _names(directory_fd, name, os.fstat(fd)):
            return None
        record = _record(fd, name, sync=True)
        if record.native_session_id != native_session_id or record.server_origin != server_origin:
            raise ChatError("BINDING_FILE_CONFLICT")
        try:
            os.utime(fd)
        except TimeoutError:
            raise  # the alarm ends the join: nothing is looked up or registered once the deadline has passed
        except OSError:
            pass  # best effort, like `touch_instance`: the next heartbeat marks the record
        return record
    finally:
        os.close(fd)


def prepare_instance(directory: Path, native_session_id: str, boot_id: UUID, *, server_origin: str) -> InstanceSecret:
    """Adapter supplies a fresh boot UUID and destination before registration.

    A retry must match native identity, boot and destination. Partial/older-format
    files fail closed and are not overwritten. The CLI is only a reader.

    A retry that adopts the record marks it live, under a lock that a sibling's stale sweep respects.
    """
    validate_origin(server_origin)
    token = secrets.token_hex(32)
    registration = Registration(
        native_session_id=native_session_id, boot_id=boot_id, instance_token_hash=token_digest(token)
    )
    name = f"{registration.boot_id}.json"
    directory_fd = _directory(directory)
    try:
        for _ in range(ADOPT_TRIES):
            try:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
            except FileExistsError:
                record = _adopt(directory_fd, name, native_session_id, server_origin)
                if record is None:
                    continue  # a sweep removed it meanwhile: create it again
                os.fsync(directory_fd)
                return record
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(
                    {
                        "native_session_id": native_session_id,
                        "boot_id": str(registration.boot_id),
                        "token": token,
                        "server_origin": server_origin,
                    },
                    stream,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory_fd)
            return InstanceSecret(native_session_id, registration.boot_id, token, server_origin)
        raise ChatError("BINDING_FILE_CONFLICT")  # the record changed under every try
    finally:
        os.close(directory_fd)


def discard_instance(directory: Path, boot_id: UUID) -> None:
    """Best effort: drop one record whose instance is over. Any failure, a timeout too, leaves the file; never raises.

    A caller that sends a request after it arms its deadline again, because a timeout here is swallowed.
    """
    try:
        directory_fd = _directory(directory)
        try:
            os.unlink(f"{boot_id}.json", dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
    except (OSError, ChatError):
        pass


def touch_instance(directory: Path, boot_id: UUID) -> None:
    """Best effort: mark this process's record as live. Its mtime is the only liveness a sweep reads."""
    try:
        directory_fd = _directory(directory)
    except (OSError, ChatError):
        return
    try:
        os.utime(f"{boot_id}.json", dir_fd=directory_fd, follow_symlinks=False)
    except OSError:
        pass
    finally:
        os.close(directory_fd)


def sweep_stale(directory: Path, own: UUID) -> int:
    """Unlink sibling `<uuid>.json` regular files not touched for SWEEP_STALE_SECONDS; return the count.

    Local only: it reads names and mtimes, never a record's content or token. A live session touches its
    file at every heartbeat without a lock, because one silent for an hour has a lapsed lease and rejoins with
    a new file. A file goes only under an exclusive lock, once its age and its name are checked again under that
    lock. A join that adopts the record holds the lock shared, so the sweep leaves it, and a file system without
    locks is never swept.
    At most SWEEP_NAMES names are examined; every OSError leaves the file, and a failed listing or close
    ends the sweep with the count so far.
    """
    try:
        directory_fd = _directory(directory)
    except (OSError, ChatError):
        return 0
    removed = 0
    try:
        cutoff = time.time() - SWEEP_STALE_SECONDS
        for name in os.listdir(directory_fd)[:SWEEP_NAMES]:
            try:
                if name == f"{own}.json" or name != f"{UUID(name.removesuffix('.json'))}.json":
                    continue
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if not (stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff):
                    continue  # a fresh or foreign name is never opened or locked
                fd = _open(directory_fd, name)
                try:
                    # raises while a join holds the record, and where there are no locks: the record stays
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = os.fstat(fd)
                    if stat.S_ISREG(held.st_mode) and held.st_mtime < cutoff and _names(directory_fd, name, held):
                        os.unlink(name, dir_fd=directory_fd)
                        removed += 1
                finally:
                    os.close(fd)  # releases the lock
            except (ValueError, OSError):
                continue
    except OSError:
        pass  # the listing failed: housekeeping stays best effort and returns the count so far
    finally:
        try:
            os.close(directory_fd)
        except OSError:
            pass
    return removed
