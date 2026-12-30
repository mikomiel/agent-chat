"""Runs a program, and blocks its call that sets a file time, as a hung file system does.

receiver-conformance.test.js starts it. A stop signal is no replacement: it also stops the timer of the program. Here
this process traces the program, and the kernel stops only the thread that makes such a call. While the file HOLD_NOW
exists, the thread stays stopped; otherwise it goes on. Linux only, without a privilege. HOLD_ARGV is the command,
which gets the rest of the environment.
"""

import ctypes
import json
import os
import platform
import signal
import struct

# The calls of syscall.Futimes and os.Chtimes in Go: the architecture for seccomp, and the numbers.
ARCH, HELD = {
    "x86_64": (0xC000003E, (235, 280)),  # utimes, utimensat
    "aarch64": (0xC00000B7, (88,)),  # utimensat
}[platform.machine()]
PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP, FILTER = 38, 22, 2
ALLOW, TRACE = 0x7FFF0000, 0x7FF00000
TRACEME, CONT, SETOPTIONS = 0, 7, 0x4200
CLONE, EXEC, SECCOMP, EXITKILL = 1 << 3, 1 << 4, 1 << 7, 1 << 20
SECCOMP_EVENT, WALL = 7, 0x40000000

libc = ctypes.CDLL(None, use_errno=True)


def call(function, *arguments):
    if function(*(ctypes.c_long(value) for value in arguments)) < 0:
        raise OSError(ctypes.get_errno(), function.__name__)


def install():
    """Report the held calls of this process, and of what it runs, to the tracer."""
    load, equal, done = 0x20, 0x15, 0x06  # of classic BPF
    steps = [(load, 0, 0, 4), (equal, 0, len(HELD) + 1, ARCH), (load, 0, 0, 0)]
    steps += [(equal, len(HELD) - i, 0, number) for i, number in enumerate(HELD)]
    steps += [(done, 0, 0, ALLOW), (done, 0, 0, TRACE)]
    code = ctypes.create_string_buffer(b"".join(struct.pack("=HBBI", *step) for step in steps))
    program = ctypes.create_string_buffer(struct.pack("@HP", len(steps), ctypes.addressof(code)))
    call(libc.prctl, PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    call(libc.prctl, PR_SET_SECCOMP, FILTER, ctypes.addressof(program), 0, 0)


def trace(program, now):
    os.waitpid(program, 0)
    call(libc.ptrace, SETOPTIONS, program, 0, CLONE | EXEC | SECCOMP | EXITKILL)
    call(libc.ptrace, CONT, program, 0, 0)
    known = {program}
    while True:
        thread, status = os.waitpid(-1, WALL)
        if not os.WIFSTOPPED(status):
            if thread == program:
                return
            continue
        event, number = status >> 16, os.WSTOPSIG(status)
        if event == SECCOMP_EVENT and os.path.exists(now):
            continue
        if event or thread not in known:  # a new thread begins with a stop of its own
            number = 0
        known.add(thread)
        try:
            call(libc.ptrace, CONT, thread, 0, number)
        except ProcessLookupError:  # it was killed meanwhile
            pass


now, argv = os.environ.pop("HOLD_NOW"), json.loads(os.environ.pop("HOLD_ARGV"))
child = os.fork()
if child == 0:
    call(libc.ptrace, TRACEME, 0, 0, 0)
    os.kill(os.getpid(), signal.SIGSTOP)
    install()
    os.execv(argv[0], argv)
trace(child, now)
