# Design

## The watcher on macOS

XNU registers a filter for a polled descriptor only when its mask has a bit, so the mask of stdout is `POLLHUP`. A
descriptor that answers something else, such as `POLLNVAL` for a device, leaves the set. The thread goes on, because it
also wakes for a signal.

On Linux the two masks give the same events for a pipe, a socket, a regular file, `/dev/null` and a terminal.

## Windows

The branch has no watch thread, no wake-up pipe and no signal handler. It reads stdin until its end, and a failed write
ends the process.

## Failure behaviour and credential boundaries

- `--stdio` on Windows reads no file and sends nothing.
- The child that lists the tools still gets no variable of the parent, so no key. On Windows it gets `SYSTEMROOT` only.

## Alternatives

- A thread that polls the Windows pipe handle with `ctypes`, to see a closed stdout at once. Not built: the next write
  ends the process, and the 90-second lease ends an instance.

## Evidence gaps

- Nothing ran on a real Mac or Windows computer while this change was written. CI is the first run.
- On macOS a peer that half-closes a socket that is stdout can look like a hang-up. Not verified.
