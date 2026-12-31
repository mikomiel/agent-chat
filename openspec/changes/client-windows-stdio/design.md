# Design

## The check

`agent_chat/private_files.py` stays the one owner of the rule. It opens the last name itself and not what it links to,
and it checks the handle that the caller then reads. A pure function judges the bytes of the security descriptor, so its
tests run on each system. The part that calls Windows only gets these bytes.

Only a plain entry that allows access is understood. Another kind of entry, such as one with a condition, refuses unless
it only denies. This can refuse a file that is private, and never the other way round.

## The state directory

Windows has no call relative to an open directory in Python. The client keeps the directory open and does not share the
right to delete it. Nobody can then rename or remove it, or a directory above it, so the final path of the handle stays
the path of the directory. MS-FSA 2.1.5.15.12 states this for a rename. It is true for a local NTFS or ReFS volume; a file
server can differ.

Not guaranteed on Windows: the name of a new file is not synced to the disk, because Windows has no such call for a
directory.

## The bound of a command

An exception from a second thread does not reach a main thread that blocks in a system call. So the thread prints the
result and ends the process. It holds a lock, so there is never a second result. From the first publication on the result
is `REQUEST_UNCERTAIN`, because the message can be stored.

## Failure behaviour and credential boundaries

- What cannot be read refuses with the code that a wrong mode has on POSIX. The reason names no path.
- An administrator of the computer can read the token. That is stated in the integration guide.

## Alternatives

- `icacls` as the reader: its output depends on the language, and it opens the name again.
- A new dependency for the Windows API: `ctypes` of the standard library is enough.
- A watch of stdout on Windows: the end of stdin and the 90-second lease end a session.

## Evidence gaps

- Nothing ran on a Windows computer while this change was written. The CI job `windows` is the first run.
- A file server, a ReFS volume and a file of a sync program are not tested.
