"""Persist one process's secret and destination; readers never rotate or discover it."""

import json
import os
import secrets
import stat
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

from .contract import ChatError, check_native_session_id, check_uuid
from .protocol import token_digest, validate_origin

# Housekeeping bounds: a record untouched this long (far beyond the 90 s lease; a live worker touches it at
# every heartbeat) is an orphan. Each sweep examines at most SWEEP_NAMES sorted names and advances a per-directory
# name cursor so stale entries beyond the first page are still reached across subsequent sweeps.
SWEEP_STALE_SECONDS = 3600
SWEEP_NAMES = 200
_SWEEP_CURSOR = ".sweep-cursor"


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


def _open(directory_fd: int, name: str) -> BinaryIO:
    return os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd), "rb")


def _read(stream: BinaryIO, name: str) -> InstanceSecret:
    info = os.fstat(stream.fileno())
    if info.st_nlink == 0:
        raise FileNotFoundError(name)  # removed since it was opened: missing, not unsafe
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ChatError("BINDING_FILE_UNSAFE")
    content = stream.read(4097)
    try:
        data = json.loads(content)
        if (
            len(content) > 4096
            or not isinstance(data, dict)
            or set(data) != {"native_session_id", "boot_id", "token", "server_origin"}
            or not all(isinstance(value, str) for value in data.values())
        ):
            raise ValueError("invalid binding record")
        token_digest(data["token"])  # refuses a malformed token
        native_session_id, boot_id = check_native_session_id(data["native_session_id"]), check_uuid(data["boot_id"])
        if name != f"{boot_id}.json":
            raise ChatError("BINDING_FILE_CONFLICT")
        validate_origin(data["server_origin"])
        return InstanceSecret(native_session_id, boot_id, data["token"], data["server_origin"])
    except (ValueError, UnicodeError):
        raise ChatError("BINDING_FILE_INVALID") from None


def read_instance(path: Path) -> InstanceSecret:
    """An explicit adapter-selected file, never a scan for the newest process.

    A missing record is ``BINDING_FILE_MISSING``. A record that exists but is
    unreadable, is not a regular single-link file, or fails its owner or mode
    check is ``BINDING_FILE_UNSAFE``. The two conditions have different
    recoveries, so every reader keeps them distinct.

    A ``TimeoutError`` passes through: it is the caller's own deadline, raised
    by an alarm handler during the read, and says nothing about the record.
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
    except TimeoutError:
        raise
    except OSError:
        raise ChatError("BINDING_FILE_UNSAFE") from None
    try:
        try:
            with _open(fd, path.name) as stream:
                return _read(stream, path.name)
        except FileNotFoundError:
            raise ChatError("BINDING_FILE_MISSING") from None
        except TimeoutError:
            raise
        except OSError:
            raise ChatError("BINDING_FILE_UNSAFE") from None
    finally:
        os.close(fd)


def _adopt(fd: int) -> None:
    """Refresh an existing record's mtime, or refuse it with STALE_INSTANCE when a sweep may be about to unlink it.

    A sweep reads the clock, then the mtime, then unlinks, and it can pause between any two steps. If it read this
    record as stale before the refresh, the old mtime was over SWEEP_STALE_SECONDS old by then, so the check after
    the refresh, which reads the clock last, refuses it. If it reads the mtime after the refresh, the record is
    fresh. So the order is fixed: the clock is read again after the refresh, whatever the first check said.

    The first check refuses without a refresh. A refresh there would make the next attempt with the same boot
    accept a record that the paused sweep still unlinks. The link count covers a record that was removed, or
    replaced under its name, since it was opened.

    Half the limit leaves 30 minutes for a clock that steps back between the sweep's reading and this one. Limits
    that remain, all without a lock:
    - A clock step back by more than that in that interval, or a step forward by more than SWEEP_STALE_SECONDS after
      the refresh and before the next heartbeat touches the record.
    - A process paused here for longer than half the limit, and a second attempt with the same boot meanwhile; or a
      process paused for over SWEEP_STALE_SECONDS after this returns.
    - A sweep unlinks by name. When a record is removed and the same boot then creates it again, a sweep that read
      the removed one can unlink the new one, and the server refuses the new secret if it knew the old one. The
      adapter reads its record before a retry, so this needs a removal between that read and the create.
    """
    touched = os.fstat(fd).st_mtime
    if time.time() - touched > SWEEP_STALE_SECONDS / 2:
        raise ChatError("STALE_INSTANCE")
    os.utime(fd)
    if time.time() - touched > SWEEP_STALE_SECONDS / 2 or os.fstat(fd).st_nlink == 0:
        raise ChatError("STALE_INSTANCE")


def prepare_instance(directory: Path, native_session_id: str, boot_id: UUID, *, server_origin: str) -> InstanceSecret:
    """Adapter supplies a fresh boot UUID and destination before registration.

    A retry must match native identity, boot and destination. Partial/older-format
    files fail closed and are not overwritten. The CLI is only a reader.

    A record that this call created is removed again when its write, its close or the sync of the directory fails: its
    token went nowhere, and a partial record would refuse every retry of the boot (#600). When only the sync of the
    file fails, the record is complete and stays: a retry reads it and syncs it again.

    A retry whose record a sibling's sweep may be removing, or has removed since the create was refused, fails with
    ``STALE_INSTANCE``: the caller must mint a new boot, because this one cannot get its secret back.
    """
    validate_origin(server_origin)
    check_native_session_id(native_session_id)
    boot_id = check_uuid(boot_id)
    token = secrets.token_hex(32)
    name = f"{boot_id}.json"
    directory_fd = _directory(directory)
    try:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
        except FileExistsError as exc:
            try:
                with _open(directory_fd, name) as stream:
                    record = _read(stream, name)
                    if record.native_session_id != native_session_id or record.server_origin != server_origin:
                        raise ChatError("BINDING_FILE_CONFLICT") from exc
                    os.fsync(stream.fileno())
                    os.fsync(directory_fd)
                    _adopt(stream.fileno())  # last, so that no slow step follows the check
                    return record
            except FileNotFoundError:
                raise ChatError("STALE_INSTANCE") from None
        keep = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(
                    {
                        "native_session_id": native_session_id,
                        "boot_id": str(boot_id),
                        "token": token,
                        "server_origin": server_origin,
                    },
                    stream,
                )
                stream.flush()
                keep = True
                os.fsync(stream.fileno())
                keep = False
            os.fsync(directory_fd)
        except BaseException:  # the caller's alarm and an interrupt too
            if not keep:
                with suppress(OSError):
                    os.unlink(name, dir_fd=directory_fd)
            raise
        return InstanceSecret(native_session_id, boot_id, token, server_origin)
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


def _read_sweep_cursor(directory_fd: int) -> str:
    try:
        fd = os.open(_SWEEP_CURSOR, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or (stat.S_IMODE(info.st_mode) & 0o077) != 0
            or info.st_nlink != 1
            or info.st_size > 128
        ):
            return ""
        raw = os.read(fd, 129)
        if len(raw) > 128:
            return ""
        cursor = raw.removesuffix(b"\n")
        if not cursor or len(cursor) > 80 or any(byte in cursor for byte in b"/\0\n"):
            return ""
        return os.fsdecode(cursor)
    except OSError:
        return ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _write_sweep_cursor(directory_fd: int, name: str) -> None:
    tmp = f"{_SWEEP_CURSOR}.{uuid4().hex}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
    except OSError:
        return
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(os.fsencode(name) + b"\n")  # a name from `listdir` need not be UTF-8
        os.replace(tmp, _SWEEP_CURSOR, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except OSError:
        try:
            os.unlink(tmp, dir_fd=directory_fd)
        except OSError:
            pass


def _clear_sweep_cursor(directory_fd: int) -> None:
    try:
        os.unlink(_SWEEP_CURSOR, dir_fd=directory_fd)
    except OSError:
        pass


def sweep_stale(directory: Path, own: UUID) -> int:
    """Unlink sibling `<uuid>.json` regular files not touched for SWEEP_STALE_SECONDS; return the count.

    Local only: it reads names and mtimes, never a record's content or token. A live session touches its
    file at every heartbeat, and one silent for an hour has a lapsed lease and rejoins with a new file.
    At most SWEEP_NAMES names are examined; every OSError leaves the file, and a failed listing or close
    ends the sweep with the count so far.
    """
    try:
        directory_fd = _directory(directory)
    except (OSError, ChatError):
        return 0
    removed = 0
    try:
        names = sorted(os.listdir(directory_fd))
        after = _read_sweep_cursor(directory_fd)
        batch = [name for name in names if name > after][:SWEEP_NAMES]
        if not batch and after:
            batch = names[:SWEEP_NAMES]
        if len(batch) < SWEEP_NAMES:
            if after:
                _clear_sweep_cursor(directory_fd)
        else:
            _write_sweep_cursor(directory_fd, batch[-1])
        cutoff = time.time() - SWEEP_STALE_SECONDS
        for name in batch:
            try:
                if name == f"{own}.json" or name != f"{UUID(name.removesuffix('.json'))}.json":
                    continue
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    os.unlink(name, dir_fd=directory_fd)
                    removed += 1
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
