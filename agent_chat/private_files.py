"""One rule for a file or a directory that holds a credential: only its user can reach it.

Every reader checks the descriptor that it then uses, so no later change of a name matters. A caller gives its own
error code and its rule for the mode. `internal/local/private.go` has the macOS rule for the native worker.

On macOS an access control list can give another user access although the mode says 0600. So the list may hold only
entries that deny, such as the `group:everyone deny delete` of a home directory. An entry that allows refuses, whoever
it names and also when it is inherited. A list that cannot be read refuses too. A volume that ignores ownership also
refuses: there macOS names each user as the owner of every file, so the owner and the mode keep nobody out (`noowners`
in mount(8)). On Linux the group bits of the mode hold the mask of a POSIX access list (acl(5)), so the mode is enough.

Windows has no mode, so there an argument for the mode has no meaning. The owner and the access list decide:
`windows_access` has the rule. The user of the process, SYSTEM and the Administrators group are trusted, as OpenSSH for
Windows does it: the last two can take any file anyway. A file that the client creates there gets a list for these
three when it is created.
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
# The security identifiers of Windows that have the same name on each computer (MS-DTYP 2.4.2.4).
_SYSTEM = "S-1-5-18"
_ADMINISTRATORS = "S-1-5-32-544"
_OWNER_RIGHTS = "S-1-3-4"  # stands for the owner of the file, which has a check of its own
# MS-DTYP 2.4.6 (SECURITY_DESCRIPTOR) and 2.4.4.1 (ACE_HEADER).
_SE_DACL_PRESENT = 0x0004
_SE_SELF_RELATIVE = 0x8000
_ACCESS_ALLOWED = 0x00
_ONLY_DENIES = frozenset({0x01, 0x06, 0x0A, 0x0C})  # plain, object, callback and callback object
_INHERIT_ONLY = 0x08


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


def _identifier(data: bytes, offset: int) -> str:
    """The security identifier at `offset` in its usual text form (MS-DTYP 2.4.2.2)."""
    revision, count = struct.unpack_from("<BB", data, offset)
    if revision != 1:
        raise ValueError("unknown form of a security identifier")
    authority = int.from_bytes(data[offset + 2 : offset + 8], "big")
    return "-".join(map(str, ("S-1", authority, *struct.unpack_from(f"<{count}I", data, offset + 8))))


def windows_access(security: bytes, user: str, *, directory: bool) -> str | None:
    """Why a self-relative security descriptor of Windows lets others in, or None when only `user`, SYSTEM and the
    Administrators group have access. A form that this code does not know raises.

    An inherited entry counts like any other. An entry that is only for inheritance gives no access to a file. In a
    directory it decides who can open the files that are put there, so it counts.
    """
    _, _, control, owner, _, _, start = struct.unpack_from("<BBHIIII", security)
    if not control & _SE_SELF_RELATIVE or not owner:
        raise ValueError("unknown form of a security descriptor")
    trusted = {user, _SYSTEM, _ADMINISTRATORS}
    if _identifier(security, owner) not in trusted:
        return "belongs to another user"
    if not control & _SE_DACL_PRESENT or not start:
        return "has no Windows access list, so each user has access"
    _, _, size, count, _ = struct.unpack_from("<BBHHH", security, start)
    entries, position = security[start : start + size], 8
    for _ in range(count):
        kind, flags, length = struct.unpack_from("<BBH", entries, position)
        entry = entries[position : position + length]
        if length < 8 or len(entry) != length:
            raise ValueError("an entry ends outside its access list")
        position += length
        if kind in _ONLY_DENIES or (flags & _INHERIT_ONLY and not directory):
            continue
        if kind != _ACCESS_ALLOWED or _identifier(entry, 8) not in trusted | {_OWNER_RIGHTS}:
            return "has a Windows access list that allows access to others; icacls shows it"
    return None


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # Each name and value is on the page of its function on learn.microsoft.com, or in winnt.h or fileapi.h.
    _GENERIC_READ, _GENERIC_WRITE, _FILE_WRITE_ATTRIBUTES = 0x80000000, 0x40000000, 0x0100
    _SHARE_READ_WRITE, _SHARE_DELETE = 0x1 | 0x2, 0x4
    _CREATE_NEW, _OPEN_EXISTING = 1, 3
    # The last name is opened itself and not what it links to. BACKUP_SEMANTICS opens a directory, also where a file is
    # wanted, so that the check can name the reason. A path can name a pipe: SQOS_PRESENT with the anonymous level (0)
    # keeps its server from acting as this user.
    _OPEN_FLAGS = 0x00200000 | 0x02000000 | 0x00100000
    _OWNER_AND_LIST = 0x1 | 0x4
    _FILE_PERSISTENT_ACLS = 0x8
    _TOKEN_QUERY, _TOKEN_USER = 0x8, 1
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("descriptor", wintypes.LPVOID), ("inherit", wintypes.BOOL)]

    def _function(library: Any, name: str, result: Any, *arguments: Any) -> Any:
        function = getattr(library, name)
        function.argtypes, function.restype = arguments, result
        return function

    _HANDLE, _DWORD, _POINTER = wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _security = ctypes.WinDLL("advapi32", use_last_error=True)
    _CreateFile = _function(
        _kernel, "CreateFileW", _HANDLE, wintypes.LPCWSTR, _DWORD, _DWORD, _POINTER, _DWORD, _DWORD, _HANDLE
    )
    _CloseHandle = _function(_kernel, "CloseHandle", wintypes.BOOL, _HANDLE)
    _LocalFree = _function(_kernel, "LocalFree", _POINTER, _POINTER)
    _GetCurrentProcess = _function(_kernel, "GetCurrentProcess", _HANDLE)
    _GetVolumeInformation = _function(
        _kernel, "GetVolumeInformationByHandleW", wintypes.BOOL,
        _HANDLE, _POINTER, _DWORD, _POINTER, _POINTER, _POINTER, _POINTER, _DWORD,
    )
    _GetFinalPathName = _function(
        _kernel, "GetFinalPathNameByHandleW", _DWORD, _HANDLE, wintypes.LPWSTR, _DWORD, _DWORD
    )
    _GetSystemTime = _function(_kernel, "GetSystemTimeAsFileTime", None, _POINTER)
    _SetFileTime = _function(_kernel, "SetFileTime", wintypes.BOOL, _HANDLE, _POINTER, _POINTER, _POINTER)
    _OpenProcessToken = _function(_security, "OpenProcessToken", wintypes.BOOL, _HANDLE, _DWORD, _POINTER)
    _GetTokenInformation = _function(
        _security, "GetTokenInformation", wintypes.BOOL, _HANDLE, ctypes.c_int, _POINTER, _DWORD, _POINTER
    )
    _GetKernelObjectSecurity = _function(
        _security, "GetKernelObjectSecurity", wintypes.BOOL, _HANDLE, _DWORD, _POINTER, _DWORD, _POINTER
    )
    _ConvertSecurityDescriptor = _function(
        _security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wintypes.BOOL,
        wintypes.LPCWSTR, _DWORD, _POINTER, _POINTER,
    )

    def _succeeded(result: Any) -> None:
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())

    def _process_user() -> str:
        token, size, answer = wintypes.HANDLE(), wintypes.DWORD(), ctypes.create_string_buffer(1024)
        _succeeded(_OpenProcessToken(_GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)))
        try:
            _succeeded(_GetTokenInformation(token, _TOKEN_USER, answer, len(answer), ctypes.byref(size)))
        finally:
            _CloseHandle(token)
        # TOKEN_USER starts with a pointer to the identifier, which is in the same buffer.
        start = (ctypes.c_void_p.from_buffer(answer).value or 0) - ctypes.addressof(answer)
        if not 0 < start < size.value:
            raise OSError("the user of the process cannot be read")
        return _identifier(answer.raw, start)

    def _windows_open(path: str | Path, access: int, *, share: int = _SHARE_READ_WRITE | _SHARE_DELETE,
                      security: Any = None) -> int:
        """A descriptor of the handle of `path`. With `security` the file is new and gets that descriptor."""
        name = os.fspath(path)
        if "\0" in name:
            raise ValueError("embedded null character")
        handle = _CreateFile(
            name, access, share, security, _OPEN_EXISTING if security is None else _CREATE_NEW, _OPEN_FLAGS, None
        )
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_NOINHERIT)  # it owns the handle from here on
        except BaseException:
            _CloseHandle(handle)
            raise

    def _windows_create(path: str) -> int:
        # Protected from inheritance, with full access for each of the three.
        text = f"D:P(A;;FA;;;{_process_user()})(A;;FA;;;{_SYSTEM})(A;;FA;;;{_ADMINISTRATORS})"
        security = wintypes.LPVOID()
        _succeeded(_ConvertSecurityDescriptor(text, 1, ctypes.byref(security), None))
        try:
            attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), security, False)
            return _windows_open(path, _GENERIC_READ | _GENERIC_WRITE, security=ctypes.byref(attributes))
        finally:
            _LocalFree(security)

    def _windows_refusal(descriptor: int, *, directory: bool) -> str | None:
        """Why an open file or directory is not private on Windows, or None when it is."""
        info = os.fstat(descriptor)
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return "is a symbolic link, a junction or another reparse point"
        if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):  # a device and a pipe are neither
            return "is not a directory" if directory else "is not a regular file"
        if not directory and info.st_nlink == 0:
            raise FileNotFoundError(errno.ENOENT, "removed since it was opened")
        if not directory and info.st_nlink != 1:
            return "has more than one hard link"
        try:
            handle, flags, size = msvcrt.get_osfhandle(descriptor), wintypes.DWORD(), wintypes.DWORD()
            _succeeded(_GetVolumeInformation(handle, None, 0, None, None, ctypes.byref(flags), None, 0))
            if not flags.value & _FILE_PERSISTENT_ACLS:
                return "is on a Windows volume without access lists"
            answer = ctypes.create_string_buffer(1 << 17)  # an access list has at most 64 KiB
            _succeeded(
                _GetKernelObjectSecurity(handle, _OWNER_AND_LIST, answer, len(answer), ctypes.byref(size))
            )
            return windows_access(answer.raw, _process_user(), directory=directory)
        except Exception:
            return "has a Windows owner, access list or volume that cannot be read"

    def _set_time(descriptor: int) -> None:
        now = wintypes.FILETIME()
        _GetSystemTime(ctypes.byref(now))
        _succeeded(_SetFileTime(msvcrt.get_osfhandle(descriptor), None, None, ctypes.byref(now)))


def locate(name: str | Path, dir_fd: int | None) -> tuple[str | Path, int | None]:
    """`name` in an open directory, as the path and the `dir_fd` that a call of `os` takes.

    Windows has no call relative to a directory, so there this is a full path below the final path of the directory.
    That path has no link in it. It stays the path of this directory while the descriptor is open, on a local NTFS or
    ReFS volume: the handle does not share DELETE, so nobody can rename or remove the directory, and Windows renames no
    directory that has an open file or directory below it (MS-FSA 2.1.5.15.12). A file server can differ.
    """
    if sys.platform == "win32" and dir_fd is not None:
        answer = ctypes.create_unicode_buffer(1 << 15)
        length = _GetFinalPathName(msvcrt.get_osfhandle(dir_fd), answer, len(answer), 0)
        if not 0 < length < len(answer):
            raise OSError("the path of the directory cannot be read")
        return answer.value.rstrip("\\") + "\\" + str(name), None
    return name, dir_fd


def open_unchecked(
    path: str | Path, *, directory: bool = False, dir_fd: int | None = None, renew: bool = False
) -> int:
    """Open a file or directory to read it, for `check_private`. The last name is never followed when it is a link.

    Only Windows needs `renew`: there a sync and a new time need a handle that can write.
    """
    if sys.platform == "win32":
        path, _ = locate(path, dir_fd)
        return _windows_open(
            path, _GENERIC_READ | (_GENERIC_WRITE if renew else 0),
            share=_SHARE_READ_WRITE | (0 if directory else _SHARE_DELETE),
        )
    # O_NONBLOCK keeps a FIFO from blocking the open before the check refuses it.
    kind = os.O_DIRECTORY if directory else os.O_NONBLOCK
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | kind, dir_fd=dir_fd)


def create_private(name: str, dir_fd: int) -> int:
    """Create a private file in an open directory, to write it. A name that exists is a `FileExistsError`.

    On POSIX a umask can take bits from the mode, so the caller sets it with `set_private_mode`.
    """
    if sys.platform == "win32":
        path, _ = locate(name, dir_fd)
        return _windows_create(str(path))
    return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)


def list_names(directory: int) -> list[str]:
    """The names in an open directory."""
    if sys.platform == "win32":
        return os.listdir(locate("", directory)[0])
    return os.listdir(directory)


def set_private_mode(descriptor: int) -> None:
    """Give a new file the mode 0600. Windows has no mode, and the file got its access list when it was created."""
    if sys.platform != "win32":
        os.fchmod(descriptor, 0o600)


def sync_directory(descriptor: int) -> None:
    """Write the names of a directory to the disk. Windows has no such call, so there a crash of the system can lose a
    new name."""
    if sys.platform != "win32":
        os.fsync(descriptor)


def touch(path: int | str | Path, dir_fd: int | None = None) -> None:
    """Set the time of the last change to now, for an open file or for a name, which is never followed as a link."""
    if sys.platform != "win32":
        if isinstance(path, int):
            os.utime(path)
        else:
            os.utime(path, dir_fd=dir_fd, follow_symlinks=False)
    elif isinstance(path, int):
        _set_time(path)
    else:
        name, _ = locate(path, dir_fd)
        descriptor = _windows_open(name, _FILE_WRITE_ATTRIBUTES)
        try:
            _set_time(descriptor)
        finally:
            os.close(descriptor)


def check_private(descriptor: int, code: str, *, mode: int | None = None, directory: bool = False) -> None:
    """Refuse an open file or directory that is not private, with `code` and a fixed reason that names no path.

    `mode` is the exact mode; without it, group and others may have no access. Windows has no mode and ignores it. A
    file that was removed since it was opened is a `FileNotFoundError`: it is missing, not unsafe.
    """
    what = "the directory" if directory else "the file"

    def refuse(reason: str) -> HintedError:
        return HintedError(code, f"{what} {reason}")

    if sys.platform == "win32":
        if (reason := _windows_refusal(descriptor, directory=directory)) is not None:
            raise refuse(reason)
        return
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
    try:
        descriptor = open_unchecked(path, directory=directory, dir_fd=dir_fd)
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
