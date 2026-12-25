"""A pytest plugin that points the existing worker tests at the Go binary. It changes no test file.

1. A subprocess of `agent_chat.instance_worker` becomes the Go binary. A test that lowers REQUEST_SECONDS through
   `python -c` gets a binary that was built with that limit.
2. `_serve_worker` of test_instance_worker.py runs the real loop in the test process against a real HTTP double; here
   the binary runs against the same double, which also answers the join.
3. `_open_attempt` and `instance_worker._delivery` of test_instance_client.py run a settlement through the fault
   boundary; here the binary joins and settles. A frame does not carry `ChatError.unanswered`, so that part of the
   assertions is trivially true; the count of the POSTs is what those tests check.

GO_WORKER names the binary, GO_MODULE the module directory and SCRATCH the build output directory. With PYTHON_WORKER=1
nothing is replaced, and the same tests are listed: the control run.
"""

import json
import os
import re
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from uuid import UUID, uuid4

import pytest

GO = os.environ["GO_WORKER"]
MODULE = os.environ["GO_MODULE"]
SCRATCH = os.environ["SCRATCH"]
CONTROL = os.environ.get("PYTHON_WORKER") == "1"
LIMIT = re.compile(r"worker\.REQUEST_SECONDS = ([0-9.]+); raise SystemExit\(worker\.main\(\)\)")

launched: set[str] = set()
outcomes: dict[str, str] = {}
running: list[subprocess.Popen] = []
sequences: dict[UUID, tuple[subprocess.Popen, list[int]]] = {}
real_popen = subprocess.Popen


def _with_limit(seconds: str) -> str:
    path = f"{SCRATCH}/worker-limit-{seconds}"
    if not Path(path).exists():
        flags = f"-X github.com/mikomiel/agent-chat/prototypes/go-session/worker.requestTime={seconds}s"
        subprocess.run(["go", "build", "-ldflags", flags, "-o", path, "./cmd/worker"], cwd=MODULE, check=True)
    return path


class Popen(real_popen):
    def __init__(self, args, *rest, **options):
        command = None
        if isinstance(args, list) and args[0] == sys.executable:
            if args[1:] == ["-m", "agent_chat.instance_worker"]:
                command = [GO]
            elif len(args) == 3 and args[1] == "-c" and (limit := LIMIT.search(args[2])):
                command = [GO if CONTROL else _with_limit(limit[1])]
        if command:
            launched.add(os.environ["PYTEST_CURRENT_TEST"].rsplit(" ", 1)[0])
        super().__init__(args if command is None or CONTROL else command, *rest, **options)


def _start() -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-m", "agent_chat.instance_worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={},
    )
    running.append(process)
    return process


def _ask(process: subprocess.Popen, frame: dict) -> dict:
    process.stdin.write(json.dumps(frame) + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def _serve_worker(monkeypatch, tmp_path, handler, frames):
    session, instance, room = (str(uuid4()) for _ in range(3))
    handler.identity = {"instance_id": instance, "session_id": session}

    class Joining(handler):
        def do_POST(self):
            if self.path != "/v1/sessions":
                return super().do_POST()
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps(handler.identity | {"room_id": room, "host": "synthetic-host", "harness": "pi"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Joining)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    directory = tmp_path / "go-binding"
    directory.mkdir(mode=0o700)
    join = {
        "op": "join", "enabled": True, "directory": str(directory), "native_session_id": "http-native",
        "boot_id": str(uuid4()), "server_origin": f"http://127.0.0.1:{server.server_address[1]}",
        "host_token": "2" * 64, "harness": "pi",
    }
    try:
        process = _start()
        text = "".join(json.dumps({"id": index, **frame}) + "\n" for index, frame in enumerate([join, *frames]))
        output, errors = process.communicate(text, timeout=60)
        assert errors == ""
    finally:
        server.shutdown()
        server.server_close()
    return process.returncode, [json.loads(line) for line in output.splitlines()]


def _open_attempt(peer, process_api, credentials, send):
    from agent_chat import instance_client, instance_file

    process = _start()
    peer.state.path = peer.directory / f"{peer.boot}.json"
    joined = _ask(process, {
        "id": 0, "op": "join", "enabled": True, "directory": str(peer.directory), "native_session_id": "pi-native",
        "boot_id": str(peer.boot), "server_origin": peer.origin, "host_token": credentials.agent, "harness": "pi",
    })["result"]
    state = {"native_state": "idle", "stopped": False, "plan_mode": False}
    assert "refused" not in _ask(process, {"id": 1, "op": "heartbeat", "state": state})["result"]
    send(process_api, credentials, "synthetic coordination", kind="question", recipients=[joined["session_id"]])
    messages = _ask(process, {"id": 2, "op": "pending"})["result"]["messages"]
    record = instance_file.read_instance(peer.state.path)
    status, grant = process_api.request(
        "POST", "/v1/instance/deliveries/claim", {"messages": messages}, record.token, {"Idempotency-Key": str(uuid4())}
    )
    assert (status, grant["dispatch"]) == (200, True)
    binding = instance_client.JoinedInstance(
        record, *(UUID(joined[name]) for name in ("session_id", "instance_id", "room_id")), joined["host"], "pi"
    )
    sequences[binding.instance_id] = process, [3]
    return binding, grant["attempt"]["id"]


class _Loop:
    @staticmethod
    def _delivery(joined, frame):
        from agent_chat.contract import ChatError

        process, following = sequences[joined.instance_id]
        reply = _ask(process, frame | {"id": following[0]})
        following[0] += 1
        if "error" in reply:
            raise ChatError(reply["error"]["code"])
        return reply["result"]


def pytest_configure(config):
    subprocess.Popen = Popen


def pytest_collection_modifyitems(items):
    for module in {item.module for item in items}:
        if module.__name__.endswith("test_instance_worker"):
            module._serve_worker = _serve_worker
        if module.__name__.endswith("test_instance_client"):
            module._open_attempt, module.instance_worker = _open_attempt, _Loop


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown():
    while running:
        process = running.pop()
        if process.poll() is None:
            process.stdin.close()
            try:
                process.wait(30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(3)
    sequences.clear()


def pytest_runtest_logreport(report):
    if report.when == "call" or report.failed:
        outcomes[report.nodeid] = "failed" if report.failed else outcomes.get(report.nodeid, report.outcome)


def pytest_terminal_summary(terminalreporter):
    name = "the Python worker (control)" if CONTROL else "the Go binary"
    ran = sorted(launched)
    failed = [test for test in ran if outcomes.get(test) != "passed"]
    terminalreporter.write_line(f"{len(ran)} tests launched {name}: {len(ran) - len(failed)} passed, {len(failed)} failed")
    for test in ran:
        terminalreporter.write_line(f"  {outcomes.get(test)} {test}")
