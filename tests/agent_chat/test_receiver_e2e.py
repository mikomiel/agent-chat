"""One Claude Code session with a real receiver process against the real service and PostgreSQL.

integrations/claude-code/test/receiver-conformance.test.js has the cases, with a scripted server. This is the one run
that proves that the service accepts what the receiver sends. By default the receiver is the Node receiver with the
worker of the checkout, in the Node.js that Playwright brings. AGENT_CHAT_TEST_SESSION=<program> selects a native one.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from playwright._impl._driver import compute_driver_executable

from tests.agent_chat.test_worker_conformance import worker_cmd

ROOT = Path(__file__).resolve().parents[2]
SESSION = "synthetic-claude-session"
LIMIT = 15  # seconds, for anything that should happen soon


@pytest.fixture
def delivery_enabled():
    return True


@pytest.fixture
def seat_root():
    # tmp_path is too long: a receiver refuses a socket path of more than 100 bytes, and xdist adds a directory.
    with tempfile.TemporaryDirectory(prefix="seat-") as root:
        yield Path(root).resolve()


def receiver_cmd():
    if program := os.environ.get("AGENT_CHAT_TEST_SESSION"):
        return [program, "receiver"]
    worker_cmd()  # fails when the checkout has no worker
    return [compute_driver_executable()[0], str(ROOT / "integrations/claude-code/scripts/receiver.js")]


class Seat:
    """One Claude Code session: its private directory, its config and its hooks, as frames on the receiver's socket."""

    def __init__(self, root, origin, token, session=SESSION):
        self.session = session
        self.state = root / "s"
        self.state.mkdir(mode=0o700, parents=True)
        self.socket = self.state / f"claude-{sha256(session.encode()).hexdigest()[:16]}.sock"
        self.config = root / "chat.json"
        self.config.touch(0o600)
        config = {"directory": str(self.state), "serverOrigin": origin, "hostToken": token, "python": sys.executable}
        self.config.write_text(json.dumps({"chatEnabled": True, **config}))

    def start(self, command=None):
        environment = {"AGENT_CHAT_CLAUDE_CONFIG": str(self.config)}
        self.process = subprocess.Popen(
            [*(command or receiver_cmd()), self.session, str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
        )

    def connect(self):
        deadline = time.monotonic() + LIMIT
        while True:
            link = socket.socket(socket.AF_UNIX)
            link.settimeout(LIMIT)
            try:
                link.connect(str(self.socket))
                return link
            except OSError:  # it does not listen yet
                link.close()
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.02)

    def hook(self, op, meanwhile=lambda: None, **fields):
        """The reply to one hook, whose output is confirmed."""
        with closing(self.connect()) as link, link.makefile("rwb") as stream:

            def send(frame):
                stream.write(json.dumps(frame).encode() + b"\n")
                stream.flush()

            send({"op": op, "owner_pid": os.getpid(), "permission_mode": "default", **fields})
            meanwhile()
            reply = json.loads(stream.readline())
            if reply.get("ack"):
                send({"op": "done", "outcome": "written"})
            return reply


def eventually(done, what):
    deadline = time.monotonic() + LIMIT
    while not done():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def test_session_against_the_service(process_api, credentials, db, send, seat_root):
    db.execute("UPDATE agent_chat.principals SET harness = 'claude' WHERE id = %s", (credentials.principal,))

    def instances():
        return db.execute(
            "SELECT id, boot_id, created_at, ended_at FROM agent_chat.instances ORDER BY created_at"
        ).fetchall()

    def ask(body):
        target = db.execute("SELECT id FROM agent_chat.sessions").fetchone()["id"]
        return send(process_api, credentials, body, kind="question", recipients=[str(target)])["id"]

    def outcomes():
        return [row["outcome"] for row in db.execute("SELECT outcome FROM agent_chat.delivery_attempts").fetchall()]

    seat = Seat(seat_root, process_api.origin, credentials.agent)
    try:
        began = time.monotonic()
        seat.start()
        joined = seat.hook("start", wait_ms=LIMIT * 1000)
        usual = time.monotonic() - began
        assert joined["context"].startswith("SessionYard is available to this session")
        assert str(instances()[0]["id"]) in joined["context"]

        first = ask("synthetic question")
        assert first in seat.hook("turn", patience_ms=6000)["context"]
        eventually(lambda: outcomes() == ["handed"], "the settlement")

        assert seat.hook("stop") == {"ok": True}
        asked = []
        woken = seat.hook("wait", hold_ms=60_000, meanwhile=lambda: asked.append(ask("synthetic wake")))
        assert asked[0] in woken["context"]
        eventually(lambda: outcomes() == ["handed"] * 2, "the settlement of the wake")

        seat.process.kill()
        seat.process.wait()
        if "AGENT_CHAT_TEST_SESSION" not in os.environ:
            eventually(lambda: instances()[0]["ended_at"], "the end by the worker that is left")
        began = time.monotonic()
        seat.start()
        again = seat.hook("start", wait_ms=LIMIT * 1000)
        assert time.monotonic() - began < 2 + usual  # a busy host needs seconds for a start alone
        old, new = instances()
        assert str(new["id"]) in again["context"]
        assert old["ended_at"] <= new["created_at"] and new["ended_at"] is None

        assert seat.hook("end") == {"ok": True}
        assert seat.process.wait(timeout=LIMIT) == 0
        assert instances()[1]["ended_at"] is not None
        assert not list(seat.state.iterdir())
    finally:
        if seat.process.poll() is None:
            seat.process.send_signal(signal.SIGTERM)
            seat.process.wait(timeout=LIMIT)
