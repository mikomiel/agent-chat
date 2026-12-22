"""The start of the resolver child is bounded too: an exec that blocks cannot hold the worker past its deadline.

A write lease on the interpreter file makes a real `execve` block: the kernel lets another open of the file, exec
included, wait until the holder releases the lease or `/proc/sys/fs/lease-break-time` (45 s) is over. It needs no
privilege. All values are synthetic and nothing is contacted.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="file leases and vfork are Linux only")

ROOT = Path(__file__).resolve().parents[2]
#: The worker, whose resolver child would run the file named by argv[1]. Its join deadline is far below the lease's
#: 45 s and leaves a loaded host the time to reach the exec.
WORKER = (
    "import sys\n"
    "from agent_chat import instance_worker\n"
    "sys.executable = sys.argv[1]\n"
    "instance_worker.REQUEST_SECONDS = 3\n"
    "raise SystemExit(instance_worker.main())\n"
)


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


def test_an_exec_that_blocks_cannot_hold_the_join_past_its_deadline(stalled: tuple[Path, int], tmp_path: Path) -> None:
    """Fails on dfc7b7f: vfork suspends the worker until the exec is over, so its alarm handler never runs."""
    path, lease = stalled
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    frame = {
        "id": 0,
        "op": "join",
        "enabled": True,
        "directory": str(directory),
        "native_session_id": "exec-native",
        "boot_id": str(uuid4()),
        "server_origin": "https://chat.example.test:8443",
        "host_token": secrets.token_hex(32),
        "harness": "pi",
    }
    worker = subprocess.Popen(
        [sys.executable, "-c", WORKER, str(path)],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # Returns at the end of both output pipes, so a child that kept one open would fail this too. The limit is
        # far below the lease's 45 s and leaves a loaded host time to start the interpreter.
        output, errors = worker.communicate(json.dumps(frame).encode() + b"\n", timeout=20)
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)
        for pipe in (worker.stdin, worker.stdout, worker.stderr):
            if pipe is not None:
                pipe.close()
    assert fcntl.fcntl(lease, fcntl.F_GETLEASE) != fcntl.F_WRLCK, "no exec waited for the lease"
    assert json.loads(output) == {"id": 0, "error": {"code": "TRANSPORT_UNAVAILABLE"}}
    assert (worker.returncode, errors) == (1, b"")
