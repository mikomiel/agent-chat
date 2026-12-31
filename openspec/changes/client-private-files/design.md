# Design

## Facts from primary sources

- `acl_get_fd_np(fd, ACL_TYPE_EXTENDED)` of Apple Libc returns NULL with `ENOENT` for a file without a list. `acl_get_entry` returns 0 for an entry and -1 with `EINVAL` after the last one (`posix1e/acl_file.c`, `posix1e/acl_entry.c`).
- `fgetattrlist` with `ATTR_CMN_EXTENDED_SECURITY` returns the list as a `kauth_filesec` record (XNU `bsd/vfs/vfs_attrlist.c`, `bsd/sys/kauth.h`).
- On a volume with `MNT_IGNORE_OWNERSHIP` the kernel names each user who is not root as the owner of every file (XNU `vnode_attr_handle_uid_and_gid` in `bsd/vfs/kpi_vfs.c`; `noowners` in `mount(8)`). `fstatfs` returns that flag (`bsd/sys/mount.h`).

## Decisions

**Every list that is not a pure denial refuses.** A home directory has `everyone deny delete`, so a list as such cannot refuse. An entry that allows something can also be harmless, for example for the owner. To tell these apart needs a lookup of users and groups, so each such entry refuses, and the reason names the command that removes it.

**On the open descriptor.** The check reads the list from the descriptor that the client then reads, so a file that is swapped in between does not pass. The config file of a package is the exception: see below.

**A volume that ignores ownership refuses.** There the owner and the mode keep no local user out, so the client refuses, also when it cannot read the options of the volume.

**The lease script of `produce`.** Someone who can change it runs code as the user, so the script and its directory have the same macOS check.

**One owner for each language.** Python has `agent_chat/private_files.py` and Go has `internal/local`. Python uses `ctypes` and Go a system call, because the programs have no cgo and the client gets no new dependency.

**The worker checks for Node.** Node has no call for an access list, and the packages have no native addon. A package gives the path that it opened to the worker, and the worker opens that path again and checks the file that it finds, before it writes a record or sends a request. The path is a symbol property of the record that no copy keeps, so a package that loses it is refused and not let through.

**Fixed reasons.** A reason names the rule and never the path. Codes do not change, except the new `CONFIG_FILE_UNSAFE` of the worker on macOS.

## Limits

- A package reads its config file and closes it before the worker checks the path. When someone replaces the file in between, the worker checks the new file. That needs write access to the directory.
- On a volume without access lists the native worker can refuse a file that the Python client accepts, because the system call then gives an error. The refusal stays.
- The lists of the directories above, of sockets and of lock files are not checked.
- An entry that is added to the config file after the join is not seen.
- A hook reads the config file before the worker checks it. No request is sent before the check.
- When the state directory gets an entry that allows access during a session, the client changes nothing in it, and the binding file stays on disk.
- Libc ignores a failed allocation while it builds a list. The Python check could then see a shorter list.
