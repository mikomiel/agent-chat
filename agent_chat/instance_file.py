"""Persist one process's secret and destination; readers never rotate or discover it.

The process that owns a record holds a shared `flock` on it from the moment it creates or adopts the record until it
discards the record, gives the lock up or exits. The kernel drops a lock with its process, however the process ended.
That lock is the liveness of the record. A sweep removes a file only under an exclusive lock, which it cannot take
while an owner of this release holds the record, so the age of a file decides only about a record that nobody holds.
A process of an earlier release takes no lock, so for its record the mtime that it refreshes at every heartbeat stays
the only liveness. A sweep of an earlier release reads only the mtime of every record, a record of this release too. A
file system without locks gives none: there the sweep of this release removes nothing.
"""

import fcntl
import io
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

from .models import ChatError, Registration
from .protocol import token_digest, validate_origin

# Housekeeping bounds: a record that nobody holds and that was untouched this long (far beyond the 90 s lease; a live
# worker touches it at every heartbeat) is an orphan, and a sweep looks at no more than this many directory names.
SWEEP_STALE_SECONDS = 3600
SWEEP_NAMES = 200
# A retry whose record a sweep removed while it waited for the lock creates the record again, this many times at most.
ADOPT_TRIES = 3


@dataclass(frozen=True)
class InstanceSecret:
    native_session_id: str
    boot_id: UUID
    token: str = field(repr=False)
    server_origin: str
    # The shared lock of the process that owns the record, kept until `discard_instance` or `release_instance` closes
    # it. None for a secret from `read_instance`, and for a record that was created where locks fail. A file object
    # and not a bare number: closing it again cannot close a descriptor that something else has opened since.
    lock: io.FileIO | None = field(default=None, repr=False, compare=False)


def _directory(directory: Path) -> int:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ChatError("BINDING_FILE_UNSAFE")
    except BaseException:
        os.close(fd)
        raise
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

    The secret that this returns holds the shared lock, so no sweep and no discard by another owner removes the record
    while this process uses it. A file that is not a regular file is refused before the wait, because a lock that
    someone holds on a FIFO would make the retry wait on it. The wait for a regular file is short: a sweep holds its
    exclusive lock for one stat and one unlink, and the worker's alarm bounds it. The record is marked only when this
    accepts it, so a refused record never looks live. Every refusal gives the lock up. A lock or a mark that fails ends
    the adoption: without the lock a sweep could remove the record, and without the mark so could a sweep of an
    earlier release.

    The descriptor has one owner from its open, the `io.FileIO` that opens it, so no path closes its number twice, and
    any failure before the secret is built closes it: an alarm included.
    """
    try:
        owner = io.FileIO(name, "r", opener=lambda path, _flags: _open(directory_fd, path))
    except FileNotFoundError:
        return None
    except IsADirectoryError:
        raise ChatError("BINDING_FILE_UNSAFE") from None
    adopted = None
    try:
        fd = owner.fileno()
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ChatError("BINDING_FILE_UNSAFE")
        fcntl.flock(fd, fcntl.LOCK_SH)
        if not _names(directory_fd, name, os.fstat(fd)):
            return None
        record = _record(fd, name, sync=True)
        if record.native_session_id != native_session_id or record.server_origin != server_origin:
            raise ChatError("BINDING_FILE_CONFLICT")
        os.utime(fd)
        adopted = replace(record, lock=owner)
        return adopted
    finally:
        if adopted is None:
            owner.close()


def _create(fd: int, secret: InstanceSecret, directory_fd: int, name: str) -> InstanceSecret | None:
    """Write the record into the new file behind `fd`, which this owns, and hold it shared from before its first byte.

    A sweep can open the new file before this locks it, and then holds it exclusively for one check of its age, so the
    lock waits for it, as an adoption does. A creation that stalls before its lock can let the file age out, and the
    sweep then removes it: as an adoption does, this returns None when the name no longer refers to the locked file,
    and the caller creates it again. A lock call that fails does not fail the join: the first join on a file system
    without locks must work. The secret then holds no lock. The worker's
    alarm is no such failure and ends the call. Any failure gives the descriptor up and leaves the file as it is: an
    empty or partial file fails closed for a retry, which does not overwrite it, and the sweep removes it once it is
    old.
    """
    owner = io.FileIO(fd, "w")  # the one owner of the descriptor from here, so no path closes it twice
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
        except TimeoutError:
            raise
        except OSError:
            locked = False
        else:
            locked = True
            if not _names(directory_fd, name, os.fstat(fd)):
                owner.close()
                return None
        with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
            json.dump(
                {
                    "native_session_id": secret.native_session_id,
                    "boot_id": str(secret.boot_id),
                    "token": secret.token,
                    "server_origin": secret.server_origin,
                },
                stream,
            )
            stream.flush()
            os.fsync(fd)
        if locked:
            return replace(secret, lock=owner)
    except BaseException:
        owner.close()
        raise
    owner.close()
    return secret


def prepare_instance(directory: Path, native_session_id: str, boot_id: UUID, *, server_origin: str) -> InstanceSecret:
    """Adapter supplies a fresh boot UUID and destination before registration.

    A retry must match native identity, boot and destination. Partial/older-format
    files fail closed and are not overwritten. The CLI is only a reader.

    The secret holds a shared lock on its record until `discard_instance` or `release_instance`. A record that this
    creates is locked before its first byte. A retry that adopts the saved record locks it, checks it and marks it
    live. Where locks fail, a created record has no lock and a retry is refused.
    """
    validate_origin(server_origin)
    token = secrets.token_hex(32)
    registration = Registration(
        native_session_id=native_session_id, boot_id=boot_id, instance_token_hash=token_digest(token)
    )
    name = f"{registration.boot_id}.json"
    directory_fd = _directory(directory)
    secret = None
    try:
        try:
            for _ in range(ADOPT_TRIES):
                try:
                    fd = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                        dir_fd=directory_fd,
                    )
                except FileExistsError:
                    secret = _adopt(directory_fd, name, native_session_id, server_origin)
                else:
                    record = InstanceSecret(native_session_id, registration.boot_id, token, server_origin)
                    secret = _create(fd, record, directory_fd, name)
                if secret is None:
                    continue  # a sweep removed it meanwhile: create it again
                os.fsync(directory_fd)
                return secret
            raise ChatError("BINDING_FILE_CONFLICT")  # the record changed under every try
        finally:
            os.close(directory_fd)
    except BaseException:  # any failure after the lock is taken, the directory's close included, gives the lock up
        if secret is not None:
            release_instance(secret)
        raise


def release_instance(secret: InstanceSecret) -> None:
    """Give up the lock on a record that stays on disk for the sweep; never raises, and a repeat does nothing.

    Whoever drops a binding without discarding its record calls this: a join that failed after it prepared the
    record, and an adapter that joins again with a new boot. The kernel does the same when the process ends.
    """
    if secret.lock is not None:
        try:
            secret.lock.close()
        except OSError:
            pass


def _may_remove(directory_fd: int, name: str, lock: io.FileIO | None) -> bool:
    """Whether the owner of a record may remove it now: it holds the record alone, and the name still refers to it.

    Only an exclusive lock proves the first. Without one the record stays: no lock (creation could not take one, and a
    retry may have locked it since), another holder (a retry of this boot), or a lock call that fails (an exclusive
    lock on a read-only descriptor fails on some network file systems, while a shared one works), the alarm included.
    """
    if lock is None:
        return False
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return _names(directory_fd, name, os.fstat(lock.fileno()))


def discard_instance(directory: Path, secret: InstanceSecret) -> None:
    """Best effort: drop the record of an instance that is over, unless another process holds it; never raises.

    The owner converts its shared lock to an exclusive one without waiting. If another process holds the record too,
    a retry of this boot that adopted it, the file stays for that process. Otherwise the name is checked against the
    held file once more and the file goes. A record that the owner cannot lock exclusively stays (`_may_remove`). Any
    failure, a timeout too, leaves the file. The lock is always given up, and a repeat after the first call does
    nothing.

    A caller that sends a request after it arms its deadline again, because a timeout here is swallowed.
    """
    if secret.lock is not None and secret.lock.closed:
        return
    name = f"{secret.boot_id}.json"
    try:
        directory_fd = _directory(directory)
        try:
            if _may_remove(directory_fd, name, secret.lock):
                os.unlink(name, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
    except (OSError, ChatError):
        pass
    finally:
        release_instance(secret)


def touch_instance(directory: Path, boot_id: UUID) -> None:
    """Best effort: refresh this process's record for a sweep of an earlier release, which reads only the mtime.

    It needs no lock. A sweep of this release cannot take the record while its owner holds it, so none can remove
    it between its last age check and its unlink, whatever the mtime says.
    """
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
    """Unlink sibling `<uuid>.json` regular files that nobody holds and that were not touched for SWEEP_STALE_SECONDS.

    Returns the count. Local only: it reads names and mtimes, never a record's content or token. A file goes only
    under an exclusive lock, once its age and its name are checked again under that lock. An owner of this release
    holds its record shared for as long as it uses it, so the sweep cannot lock the record, whatever its age, and
    leaves it: the age rule decides only about a record that nobody holds, and about an owner of an earlier release,
    which holds no lock and refreshes the mtime at every heartbeat. A file that the sweep cannot lock for another
    reason stays too, so where locks fail it removes nothing.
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
                    # raises while an owner holds the record, and when the lock itself fails: the record stays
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
