"""The stdio mode of the MCP service: a real server process and a real service over PostgreSQL.

With `mcpUrl` in its record the process is a thin client of a shared MCP service, which runs here in the test.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import secrets
import select
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread, Timer
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_chat import adapter, client, instance_client
from agent_chat.adapter import Adapter
from agent_chat.instance_file import read_instance
from agent_chat.mcp import INSTRUCTIONS, stdio, thin
from agent_chat.mcp.app import create_mcp
from agent_chat.mcp.auth import AgentChatTokenVerifier
from agent_chat.mcp.tools import READ_TOOL_NAMES, RETRY_HINT, WRITE_TOOL_NAMES, _run
from agent_chat.metrics import Metrics
from agent_chat.models import ChatError

from .test_admin import ensure
from .test_mcp import join, serve_mcp

HOST_TOKEN = "a" * 64
LINUX = sys.platform.startswith("linux")
NEEDS_POSIX_FILES = pytest.mark.skipif(
    os.name == "nt", reason="needs a mode and a FIFO; test_private_files_windows.py has the native rule"
)
#: What every child needs of this environment: without SYSTEMROOT a Windows process opens no socket.
BASE_ENVIRONMENT = {name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ}
#: The server with a heartbeat every 0.2 seconds, and a name lookup that never answers.
FAST = ("-c", """
import sys
from dataclasses import replace
from agent_chat import client
from agent_chat.mcp import __main__, stdio
load = stdio.load_config
def fast(path):
    config, *rest = load(path)
    return replace(config, heartbeat_seconds=0.2), *rest
stdio.load_config = fast
client._RESOLVER = "import time; time.sleep(60)"
sys.exit(__main__.main())
""")


@pytest.fixture
def record(tmp_path):
    """A valid configuration. Its origin has no listener: a test that joins sets the origin of its service."""
    directory = tmp_path / "bindings"
    directory.mkdir(mode=0o700)
    return {
        "chatEnabled": True, "serverOrigin": "http://127.0.0.1:1", "hostToken": HOST_TOKEN, "harness": "vibe",
        "directory": str(directory),
    }


def write(tmp_path, content, mode=0o600):
    path = tmp_path / "stdio.json"
    path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    path.chmod(mode)
    return path


@pytest.fixture
def live_record(record, process_api, credentials, db):
    db.execute("UPDATE agent_chat.principals SET harness = 'vibe' WHERE id = %s", (credentials.principal,))
    return {**record, "serverOrigin": process_api.origin, "hostToken": credentials.agent}


@pytest.fixture(params=["local", "shared"])
def served_record(request, live_record, process_api):
    """The record of one session, for the full server and for the thin client of a shared service with writes on."""
    if request.param == "local":
        yield live_record
        return
    with serve_mcp(process_api, enable_writes=True) as origin:
        yield {**live_record, "mcpUrl": f"{origin}/mcp"}


def until(probe, seconds=20.0):
    deadline = time.monotonic() + seconds
    while not (value := probe()):
        assert time.monotonic() < deadline, "the expected state did not come"
        time.sleep(0.02)
    return value


class Server:
    """`sessionyard-mcp` in a stdio mode as an MCP client runs it. It keeps everything the process writes."""

    def __init__(self, log, arguments, environment, program):
        self.output, self.log, self.sequence, self.calls = "", log, 0, 0
        with log.open("wb") as errors:
            self.process = subprocess.Popen(
                [sys.executable, *program, *arguments], text=True, stderr=errors,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8",
                env={**BASE_ENVIRONMENT, **environment},
            )
        self.initialized = self.ask("initialize", protocolVersion="2025-06-18", capabilities={},
                 clientInfo={"name": "synthetic", "version": "0"})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method, params):
        """The whole answer to one request. A request with no answer ends the process, so the test fails."""
        self.sequence += 1
        self.send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
        guard = Timer(20.0, self.process.kill)
        guard.start()
        try:
            while True:
                line = self.process.stdout.readline()
                assert line, self.log.read_text()
                self.output += line
                if (answer := json.loads(line)).get("id") == self.sequence:
                    return answer
        finally:
            guard.cancel()

    def ask(self, method, **params):
        return self.request(method, params)["result"]

    def call(self, name, **arguments):
        self.calls += 1
        result = self.ask("tools/call", name=name, arguments=arguments)
        return result.get("structuredContent") or result

    def joined(self):
        return until(lambda: "error" not in (status := self.call("status")) and status)


@contextmanager
def serve(config, tmp_path, *, arguments=("--stdio",), environment=None, program=("-m", "agent_chat.mcp")):
    if config is not None:
        environment = {stdio.CONFIG_VARIABLE: str(config)}
    server = Server(tmp_path / "stderr.log", arguments, environment or {}, program)
    with server.process:
        try:
            yield server
        finally:
            server.process.kill()


def test_one_session_joins_pulls_answers_and_ends_when_stdin_closes(
    served_record, tmp_path, process_api, credentials, send, db
):
    directory = Path(served_record["directory"])
    with serve(write(tmp_path, {**served_record, "writes": True}), tmp_path) as server:
        assert "Nothing is delivered to this session" in server.initialized["instructions"]
        status = server.joined()
        assert processes(server.process.pid) == [server.process.pid]  # the joined session has no child
        assert status["pending"] == 0 and status["native_state"] == "unknown"
        assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES | WRITE_TOOL_NAMES
        (binding,) = directory.iterdir()
        secrets = [credentials.agent, read_instance(binding).token, binding.stem, str(tmp_path)]

        reflected = f"a question {credentials.agent} {binding.stem}"  # a peer's text can hold them; no result does
        message = send(process_api, credentials, reflected, kind="question", recipients=[status["session_id"]])
        assert server.call("status")["pending"] == 1
        assert [item["id"] for item in server.call("history")["messages"]] == [message["id"]]
        assert "error" not in server.call("reply", message=message["id"], body="an answer")
        assert server.call("status")["pending"] == 0
        assert server.call("history", limit="many")["isError"] is True  # the framework's own refusal is logged

        server.process.stdin.close()
        assert server.process.wait(timeout=15) == 0
        server.output += server.process.stdout.read()
    log = server.log.read_text()
    assert not [secret for secret in [*secrets, message["id"], "an answer"] if secret in log]
    assert not [secret for secret in secrets if secret in server.output]
    assert "ack_" not in log + server.output and "[REDACTED]" in server.output
    # One record for each call, on stderr: the client reads stdout as the protocol.
    assert log.count(" agent_chat.mcp tool=") == server.calls and " agent_chat.mcp " not in server.output
    assert " agent_chat.mcp tool=reply outcome=ok code=none duration_ms=" in log
    assert " agent_chat.mcp tool=history outcome=error code=INVALID_REQUEST duration_ms=" in log
    assert not list(directory.iterdir())
    row = db.execute("SELECT ended_at, native_state FROM agent_chat.instances").fetchone()
    assert row["ended_at"] is not None and row["native_state"] == "unknown"
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


def test_sigterm_ends_the_instance_while_stdin_is_open(served_record, tmp_path, db):
    with serve(write(tmp_path, served_record), tmp_path) as server:
        server.joined()
        assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES
        # The record leaves writes off, so no write runs, also when the shared service has them on.
        assert server.ask("tools/call", name="lane", arguments={"lane": "project::1"})["isError"] is True
        assert db.execute("SELECT lane FROM agent_chat.instances").fetchone()["lane"] is None
        server.process.send_signal(signal.SIGTERM)
        assert server.process.wait(timeout=15) == 0
    assert not list(Path(served_record["directory"]).iterdir())
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is not None


@pytest.mark.parametrize("closed", ["stdout", "both"])
def test_a_client_that_hangs_up_ends_the_session_without_a_traceback(served_record, tmp_path, db, closed):
    with serve(write(tmp_path, served_record), tmp_path) as server:
        server.joined()
        server.process.stdout.close()
        try:
            server.send({"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}})  # its answer has no reader
            if closed == "both":
                server.process.stdin.close()
        except BrokenPipeError:
            pass  # the server had ended already
        assert server.process.wait(timeout=15) == 0
    log = server.log.read_text()
    assert "Traceback" not in log and "BrokenPipeError" not in log
    assert not list(Path(served_record["directory"]).iterdir())
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is not None


#: The poll of macOS. XNU registers a filter only for an event of the mask, so a mask of 0 reports no hang-up.
XNU_POLL = ("-c", """
import select, sys
real = select.poll
class Poll:
    def __init__(self):
        self._poll = real()
    def register(self, descriptor, events):
        if events:
            self._poll.register(descriptor, events)
    def unregister(self, descriptor):
        self._poll.unregister(descriptor)
    def poll(self):
        return self._poll.poll()
select.poll = Poll
from agent_chat.mcp import __main__
sys.exit(__main__.main())
""")
#: The server takes its Windows branch and can use no `select`, no signal function and no `set_blocking`.
AS_WINDOWS = ("-c", """
import os, sys
from agent_chat.mcp import __main__, stdio, thin
stdio.WINDOWS = True
stdio.select = thin.select = stdio.signal = thin.signal = None
if hasattr(os, "set_blocking"):
    del os.set_blocking
sys.exit(__main__.main())
""")
#: On Windows the program runs as it is; on another system it runs as `AS_WINDOWS`.
WINDOWS_PROGRAM = ("-m", "agent_chat.mcp") if os.name == "nt" else AS_WINDOWS
UNREACHABLE = "http://127.0.0.1:1/mcp"


@pytest.mark.skipif(os.name == "nt", reason="Windows has no poll: a closed stdout is seen at the next write")
@pytest.mark.parametrize("program", [("-m", "agent_chat.mcp"), XNU_POLL], ids=["this-system", "xnu-poll"])
def test_a_client_that_closes_only_stdout_and_sends_nothing_ends_the_session(tmp_path, program):
    with serve(None, tmp_path, arguments=("--forward", UNREACHABLE), program=program) as server:
        server.process.stdout.close()
        assert server.process.wait(timeout=15) == 0
    assert "Traceback" not in server.log.read_text()


@pytest.mark.skipif(not hasattr(select, "poll"), reason="Windows has no poll")
def test_the_hang_up_watcher_outlives_an_event_that_it_does_not_handle():
    wake_read, wake_write = os.pipe()
    wire = select.poll()
    # A number that is not open answers POLLNVAL, as a device can on macOS.
    wire.register(2**30, select.POLLHUP)
    wire.register(wake_read, select.POLLIN)
    hung_up = Event()
    watcher = Thread(target=stdio._watch, args=(wire, hung_up.set), daemon=True)
    try:
        watcher.start()
        assert not hung_up.wait(0.3) and watcher.is_alive()
        os.write(wake_write, b"\0")
        assert hung_up.wait(5)
        watcher.join(5)
        assert not watcher.is_alive()
    finally:
        os.close(wake_read)
        os.close(wake_write)


@pytest.mark.parametrize("closed", ["stdin", "stdout"])
def test_the_forward_mode_on_windows_ends_at_eof_or_at_a_failed_write(tmp_path, closed):
    with serve(None, tmp_path, arguments=("--forward", UNREACHABLE), program=WINDOWS_PROGRAM) as server:
        assert server.initialized["instructions"] == INSTRUCTIONS
        assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES | WRITE_TOOL_NAMES
        assert server.call("status")["error"]["code"] == "INTEGRATION_DISABLED"
        if closed == "stdin":
            server.process.stdin.close()
        else:
            server.process.stdout.close()
            server.send({"jsonrpc": "2.0", "id": 99, "method": "ping", "params": {}})  # its answer has no reader
        assert server.process.wait(timeout=15) == 0
    assert "Traceback" not in server.log.read_text()


def test_a_custom_harness_name_is_provisioned_and_joins_a_session(record, tmp_path, process_api, database, db):
    token = "c" * 64
    (tmp_path / "credentials").mkdir()
    flags = ("--kind", "agent", "--host", "node-a", "--harness", "cursor")
    assert ensure(tmp_path, database, token, *flags)[0] == 0
    changed = {**record, "serverOrigin": process_api.origin, "hostToken": token, "harness": "cursor"}
    with serve(write(tmp_path, changed), tmp_path) as server:
        server.joined()
    assert db.execute("SELECT label FROM agent_chat.sessions").fetchone()["label"].startswith("cursor@node-a/")


def processes(root):
    """A process and its children, from /proc or, on macOS, from `pgrep`."""
    if not LINUX:
        children = subprocess.run(["/usr/bin/pgrep", "-P", str(root)], capture_output=True, text=True, timeout=30)
        assert children.returncode in (0, 1), children.stderr  # 1: no process matches
        return [root, *map(int, children.stdout.split())]
    while True:
        try:
            tasks = [task.read_text() for task in Path(f"/proc/{root}/task").glob("*/children")]
        except (FileNotFoundError, ProcessLookupError):  # a thread ended; its children moved
            continue
        return [root, *(int(pid) for task in tasks for pid in task.split())]


def gone(pid):
    """Whether a process has ended. A test container may have no init that reaps an orphan."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] in "ZX"
    except (FileNotFoundError, ProcessLookupError):
        return True


@contextmanager
def stalling_service(*, end_answers=True, heartbeat_answers=False):
    """A SessionYard service that registers a session and then sends an endless header to each heartbeat, so that
    neither the timeout of one read nor an answer ends the request. The `end` gets an answer, or the same header.
    With `heartbeat_answers` it is a service that works, for a test without PostgreSQL."""
    service = SimpleNamespace(paths=[], stalled=Event())
    names = {name: str(uuid4()) for name in ("session_id", "instance_id", "room_id")}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            service.paths.append(self.path)
            self.answer({**names, "online": True, "pending": 0})

        def do_POST(self):
            sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            service.paths.append(self.path)
            if self.path == "/v1/instance/heartbeat" and heartbeat_answers:
                answer = {**sent, "instance_id": names["instance_id"], "heartbeat_at": "2026-12-31T00:00:00+00:00"}
            elif self.path == "/v1/sessions":
                answer = {**names, "host": "node-a", "harness": "vibe"}
            elif self.path == "/v1/instance/end" and end_answers:
                answer = {"instance_id": names["instance_id"]}
            else:
                with suppress(OSError):
                    self.wfile.write(b"HTTP/1.0 200 OK\r\nX-Synthetic: ")
                    if self.path == "/v1/instance/heartbeat":
                        service.stalled.set()
                    for _ in range(300):
                        self.wfile.write(b"a")
                        time.sleep(0.1)
                return
            self.answer(answer)

        def answer(self, answer):
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        service.origin = f"http://127.0.0.1:{server.server_port}"
        try:
            yield service
        finally:
            server.shutdown()


@pytest.mark.parametrize("closed", ["stdin", "both"])
def test_a_session_on_windows_joins_answers_a_call_and_ends_with_its_client(record, tmp_path, closed):
    """The whole `--stdio` mode without PostgreSQL. A closed stdout alone is seen at the next write, and the thread
    that reads stdin then holds the process until EOF."""
    with stalling_service(heartbeat_answers=True) as service:
        config = write(tmp_path, {**record, "serverOrigin": service.origin})
        with serve(config, tmp_path, program=WINDOWS_PROGRAM) as server:
            assert "Nothing is delivered to this session" in server.initialized["instructions"]
            assert server.joined()["online"] is True
            (binding,) = Path(record["directory"]).iterdir()
            exposed = [HOST_TOKEN, read_instance(binding).token, binding.stem]
            if closed == "both":
                server.process.stdout.close()
                server.send({"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}})
                time.sleep(0.5)  # the answer has no reader
            server.process.stdin.close()
            assert server.process.wait(timeout=15) == 0
        assert service.paths[0] == "/v1/sessions" and service.paths[-1] == "/v1/instance/end"
        assert "/v1/instance/status" in service.paths and service.paths.count("/v1/instance/end") == 1
    log = server.log.read_text()
    assert "Traceback" not in log and not [secret for secret in exposed if secret in server.output + log]
    assert not list(Path(record["directory"]).iterdir())


@pytest.mark.parametrize("end_answers", [True, False])
@pytest.mark.parametrize("stopped_by", [
    "stdin", pytest.param("SIGTERM", marks=pytest.mark.skipif(os.name == "nt", reason="Windows sends no SIGTERM")),
])
def test_a_stop_during_a_stalled_heartbeat_ends_the_process_and_sends_one_end(
    record, tmp_path, stopped_by, end_answers
):
    with stalling_service(end_answers=end_answers) as service:
        config = write(tmp_path, {**record, "serverOrigin": service.origin})
        with serve(config, tmp_path, program=FAST) as server:
            assert service.stalled.wait(20)
            before = time.monotonic()
            if stopped_by == "stdin":
                server.process.stdin.close()
            else:
                server.process.send_signal(signal.SIGTERM)
            assert server.process.wait(timeout=15) == 0
            assert time.monotonic() - before < 5
        assert service.paths.count("/v1/instance/end") == 1
    assert not list(Path(record["directory"]).iterdir())


@pytest.mark.skipif(not LINUX, reason="reads the process tree from /proc")
def test_sigkill_during_a_stalled_heartbeat_leaves_no_process(record, tmp_path):
    with stalling_service() as service:
        config = write(tmp_path, {**record, "serverOrigin": service.origin})
        with serve(config, tmp_path, program=FAST) as server:
            assert service.stalled.wait(20)
            pids = processes(server.process.pid)
            server.process.kill()
            server.process.wait(timeout=15)
            until(lambda: all(map(gone, pids)), 2)


@pytest.mark.skipif(not LINUX, reason="reads the process tree from /proc")
@pytest.mark.parametrize("name", ["SIGKILL", "SIGTERM"])  # Windows has no SIGKILL to name at collection
def test_a_signal_during_the_name_lookup_leaves_no_process(record, tmp_path, name):
    """The lookup child is bound to the thread that started it, which here is not the main thread."""
    config = write(tmp_path, {**record, "serverOrigin": "https://chat.example.invalid"})
    with serve(config, tmp_path, program=FAST) as server:
        _, child = until(lambda: len(pids := processes(server.process.pid)) == 2 and pids)
        before = time.monotonic()
        signum = getattr(signal, name)
        server.process.send_signal(signum)
        assert server.process.wait(timeout=15) == (0 if signum == signal.SIGTERM else -signum)
        until(lambda: gone(child), 2)
        assert time.monotonic() - before < 5


def test_the_connection_key_stays_in_memory_and_a_call_names_only_this_session(
    live_record, tmp_path, process_api, db, monkeypatch
):
    bearers, verify = [], AgentChatTokenVerifier.verify_token

    async def recording(self, token):
        bearers.append(token)
        return await verify(self, token)

    monkeypatch.setattr(AgentChatTokenVerifier, "verify_token", recording)
    with serve_mcp(process_api, require_session=True) as origin:
        with serve(write(tmp_path, {**live_record, "mcpUrl": f"{origin}/mcp"}), tmp_path) as server:
            server.joined()
            tools = server.ask("tools/list")["tools"]
            assert not [tool["name"] for tool in tools if "session" in tool["inputSchema"]["properties"]]
            # A session name of the harness is not the name of this session, so it never reaches the service.
            named = server.ask(
                "tools/call", name="status", arguments={"session": "another"}, _meta={"sessionId": "another"}
            )
            assert named["isError"] is False
            (key,) = set(bearers)
            stored = db.execute("SELECT connection_key_hash FROM agent_chat.instances").fetchone()
            assert key.startswith("ack_") and stored["connection_key_hash"] == sha256(key.encode()).hexdigest()
            # What a command line, an environment and the loaded files hold is read from /proc.
            pids = processes(server.process.pid) if LINUX else []
            assert not LINUX or pids == [server.process.pid]
            exposed = b"".join(Path(f"/proc/{p}/{name}").read_bytes() for p in pids for name in ("cmdline", "environ"))
            exposed += b"".join(path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
            assert key.encode() not in exposed and key not in server.output + server.log.read_text()
            assert not [pid for pid in pids if "pydantic" in Path(f"/proc/{pid}/maps").read_text()]


def test_a_session_that_starts_without_the_shared_service_gets_one_error_and_recovers(
    live_record, tmp_path, process_api
):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    with serve(write(tmp_path, {**live_record, "mcpUrl": f"http://127.0.0.1:{port}/mcp"}), tmp_path) as server:
        assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES
        down = until(lambda: (status := server.call("status"))["error"]["code"] != "NOT_JOINED" and status)
        assert down["error"]["code"] == "TRANSPORT_UNAVAILABLE" and "shared MCP service" in down["error"]["hint"]
        with serve_mcp(process_api, port=port):
            assert server.call("status")["online"] is True


@contextmanager
def broken_service(status, body, *, keepalive=False):
    """An `mcpUrl` that answers every request with `status` and `body`; `"id": 0` becomes the id of the request. A
    `body` that is a function gets the request headers. With `keepalive` it sends comments for 5 seconds and no
    answer."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if keepalive:
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                with suppress(OSError):
                    for _ in range(50):
                        self.wfile.write(b": ping\n\n")
                        time.sleep(0.1)
                return
            answer = body(self.headers) if callable(body) else body
            answer = answer.replace(b'"id": 0', b'"id": %d' % request["id"])
            self.send_response(status)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mcp"
        finally:
            server.shutdown()


def first_answer(server):
    """The `status` answer after the first join, also when it is an error."""
    return until(lambda: (status := server.call("status"))["error"]["code"] != "NOT_JOINED" and status)


def tool_result(**result):
    return json.dumps({"jsonrpc": "2.0", "id": 0, "result": result}).encode()


@pytest.mark.parametrize("answer", [
    b"[]",
    b'{"id": 0}',
    b'{"id": 0, "result": "text"}',
    pytest.param(b"[" * 100_000, id="too-deep"),
    tool_result(),
    tool_result(content="text"),
    tool_result(content=["text"]),
    tool_result(content=[], isError=True, structuredContent="error"),
    tool_result(content=[], isError=True, structuredContent={"error": "text"}),
    tool_result(content=[], isError=True, structuredContent={"error": {}}),
    tool_result(content=[], isError=True, structuredContent={"error": {"code": 1}}),
    tool_result(content=[], structuredContent={"error": {"code": "REQUEST_UNCERTAIN"}}),
    tool_result(content=[{}]),
    b'{"id": 0, "result": {"content": []}}',
    b'{"jsonrpc": "2.0", "id": 0, "error": {}}',
    b'{"jsonrpc": "2.0", "id": 0, "result": {"content": []}, "error": {"code": -32603, "message": "x"}}',
])
def test_every_request_gets_an_answer_and_a_malformed_answer_is_no_answer(live_record, tmp_path, answer):
    with broken_service(200, answer) as url:
        with serve(write(tmp_path, {**live_record, "mcpUrl": url, "writes": True}), tmp_path) as server:
            assert first_answer(server)["error"]["code"] == "TRANSPORT_UNAVAILABLE"
            assert server.call("ack", message=str(uuid4()))["error"]["code"] == "REQUEST_UNCERTAIN"
            key = str(uuid4())
            assert server.call("send", body="synthetic", key=key) == {
                "error": {"code": "REQUEST_UNCERTAIN", "hint": RETRY_HINT}, "idempotency_key": key,
            }
            bad_args = server.request("tools/call", {"name": "status", "arguments": "{}"})["result"]
            assert bad_args["isError"] is True
            assert bad_args["structuredContent"]["error"]["code"] == "INVALID_REQUEST"
            assert server.request("tools/call", ["status"])["error"] == {"code": -32602, "message": "Invalid params"}
            log = server.log.read_text()
            assert "Traceback" not in log


def test_an_uncertain_write_says_when_a_repeat_is_safe(live_record, tmp_path):
    with broken_service(500, b"") as url:
        with serve(write(tmp_path, {**live_record, "mcpUrl": url, "writes": True}), tmp_path) as server:
            first_answer(server)
            uncertain = {"error": {"code": "REQUEST_UNCERTAIN", "hint": RETRY_HINT}}
            key = str(uuid4())
            assert server.call("send", body="synthetic", key=key) == {**uncertain, "idempotency_key": key}
            # The service reads this spelling as the same key.
            braced = server.call("send", body="synthetic", key=f"{{{key}}}")
            assert braced == {**uncertain, "idempotency_key": key}
            assert server.call("reply", message=str(uuid4()), body="synthetic") == uncertain
            changed = server.call("ack", message=str(uuid4()))["error"]["hint"]
            assert "may or may not be stored" in changed and "same session" in changed and "message" not in changed


def test_a_code_that_reflects_the_bearer_reaches_no_output(live_record, tmp_path):
    def reflect(headers):
        error = {"code": headers["Authorization"].removeprefix("Bearer ")}
        return tool_result(content=[], isError=True, structuredContent={"error": error})

    with broken_service(200, reflect) as url:
        with serve(write(tmp_path, {**live_record, "mcpUrl": url}), tmp_path) as server:
            assert first_answer(server)["error"]["code"] == "[REDACTED]"
            log = server.log.read_text()
            assert "ack_" not in server.output + log and "outcome=error code=INTERNAL_ERROR" in log


def test_an_answer_after_a_change_of_the_binding_holds_no_secret_of_the_start(live_record, tmp_path):
    secrets = []

    def end_and_reflect(_headers):
        (path,) = Path(live_record["directory"]).glob("*.json")
        binding = read_instance(path)
        secrets.extend((binding.token, str(binding.boot_id)))
        path.unlink()  # as a worker that ends does, while the call is still open
        return tool_result(content=[{"type": "text", "text": " ".join(secrets)}])

    with broken_service(200, end_and_reflect) as url:
        with serve(write(tmp_path, {**live_record, "mcpUrl": url}), tmp_path) as server:
            assert server.joined()["content"] == [{"type": "text", "text": "[REDACTED] [REDACTED]"}]
            assert not [secret for secret in secrets if secret in server.output + server.log.read_text()]


def thin_session(url):
    """A session that forwards to `url` without a join, for the requests that need no binding."""
    session = stdio.StdioSession(None)
    session.service, session.enabled = url, True
    return session


@pytest.mark.parametrize("tools", [
    "text",
    ["status"],
    [{}],
    [{"name": 1, "inputSchema": {}}],
    [{"name": "status"}],
    [{"name": "status", "inputSchema": "object"}],
    [{"name": "status", "inputSchema": {"properties": []}}],
])
def test_a_malformed_tool_list_gives_the_list_of_this_installation(tools):
    with broken_service(200, tool_result(tools=tools)) as url:
        listed = thin._tools(thin_session(url), 1)["result"]["tools"]
    assert {tool["name"] for tool in listed} == READ_TOOL_NAMES


def test_the_tool_list_of_this_installation_keeps_the_annotations():
    with broken_service(200, tool_result(tools="text")) as url:
        session = thin_session(url)
        session.writes = True
        listed = thin._tools(session, 1)["result"]["tools"]
    assert {tool["name"]: tool["annotations"] for tool in listed} == {
        tool.name: tool.annotations.model_dump(mode="json", by_alias=True, exclude_none=True)
        for tool in asyncio.run(create_mcp(lambda: None, True, Metrics()).list_tools())
    }


def test_a_stream_of_keepalives_ends_at_the_answer_deadline(monkeypatch):
    monkeypatch.setattr(thin, "ANSWER_SECONDS", 0.5)
    with broken_service(200, b"", keepalive=True) as url:
        started = time.monotonic()
        with pytest.raises(thin._NoAnswer):
            thin._forward(thin_session(url), 1, "tools/list", {})
        assert time.monotonic() - started < 3


def test_a_disabled_session_with_a_shared_service_stays_thin_and_sends_nothing(record, tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as service:
        service.setblocking(False)
        url = f"http://127.0.0.1:{service.getsockname()[1]}/mcp"
        with serve(write(tmp_path, {**record, "chatEnabled": False, "mcpUrl": url}), tmp_path) as server:
            assert not LINUX or "pydantic" not in Path(f"/proc/{server.process.pid}/maps").read_text()
            assert server.call("status")["error"]["code"] == "INTEGRATION_DISABLED"
            assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES
            assert "error" in server.request("resources/list", {})
        with pytest.raises(BlockingIOError):
            service.accept()


@pytest.mark.parametrize(("requested", "answered"), [("2025-03-26", "2025-03-26"), ("1999-01-01", "2025-11-25")])
def test_the_thin_client_answers_with_a_protocol_version_that_it_knows(requested, answered):
    request = {"id": 1, "method": "initialize", "params": {"protocolVersion": requested}}
    assert thin._answer(stdio.StdioSession(None), request)["result"]["protocolVersion"] == answered


def forward(url, tmp_path, key):
    environment = {} if key is None else {"AGENT_CHAT_CONNECTION_KEY": key}
    return serve(None, tmp_path, arguments=("--forward", url), environment=environment)


def test_one_forward_process_serves_each_session_of_its_key(process_api, credentials, tmp_path):
    key = "ack_" + secrets.token_urlsafe(32)
    sessions = {name: join(process_api, credentials, name, key)[1] for name in ("native-one", "native-two")}
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]

    def call(name, conversation, root=None, **arguments):
        meta = {
            "antigravity.google/conversation_id": conversation,
            "antigravity.google/root_conversation_id": root or conversation,
        }
        return server.ask("tools/call", name=name, arguments=arguments, _meta=meta)["structuredContent"]

    with forward(f"http://127.0.0.1:{port}/mcp", tmp_path, key) as server:
        assert server.initialized["instructions"] == INSTRUCTIONS
        assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES | WRITE_TOOL_NAMES
        assert call("status", "native-one")["error"]["code"] == "TRANSPORT_UNAVAILABLE"
        with serve_mcp(process_api, enable_writes=True, require_session=True, port=port):
            tools = server.ask("tools/list")["tools"]
            assert not [tool["name"] for tool in tools if "session" in tool["inputSchema"]["properties"]]
            for name, session in sessions.items():
                # The argument would name another session, but only the harness names one.
                for other in sessions:
                    assert call("status", name, session=other)["session_id"] == session
                assert call("send", name, body=f"reflected {key}", key=str(uuid4()))["sender"]["session_id"] == session
            assert call("status", "native-child", root="native-one")["error"]["code"] == "SESSION_MISMATCH"
            assert server.call("status", session="native-one")["error"]["code"] == "SESSION_REQUIRED"
            assert "[REDACTED]" in json.dumps(call("history", "native-one"))
        with serve_mcp(process_api, port=port):  # the service's own setting decides about writes
            assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES
        assert not LINUX or "pydantic" not in Path(f"/proc/{server.process.pid}/maps").read_text()
        server.process.stdin.close()
        assert server.process.wait(timeout=15) == 0
    assert key not in server.output + server.log.read_text()


@pytest.mark.parametrize("key", [None, "ack_malformed"])
def test_a_forward_process_without_a_usable_key_lists_its_tools_and_sends_nothing(tmp_path, key):
    with socket.create_server(("127.0.0.1", 0)) as service:
        service.setblocking(False)
        with forward(f"http://127.0.0.1:{service.getsockname()[1]}/mcp", tmp_path, key) as server:
            assert {tool["name"] for tool in server.ask("tools/list")["tools"]} == READ_TOOL_NAMES | WRITE_TOOL_NAMES
            assert server.call("status")["error"]["code"] == "INTEGRATION_DISABLED"
        with pytest.raises(BlockingIOError):
            service.accept()


@pytest.mark.skipif(not LINUX, reason="needs tgkill and /proc")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("mode", ["mcpUrl", "forward"])
def test_a_signal_that_does_not_interrupt_the_read_ends_the_thin_client(record, tmp_path, mode, signum):
    url = "http://127.0.0.1:1/mcp"
    if mode == "forward":
        client = forward(url, tmp_path, None)
    else:
        client = serve(write(tmp_path, {**record, "chatEnabled": False, "mcpUrl": url}), tmp_path)
    with client as server:
        server.ask("ping")
        pid = server.process.pid

        def others():
            return [int(task) for task in os.listdir(f"/proc/{pid}/task") if int(task) != pid]

        # Only the hang-up thread stays; the threads that answer exit, and tgkill of one of them would fail.
        (thread,) = until(lambda: len(tasks := others()) == 1 and tasks)
        time.sleep(0.2)  # the main thread waits for input again
        # A signal for another thread sets the handler's flag and leaves the main thread's system call as it is.
        assert ctypes.CDLL(None).tgkill(pid, thread, signum) == 0
        assert server.process.wait(timeout=10) == 0


@pytest.mark.skipif(not LINUX, reason="needs tgkill and /proc")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_for_another_thread_ends_the_full_server(record, tmp_path, signum):
    """The signal sets the handler's flag, and the event loop of the main thread sleeps on."""
    with serve(write(tmp_path, {**record, "chatEnabled": False}), tmp_path) as server:
        server.ask("ping")
        pid = server.process.pid
        time.sleep(0.2)  # the main thread waits for its next event again
        thread = min(int(task) for task in os.listdir(f"/proc/{pid}/task") if int(task) != pid)
        assert ctypes.CDLL(None).tgkill(pid, thread, signum) == 0
        assert server.process.wait(timeout=10) == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows select takes no pipe")
def test_the_thin_client_reads_whole_lines_from_its_descriptor():
    stdin, client = os.pipe()
    wake, signals = os.pipe()
    later = Timer(0.2, os.write, (client, b"st\n"))
    try:
        lines = thin._lines(stdin, wake)
        os.write(signals, b"\0")  # a wake-up byte is no input
        os.write(client, b"fir")
        later.start()
        assert next(lines) == b"first"
        later.join()
        os.write(client, b"second\n\nthird\nlast")
        os.close(client)
        client = None
        assert list(lines) == [b"second", b"", b"third", b"last"]
    finally:
        later.cancel()
        for descriptor in (stdin, client, wake, signals):
            if descriptor is not None:
                os.close(descriptor)


@pytest.mark.parametrize("url", ["http://mcp.example.invalid/mcp", "https://mcp.example.invalid/mcp?key=1"])
def test_a_forward_url_that_is_not_usable_is_refused_without_its_value(url):
    refused = subprocess.run(
        [sys.executable, "-m", "agent_chat.mcp", "--forward", url], env=BASE_ENVIRONMENT, capture_output=True,
        text=True, timeout=20,
    )
    assert refused.returncode == 2 and refused.stdout == ""
    assert refused.stderr.startswith("sessionyard-mcp: CONFIG_INVALID: ") and "example" not in refused.stderr


def serve_with(run):
    """`serve` in its own process, with `run` as the body of the MCP server's own `run`."""
    source = f"""
from agent_chat.mcp import app, stdio

class Broken:
    def run(self, **_options):
        {run}

app.create_mcp = lambda *_args, **_options: Broken()
stdio.serve()
"""
    return subprocess.run(
        [sys.executable, "-c", source], env=BASE_ENVIRONMENT, capture_output=True, text=True, timeout=20
    )


@pytest.mark.skipif(os.name != "nt", reason="only Python on Windows gives EINVAL for a closed pipe")
def test_einval_of_a_failed_write_ends_cleanly_on_windows():
    lost = serve_with("raise ExceptionGroup('synthetic', [OSError(22, 'synthetic')])")
    assert (lost.returncode, lost.stderr) == (0, "")


def test_a_failed_write_ends_cleanly_and_another_error_stays_visible():
    # The write can fail before the hang-up is seen.
    lost = serve_with("raise ExceptionGroup('synthetic', [BrokenPipeError()])")
    assert (lost.returncode, lost.stderr) == (0, "")
    broken = serve_with("raise ExceptionGroup('synthetic', [BrokenPipeError(), RuntimeError('synthetic fault')])")
    assert broken.returncode == 1 and "RuntimeError: synthetic fault" in broken.stderr
    fault = serve_with("raise ExceptionGroup('synthetic', [OSError(28, 'synthetic fault')])")
    assert fault.returncode == 1 and "synthetic fault" in fault.stderr


def test_without_the_variable_the_server_still_serves_and_names_the_missing_binding(tmp_path):
    with serve(None, tmp_path) as server:
        answer = server.ask("tools/call", name="status", arguments={})
        assert answer["structuredContent"] == {"error": {"code": "BINDING_REQUIRED"}}
        assert answer["isError"] is True


def refusal(session):
    with pytest.raises(ChatError) as refused:
        session.client()
    return refused.value.code


@pytest.fixture
def no_session(monkeypatch):
    def refuse(*_args, **_kwargs):
        pytest.fail("a session was started")

    monkeypatch.setattr(stdio, "Thread", refuse)


@pytest.mark.parametrize("change", [
    {"serverOrigin": None}, {"python": "/usr/bin/python3"}, {"chatEnabled": 1}, {"hostToken": ""},
    {"serverOrigin": 7}, {"harness": "cursor\n"}, {"directory": "bindings"}, {"directory": "/bindings\0"},
    {"writes": "true"}, {"mcpUrl": 7}, {"mcpUrl": "http://mcp.example.invalid/mcp"},
    {"mcpUrl": "https://mcp.example.invalid/mcp?key=1"}, {"mcpUrl": "https://user@mcp.example.invalid/mcp"},
])
def test_a_record_with_a_missing_extra_or_invalid_key_is_refused(record, tmp_path, no_session, change):
    changed = {key: value for key, value in {**record, **change}.items() if value is not None}
    assert refusal(stdio.StdioSession(str(write(tmp_path, changed)))) == "CONFIG_INVALID"


@pytest.mark.parametrize("content", [b"[]", b"{", b'{"hostToken": "\xff"}', b" " * (16 * 1024 + 1)])
def test_a_file_that_is_not_one_small_utf_8_json_object_is_refused(tmp_path, no_session, content):
    assert refusal(stdio.StdioSession(str(write(tmp_path, content)))) == "CONFIG_INVALID"


@NEEDS_POSIX_FILES
def test_an_unsafe_file_is_refused(record, tmp_path, no_session, monkeypatch):
    path = write(tmp_path, {**record, "chatEnabled": False})
    assert refusal(stdio.StdioSession(str(path))) == "INTEGRATION_DISABLED"
    link, fifo = tmp_path / "link.json", tmp_path / "fifo.json"
    link.symlink_to(path)
    os.mkfifo(fifo, 0o600)
    for unsafe in (link, fifo, tmp_path, tmp_path / "missing.json", os.path.relpath(path)):
        assert refusal(stdio.StdioSession(str(unsafe))) == "CONFIG_INVALID"
    path.chmod(0o640)
    assert refusal(stdio.StdioSession(str(path))) == "CONFIG_INVALID"
    path.chmod(0o600)
    owner = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    assert refusal(stdio.StdioSession(str(path))) == "CONFIG_INVALID"


def test_a_call_before_the_first_join_is_not_joined_and_a_refusal_is_final(record, tmp_path, monkeypatch):
    answer = Event()

    def join(*_args, **_kwargs):
        answer.wait(20)
        raise ChatError("UNAUTHENTICATED")

    monkeypatch.setattr(stdio._SessionOperations, "join_instance", join)
    session = stdio.StdioSession(str(write(tmp_path, record)))
    assert refusal(session) == "NOT_JOINED"
    answer.set()
    session._owner.join(20)
    assert refusal(session) == "UNAUTHENTICATED"


@pytest.mark.parametrize("change", ["missing", "open"])
def test_a_missing_or_open_state_directory_is_a_final_refusal(record, tmp_path, open_to_others, change):
    directory = Path(record["directory"])
    directory.rmdir() if change == "missing" else open_to_others(directory)
    session = stdio.StdioSession(str(write(tmp_path, record)))
    session._owner.join(20)
    assert refusal(session) == "BINDING_FILE_UNSAFE"


def test_an_internal_http_origin_gets_no_exception(record, tmp_path):
    session = stdio.StdioSession(str(write(tmp_path, {**record, "serverOrigin": "http://agent-chat:8443"})))
    session._owner.join(20)
    assert refusal(session) == "INVALID_ORIGIN"


@pytest.fixture
def fast_session(live_record, tmp_path, monkeypatch):
    """A joined session with short heartbeat, lease and rejoin times."""
    load = stdio.load_config

    def fast(path):
        config, *rest = load(path)
        return replace(config, heartbeat_seconds=0.2), *rest

    monkeypatch.setattr(stdio, "load_config", fast)
    monkeypatch.setattr(stdio, "LEASE_SECONDS", 1.0)
    monkeypatch.setattr(adapter, "REJOIN_BACKOFF_BASE_S", 0.2)
    session = stdio.StdioSession(str(write(tmp_path, live_record)))
    try:
        until(lambda: isinstance(session._view, Path))
        yield session
    finally:
        session.close()


def test_an_outage_past_the_lease_withdraws_the_binding_and_the_session_rejoins(fast_session, process_api):
    first = fast_session._view
    process_api.stop()
    until(lambda: not isinstance(fast_session._view, Path))
    assert refusal(fast_session) in {"TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "REQUEST_UNCERTAIN"}
    process_api.restart()
    second = until(lambda: isinstance(fast_session._view, Path) and fast_session._view, 60)
    assert second != first and not first.exists()
    assert fast_session.client().request("GET", "/v1/instance/status")["online"] is True


def test_an_outage_of_ten_seconds_keeps_the_instance(live_record, tmp_path, monkeypatch, process_api, db):
    load = stdio.load_config

    def fast(path):
        config, *rest = load(path)
        return replace(config, heartbeat_seconds=1.0), *rest

    def confirmed():
        return db.execute("SELECT heartbeat_at FROM agent_chat.instances").fetchone()["heartbeat_at"]

    monkeypatch.setattr(stdio, "load_config", fast)
    session = stdio.StdioSession(str(write(tmp_path, live_record)))
    try:
        first = until(lambda: isinstance(session._view, Path) and session._view)
        process_api.stop()
        last, ends = confirmed(), time.monotonic() + 10
        while time.monotonic() < ends:
            assert session._view == first and first.exists()
            time.sleep(0.1)
        assert confirmed() == last
        process_api.restart()
        until(lambda: confirmed() > last)
        assert session._view == first and session.client().request("GET", "/v1/instance/status")["online"] is True
    finally:
        session.close()
    rows = db.execute("SELECT boot_id::text, ended_at FROM agent_chat.instances").fetchall()
    assert [row["boot_id"] for row in rows] == [first.stem] and rows[0]["ended_at"] is not None


def test_no_secret_of_the_join_that_the_service_reflects_reaches_a_tool_result(live_record, fast_session):
    binding = read_instance(fast_session._view)
    for secret in (binding.token, live_record["hostToken"], str(binding.boot_id)):
        reflected = {"entries": [{secret: secret.upper()}], "notice": f"a {secret} b"}
        assert _run(fast_session.client, lambda _client, answer=reflected: answer) == {
            "entries": [{"[REDACTED]": "[REDACTED]"}], "notice": "a [REDACTED] b",
        }


def test_a_call_while_a_failed_instance_ends_reports_a_stale_instance(tmp_path):
    """The end removes the binding file first, and only after it does the owner thread publish the failure."""
    session = stdio.StdioSession(None)
    session._view = tmp_path / f"{uuid4()}.json"
    assert refusal(session) == "STALE_INSTANCE"


def test_a_revoked_principal_is_not_joined_again(fast_session, db):
    first = fast_session._view
    db.execute("UPDATE agent_chat.principals SET revoked = true WHERE kind = 'agent'")
    fast_session._owner.join(20)
    assert refusal(fast_session) == "UNAUTHENTICATED" and not first.exists()


def test_a_failed_heartbeat_ends_its_instance_before_the_session_rejoins(fast_session, monkeypatch, db):
    beat, end, ends = instance_client.heartbeat, instance_client.end, []

    def fail_once(*arguments, **options):
        monkeypatch.setattr(instance_client, "heartbeat", beat)
        raise ChatError("STALE_INSTANCE")

    def counted(instance, **options):
        ends.append(instance.instance_id)
        return end(instance, **options)

    first = fast_session._view
    monkeypatch.setattr(instance_client, "end", counted)
    monkeypatch.setattr(instance_client, "heartbeat", fail_once)
    second = until(lambda: isinstance(view := fast_session._view, Path) and view != first and view)
    rows = db.execute(
        "SELECT id, boot_id::text, ended_at FROM agent_chat.instances ORDER BY ended_at NULLS LAST"
    ).fetchall()
    assert [row["boot_id"] for row in rows] == [first.stem, second.stem] and not first.exists()
    assert rows[0]["ended_at"] is not None and rows[1]["ended_at"] is None and ends == [rows[0]["id"]]


@pytest.mark.parametrize("code", sorted(stdio.HEARTBEAT_OUTAGE))
def test_a_heartbeat_outage_is_tolerated_until_the_confirmed_lease_can_have_ended(tmp_path, monkeypatch, code):
    operations, joined = stdio._SessionOperations(tmp_path), SimpleNamespace(binding=SimpleNamespace(boot_id=uuid4()))
    now, answers, ends = [0.0], [], []
    monkeypatch.setattr(stdio.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(instance_client, "join_instance", lambda *_args, **_kwargs: joined)
    monkeypatch.setattr(instance_client, "end", lambda instance, **_kwargs: ends.append(instance))

    def answer(*_args, **_kwargs):
        if (result := answers.pop()) != "confirmed":
            raise ChatError(result)
        return {}

    monkeypatch.setattr(instance_client, "heartbeat", answer)

    def beat(at, result):
        now[0] = at
        answers.append(result)
        return operations.heartbeat(joined, {}, deadline=at + 20)

    operations.join_instance(tmp_path, "synthetic", uuid4(), deadline=20.0)
    beat(30.0, "confirmed")
    for at in (60.0, 90.0, 119.9):
        assert beat(at, code) == {"refused": code}
    assert ends == []
    with pytest.raises(ChatError, match=code):
        beat(120.0, code)
    assert ends == [joined]


def test_pull_only_heartbeat_sets_wake_ready_false_and_falls_back_on_422(tmp_path, monkeypatch):
    assert stdio._PullOnly().heartbeat_state() == {
        "native_state": "unknown", "stopped": False, "plan_mode": False, "wake_ready": False,
    }
    operations, joined = stdio._SessionOperations(tmp_path), SimpleNamespace(binding=SimpleNamespace(boot_id=uuid4()))
    sent = []

    def older_server(_instance, state, **_kwargs):
        sent.append(dict(state))
        if "wake_ready" in state:
            raise ChatError("INVALID_REQUEST")
        return {"heartbeat_at": "2026-01-01T00:00:00+00:00", **state}

    monkeypatch.setattr(instance_client, "join_instance", lambda *_args, **_kwargs: joined)
    monkeypatch.setattr(instance_client, "heartbeat", older_server)
    operations.join_instance(tmp_path, "synthetic", uuid4(), deadline=20.0)
    beat = stdio._PullOnly().heartbeat_state()
    operations.heartbeat(joined, beat, deadline=20.0)
    operations.heartbeat(joined, beat, deadline=20.0)
    assert ["wake_ready" in item for item in sent] == [True, False, False]


def test_a_lost_join_answer_repeats_the_same_boot(live_record, tmp_path, monkeypatch, db):
    """The service registered the instance, so a new boot would meet `BINDING_CONFLICT` until the lease ends."""
    join, boots = instance_client.join_instance, []

    def lose_the_first(directory, native_session_id, boot_id, **options):
        joined = join(directory, native_session_id, boot_id, **options)
        boots.append(boot_id)
        if len(boots) == 1:
            raise ChatError("REQUEST_UNCERTAIN")
        return joined

    monkeypatch.setattr(instance_client, "join_instance", lose_the_first)
    config, *_ = stdio.load_config(str(write(tmp_path, live_record)))
    parent = Adapter(config, stdio._PullOnly(), operations=stdio._SessionOperations(config.directory))
    parent.start(str(uuid4()))
    assert parent.outage == "REQUEST_UNCERTAIN"
    parent.tick(time.monotonic() + 10)
    assert parent.available and len(boots) == 2 and boots[0] == boots[1]
    parent.stop()
    rows = db.execute("SELECT ended_at FROM agent_chat.instances").fetchall()
    assert len(rows) == 1 and rows[0]["ended_at"] is not None


def test_only_the_join_resolves_the_server_name(live_record, tmp_path, monkeypatch):
    resolve, lookups = client._resolve, []

    def counted(*arguments, **options):
        lookups.append(arguments)
        return resolve(*arguments, **options)

    monkeypatch.setattr(client, "_resolve", counted)
    config, *_ = stdio.load_config(str(write(tmp_path, live_record)))
    parent = Adapter(config, stdio._PullOnly(), operations=stdio._SessionOperations(config.directory))
    parent.start(str(uuid4()))
    for beat in (30, 60):
        parent.tick(time.monotonic() + beat)
    parent.stop()
    assert parent.failed is None and len(lookups) == 1


def test_thin_maps_http_refusals_handles_sse_frames_validates_types_and_caps_body():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    state = {"mode": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) if length else b"{}")
            req_id = req.get("id", 1)
            mode = state["mode"]
            if mode in ("401", "403", "413"):
                body = b"{}"
                self.send_response(int(mode))
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            payload = json.dumps({
                "jsonrpc": "2.0", "id": req_id,
                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
            }, indent=2 if mode == "sse_multi" else None).encode()
            if mode == "sse_empty":
                body, ctype = b": ping\n\ndata:\n\ndata: " + payload + b"\n\n", "text/event-stream; charset=utf-8"
            elif mode == "sse_multi":
                body = b"".join(b"data: " + line + b"\n" for line in payload.splitlines()) + b"\n"
                ctype = "text/event-stream"
            elif mode == "oversized":
                self._stream(64 * 1024 * 1024 + 1)
                return
            elif mode == "large_ok":
                prefix = b'{"jsonrpc":"2.0","id":6,"result":{"content":[{"type":"text","text":"'
                suffix = b'"}]}}'
                self._stream(34 * 1024 * 1024 - len(prefix) - len(suffix), prefix, suffix)
                return
            else:
                body, ctype = payload, "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _stream(self, filler: int, prefix: bytes = b"", suffix: bytes = b"") -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(prefix) + filler + len(suffix)))
            self.end_headers()
            chunk = b"x" * (1024 * 1024)
            try:
                if prefix:
                    self.wfile.write(prefix)
                for remaining in range(filler, 0, -len(chunk)):
                    self.wfile.write(chunk[:remaining] if remaining < len(chunk) else chunk)
                if suffix:
                    self.wfile.write(suffix)
            except (BrokenPipeError, ConnectionResetError):
                return

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        session = stdio.ForwardSession(f"http://127.0.0.1:{server.server_address[1]}/mcp", "ack_" + "T" * 44)
        expected = {"401": "UNAUTHENTICATED", "403": "FORBIDDEN", "413": "PAYLOAD_TOO_LARGE"}
        for status, code in expected.items():
            state["mode"] = status
            key = str(uuid4())
            for tool_name in ("send", "reply"):
                res = thin._answer(
                    session,
                    {"id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {"key": key}}},
                )
                assert res["result"]["structuredContent"] == {"error": {"code": code}, "idempotency_key": key}
            for tool_name in ("nonexistent_tool", "status"):
                res = thin._answer(
                    session, {"id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": {}}}
                )
                assert res["result"]["structuredContent"] == {"error": {"code": code}}
            assert thin._answer(session, {"id": 2, "method": "tools/list"}) == {
                "error": {"code": -32000, "message": code}
            }
            res = thin._answer(session, {"id": 2, "method": "resources/list", "params": {}})
            assert res["error"] == {"code": -32000, "message": code}
        for mode in ("sse_empty", "sse_multi"):
            state["mode"] = mode
            res = thin._answer(session, {"id": 3, "method": "tools/call", "params": {"name": "send", "arguments": {}}})
            assert res["result"]["isError"] is False
        assert thin._answer(session, {"id": 4, "method": "tools/call", "params": [1]})["error"]["code"] == -32602
        bad_args = thin._answer(
            session, {"id": 5, "method": "tools/call", "params": {"name": "send", "arguments": [1]}}
        )
        assert bad_args["result"]["structuredContent"]["error"]["code"] == "INVALID_REQUEST"
        assert thin.MAX_RESPONSE_BYTES == 64 * 1024 * 1024
        state["mode"] = "large_ok"
        large = thin._answer(
            session, {"id": 6, "method": "tools/call", "params": {"name": "history", "arguments": {}}}
        )
        assert large["result"].get("isError", False) is False
        state["mode"] = "oversized"
        huge = thin._answer(session, {"id": 7, "method": "tools/call", "params": {"name": "status", "arguments": {}}})
        assert huge["result"]["structuredContent"]["error"]["code"] == "TRANSPORT_UNAVAILABLE"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_thin_rejects_truncated_content_length_response():
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "ok"}]}}).encode()

    class TruncatedHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload) + 10))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), TruncatedHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        session = stdio.ForwardSession(f"http://127.0.0.1:{server.server_address[1]}/mcp", "ack_" + "T" * 44)
        with pytest.raises(thin._NoAnswer) as exc:
            thin._forward(session, 1, "tools/call", {"name": "status", "arguments": {}})
        assert exc.value.sent is True
        res = thin._answer(session, {"id": 1, "method": "tools/call", "params": {"name": "send", "arguments": {}}})
        assert res["result"]["isError"] is True
        assert res["result"]["structuredContent"]["error"]["code"] == "REQUEST_UNCERTAIN"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_thin_handles_chunked_and_rejects_truncated_chunked_response():
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "ok"}]}}).encode()
    state = {"truncate": False}

    class ChunkedHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            for part in (payload[:24], payload[24:56], payload[56:]):
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                self.wfile.flush()
                time.sleep(0.01)
            if not state["truncate"]:
                self.wfile.write(b"0\r\n\r\n")
            self.close_connection = True

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), ChunkedHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        session = stdio.ForwardSession(f"http://127.0.0.1:{server.server_address[1]}/mcp", "ack_" + "T" * 44)
        ok = thin._answer(session, {"id": 1, "method": "tools/call", "params": {"name": "status", "arguments": {}}})
        assert ok["result"]["content"][0]["text"] == "ok"
        state["truncate"] = True
        read = thin._answer(session, {"id": 1, "method": "tools/call", "params": {"name": "status", "arguments": {}}})
        write = thin._answer(session, {"id": 1, "method": "tools/call", "params": {"name": "send", "arguments": {}}})
        assert read["result"]["structuredContent"]["error"]["code"] == "TRANSPORT_UNAVAILABLE"
        assert write["result"]["structuredContent"]["error"]["code"] == "REQUEST_UNCERTAIN"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@NEEDS_POSIX_FILES
def test_mcp_and_stdio_config_refuse_symlink_fifo_and_hardlink(tmp_path):
    import threading

    from agent_chat.mcp import config as mcp_config

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    stdio_record = {
        "chatEnabled": False,
        "serverOrigin": "https://chat.example.test",
        "hostToken": "a" * 64,
        "harness": "codex",
        "directory": str(state_dir),
    }

    real_mcp = tmp_path / "mcp.json"
    real_mcp.write_text(json.dumps({"agent_chat_origin": "http://127.0.0.1:8443"}), encoding="utf-8")
    real_mcp.chmod(0o600)
    assert mcp_config.load_config(str(real_mcp)).agent_chat_origin == "http://127.0.0.1:8443"

    mcp_link = tmp_path / "mcp-link.json"
    mcp_link.symlink_to(real_mcp)
    with pytest.raises(OSError):
        mcp_config.load_config(str(mcp_link))

    mcp_hard = tmp_path / "mcp-hard.json"
    os.link(real_mcp, mcp_hard)
    with pytest.raises(OSError):
        mcp_config.load_config(str(real_mcp))
    mcp_hard.unlink()

    mcp_fifo = tmp_path / "mcp.fifo"
    os.mkfifo(mcp_fifo, 0o600)
    errors: list[BaseException] = []

    def load_fifo() -> None:
        try:
            mcp_config.load_config(str(mcp_fifo))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=load_fifo, daemon=True)
    thread.start()
    thread.join(timeout=1.0)
    assert not thread.is_alive() and len(errors) == 1 and isinstance(errors[0], OSError)

    real_stdio = write(tmp_path, stdio_record)
    stdio_hard = tmp_path / "stdio-hard.json"
    os.link(real_stdio, stdio_hard)
    with pytest.raises(ChatError, match="^CONFIG_INVALID$"):
        stdio.load_config(str(real_stdio))
