"""The whole-command bound of the CLI on Windows, where no alarm exists, and what `produce` refuses there.

On Windows the command runs as it is. On another system it runs without the alarm and with a record that was read
before, so the bound itself is tested there too.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

import pytest

from agent_chat.instance_file import prepare_instance

from .test_cli import SYSTEM, QuietHandler, protocol_server

_BOUND = """
import os, signal, ssl, sys
from pathlib import Path
from agent_chat import cli
if os.name != "nt":
    record = cli.read_instance(Path(os.environ["AGENT_CHAT_INSTANCE_FILE"]))
    cli.read_instance = lambda _path: record
    del signal.SIGALRM, signal.setitimer
    ssl.SSLContext._windows_cert_stores = ()  # this Python cannot read them
    sys.platform = "win32"
cli.CLI_REQUEST_SECONDS = float(sys.argv.pop(1))
raise SystemExit(cli.main())
"""


@pytest.fixture
def command(tmp_path):
    """Run the CLI with a bound of `seconds`. Without a body its stdin stays open and silent."""
    def run(origin, *arguments, body=None, seconds=1.0):
        boot = uuid4()
        directory = tmp_path / "binding"
        directory.mkdir(mode=0o700, exist_ok=True)
        prepare_instance(directory, "bound-native", boot, server_origin=origin)
        with subprocess.Popen(
            [sys.executable, "-c", _BOUND, str(seconds), *arguments],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**SYSTEM, "PATH": os.defpath, "AGENT_CHAT_INSTANCE_FILE": str(directory / f"{boot}.json")},
        ) as process:
            try:
                if body is not None:
                    process.stdin.write(body)
                    process.stdin.close()
                code = process.wait(timeout=20)
                assert process.stderr.read() == b""
                (line,) = process.stdout.read().splitlines()  # one result, never two
                return code, json.loads(line)
            finally:
                process.kill()
    return run


class Stalled(QuietHandler):
    """Reads a request and answers nothing for longer than the bound."""

    def do_GET(self):
        time.sleep(3)

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        time.sleep(3)


def test_a_blocked_read_of_stdin_ends_at_the_bound(command):
    key = str(uuid4())
    result = command("http://127.0.0.1:1", "send", "--room", str(uuid4()), "--key", key)
    assert result == (1, {"error": {"code": "CLI_INTERRUPTED"}, "idempotency_key": key})


def test_a_publication_without_an_answer_is_uncertain_and_a_read_is_not(command):
    key = str(uuid4())
    with protocol_server(Stalled) as origin:
        sent = command(origin, "send", "--room", str(uuid4()), "--key", key, body=b"synthetic")
        read = command(origin, "status", body=b"")
    assert sent == (4, {"error": {"code": "REQUEST_UNCERTAIN"}, "idempotency_key": key})
    assert read == (1, {"error": {"code": "CLI_INTERRUPTED"}})


def test_a_publication_that_never_got_a_connection_is_not_uncertain(command):
    """Fails on 274160c: the POST counted as sent before its TLS handshake."""
    key = str(uuid4())
    with socket.create_server(("127.0.0.1", 0)) as silent:  # the system accepts, and nobody answers the handshake
        origin = f"https://127.0.0.1:{silent.getsockname()[1]}"
        sent = command(origin, "send", "--room", str(uuid4()), "--key", key, body=b"synthetic")
    assert sent == (1, {"error": {"code": "CLI_INTERRUPTED"}, "idempotency_key": key})


def test_a_one_step_reply_without_an_answer_prints_the_key_that_it_sent(command):
    sent = []
    released = threading.Event()

    class Unanswered(QuietHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"session_id": str(uuid4())}).encode())

        def do_POST(self):
            sent.append(self.headers["Idempotency-Key"])
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.flush_headers()
            while not released.wait(0.2):  # a header at a time, so only the bound ends the command
                self.wfile.write(b"X-Synthetic: 1\r\n")

    with protocol_server(Unanswered) as origin:
        try:
            result = command(origin, "reply", str(uuid4()), body=b"synthetic", seconds=5.0)
        finally:
            released.set()
    (key,) = sent
    assert key is not None
    assert result == (4, {"error": {"code": "REQUEST_UNCERTAIN"}, "idempotency_key": key})


def test_a_command_that_ends_first_prints_only_its_own_result(command):
    class Healthy(QuietHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"synthetic": true}')

    with protocol_server(Healthy) as origin:
        assert command(origin, "status", body=b"", seconds=15) == (0, {"result": {"synthetic": True}})


def test_the_producer_of_validation_leases_is_refused_before_it_reads_its_credential(command, tmp_path):
    code, output = command(
        "http://127.0.0.1:1", "produce", "validation-lease", "--credential-file", str(tmp_path / "missing.json"),
        "--lease-script", str(tmp_path / "missing.py"), body=b"",
    )
    assert code == 1 and output["error"]["code"] == "UNSUPPORTED_PLATFORM"
