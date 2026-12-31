"""The start of the resolver child is bounded too: an exec that blocks cannot hold a caller past its alarm.

A write lease on the interpreter file makes a real `execve` block: the kernel lets another open of the file, exec
included, wait until the holder releases the lease or `/proc/sys/fs/lease-break-time` (45 s) is over. It needs no
privilege. All values are synthetic and nothing is contacted.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

fcntl = pytest.importorskip("fcntl", reason="file leases and vfork are Linux only")
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="file leases and vfork are Linux only")

ROOT = Path(__file__).resolve().parents[2]
#: A caller with an alarm, as the CLI has one. Its resolver child would run the file named by argv[1]. The alarm is far
#: below the lease's 45 s and leaves a loaded host the time to reach the exec.
CALLER = """
import signal, sys, time
from agent_chat import client

def ring(*_):
    raise client.Interrupted("synthetic alarm")

sys.executable = sys.argv[1]
signal.signal(signal.SIGALRM, ring)
signal.setitimer(signal.ITIMER_REAL, 3)
try:
    client.resolve_origin("https://chat.example.test:8443", deadline=time.monotonic() + 3)
except client.ChatError as error:
    print(error.code)
"""


@pytest.fixture
def stalled(tmp_path: Path) -> Iterator[tuple[Path, int]]:
    """An executable whose exec blocks until the test ends, and the descriptor that holds its lease."""
    path = tmp_path / "stalled-interpreter"
    path.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    path.chmod(0o700)
    lease = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    try:
        # The kernel tells the holder about a waiting open with SIGIO, which would end this process; SIGURG does not.
        fcntl.fcntl(lease, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(lease, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        yield path, lease
    finally:
        os.close(lease)  # releases the lease: an exec that still waits goes on, and the script exits


def test_an_exec_that_blocks_cannot_hold_a_lookup_past_the_callers_alarm(stalled: tuple[Path, int]) -> None:
    """Fails on dfc7b7f: vfork suspends the caller until the exec is over, so its alarm handler never runs."""
    path, lease = stalled
    # Returns at the end of both output pipes, so a child that kept one open would fail this too. The limit is far
    # below the lease's 45 s and leaves a loaded host time to start the interpreter.
    result = subprocess.run(
        [sys.executable, "-c", CALLER, str(path)], cwd=ROOT, capture_output=True, text=True, timeout=20, check=False
    )
    assert fcntl.fcntl(lease, fcntl.F_GETLEASE) != fcntl.F_WRLCK, "no exec waited for the lease"
    assert (result.returncode, result.stdout, result.stderr) == (0, "TRANSPORT_UNAVAILABLE\n", "")
