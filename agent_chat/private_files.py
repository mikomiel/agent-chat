"""One rule for a file or a directory that holds a credential: only its user can reach it.

Every reader checks the descriptor that it then uses, so no later change of a name matters. A caller gives its own
error code and its rule for the mode. `internal/local/private.go` has the macOS rule for the native worker.

On macOS an access control list can give another user access although the mode says 0600. So the list may hold only
entries that deny, such as the `group:everyone deny delete` of a home directory. An entry that allows refuses, whoever
it names and also when it is inherited. A list that cannot be read refuses too. A volume that ignores ownership also
refuses: there macOS names each user as the owner of every file, so the owner and the mode keep nobody out (`noowners`
in mount(8)). On Linux the group bits of the mode hold the mask of a POSIX access list (acl(5)), so the mode is enough.
"""

import errno
import os
import stat
import struct
import sys
from itertools import chain, repeat
from pathlib import Path
from typing import Any

from .contract import HintedError

MACOS = sys.platform == "darwin"
# <sys/acl.h> of macOS. The values differ from those of libacl on Linux.
_ACL_TYPE_EXTENDED = 0x100
_ACL_FIRST_ENTRY = 0
_ACL_NEXT_ENTRY = -1
_ACL_MAX_ENTRIES = 128
_ACL_EXTENDED_DENY = 2
# <sys/mount.h>: `f_flags` of the 64-bit `struct statfs`, which has 2168 bytes, and its flag.
_STATFS_FLAGS = 64
_MNT_IGNORE_OWNERSHIP = 0x00200000


def _system_library() -> Any:
    import ctypes

    library: Any = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    # Without these types ctypes cuts a pointer to 32 bits.
    library.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    library.acl_get_fd_np.restype = ctypes.c_void_p
    library.acl_get_entry.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    library.acl_get_entry.restype = ctypes.c_int
    library.acl_get_tag_type.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    library.acl_get_tag_type.restype = ctypes.c_int
    library.acl_free.argtypes = [ctypes.c_void_p]
    library.acl_free.restype = ctypes.c_int
    # A Python for Intel, also under Rosetta, has the 64-bit structure under a name of its own.
    library.fstatfs = getattr(library, "fstatfs$INODE64", None) or library.fstatfs
    library.fstatfs.argtypes = [ctypes.c_int, ctypes.c_void_p]
    library.fstatfs.restype = ctypes.c_int
    return library


def _acl_only_denies(descriptor: int) -> bool:
    """Whether the macOS access list of an open file has no entry other than a denial. Any failure to read it raises.

    A limit of the system: when it has no memory for a list that is larger than its first buffer, Libc reports a file
    without a list.
    """
    import ctypes

    library = _system_library()
    ctypes.set_errno(0)
    acl = library.acl_get_fd_np(descriptor, _ACL_TYPE_EXTENDED)
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:
            return True  # the file has no list
        raise OSError(ctypes.get_errno(), "the access list cannot be read")
    try:
        for which in chain([_ACL_FIRST_ENTRY], repeat(_ACL_NEXT_ENTRY, _ACL_MAX_ENTRIES)):
            entry, tag = ctypes.c_void_p(), ctypes.c_int()
            ctypes.set_errno(0)
            if library.acl_get_entry(acl, which, ctypes.byref(entry)) != 0:
                if ctypes.get_errno() == errno.EINVAL:
                    return True  # after the last entry; Linux returns 0 here
                break
            if library.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                break
            if tag.value != _ACL_EXTENDED_DENY:
                return False
        raise OSError("the access list cannot be read")
    finally:
        library.acl_free(acl)


def _ignores_ownership(descriptor: int) -> bool:
    """Whether the volume of an open file is mounted with `noowners`. A failure to read that raises."""
    import ctypes

    answer = ctypes.create_string_buffer(4096)
    if _system_library().fstatfs(descriptor, answer) != 0:
        raise OSError("the volume cannot be read")
    return bool(struct.unpack_from("=I", answer, _STATFS_FLAGS)[0] & _MNT_IGNORE_OWNERSHIP)


def macos_refusal(descriptor: int) -> str | None:
    """Why the owner and the mode of an open file or directory do not count on macOS, or None when they do."""
    if not MACOS:
        return None
    unreadable = "has a macOS access list that cannot be read"
    try:
        if not _acl_only_denies(descriptor):
            return "has a macOS access list that allows access; /bin/ls -lde shows it, /bin/chmod -N removes it"
        unreadable = "is on a macOS volume whose options cannot be read"
        return "is on a macOS volume that ignores ownership" if _ignores_ownership(descriptor) else None
    except TimeoutError:
        raise  # the caller's own deadline, from its alarm handler
    except Exception:  # also a missing library or symbol
        return unreadable


def check_private(descriptor: int, code: str, *, mode: int | None = None, directory: bool = False) -> None:
    """Refuse an open file or directory that is not private, with `code` and a fixed reason that names no path.

    `mode` is the exact mode; without it, group and others may have no access. A file that was removed since it was
    opened is a `FileNotFoundError`: it is missing, not unsafe.
    """
    what = "the directory" if directory else "the file"

    def refuse(reason: str) -> HintedError:
        return HintedError(code, f"{what} {reason}")

    info = os.fstat(descriptor)
    if not directory and info.st_nlink == 0:
        raise FileNotFoundError(errno.ENOENT, "removed since it was opened")
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise refuse("is not a directory" if directory else "is not a regular file")
    if info.st_uid != os.geteuid():
        raise refuse("belongs to another user")
    permissions = stat.S_IMODE(info.st_mode)
    if mode is not None and permissions != mode:
        raise refuse(f"must have mode {mode:04o}")
    if permissions & 0o077:
        raise refuse("gives access to its group or to others")
    if not directory and info.st_nlink != 1:
        raise refuse("has more than one hard link")
    if (reason := macos_refusal(descriptor)) is not None:
        raise refuse(reason)


def open_private(
    path: str | Path, code: str, *, mode: int | None = None, directory: bool = False, dir_fd: int | None = None
) -> int:
    """Open a private file or directory to read it, and check it before the caller reads. The last name is no link.

    What the system refuses stays an `OSError`, except for a link.
    """
    # O_NONBLOCK keeps a FIFO from blocking the open before the check refuses it.
    kind = os.O_DIRECTORY if directory else os.O_NONBLOCK
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | kind, dir_fd=dir_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise HintedError(code, "the path ends in a symbolic link") from None
        if directory and error.errno == errno.ENOTDIR:  # Linux gives this for a link to a directory too
            raise HintedError(code, "the path is not a directory, or ends in a symbolic link") from None
        raise
    try:
        check_private(descriptor, code, mode=mode, directory=directory)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor
