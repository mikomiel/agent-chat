"""The worker program against the real HTTP service and PostgreSQL; no production credentials.

test_worker_conformance.py has the frame cases, with a scripted server. These tests prove that the service accepts what
the worker sends, and what its rows are afterwards.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from agent_chat.instance_file import prepare_instance
from agent_chat.models import BACKOFF_SECONDS
from agent_chat.protocol import connection_key_digest
from agent_chat.storage import connect
from tests.agent_chat.test_worker_conformance import config_field, worker_cmd

ROOT = Path(__file__).resolve().parents[2]
HEARTBEAT_STATE = {"native_state": "idle", "stopped": False, "plan_mode": False}


@pytest.fixture
def join_frame(process_api, credentials, tmp_path):
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    return {
        "id": 0,
        "op": "join",
        "enabled": True,
        "directory": str(directory),
        "native_session_id": "worker-native",
        "boot_id": str(uuid4()),
        "server_origin": process_api.origin,
        "host_token": credentials.agent,
        "harness": "pi",
    } | config_field(directory)


def worker(*frames):
    return subprocess.run(
        worker_cmd(),
        input="".join(json.dumps(frame) + "\n" for frame in frames),
        text=True,
        capture_output=True,
        timeout=30,
        cwd=ROOT,
        env={},
    )


@pytest.mark.parametrize("enabled", [False, 1, "true"])
def test_disabled_worker_has_no_files_or_registration(join_frame, db, enabled):
    join_frame["enabled"] = enabled
    result = worker(join_frame)
    assert result.returncode == 1 and result.stderr == ""
    assert json.loads(result.stdout)["error"]["code"] == "INTEGRATION_DISABLED"
    assert not list(Path(join_frame["directory"]).iterdir())
    assert db.execute("SELECT count(*) AS n FROM agent_chat.instances").fetchone()["n"] == 0


def test_worker_real_protocol_and_explicit_end(join_frame, db):
    result = worker(
        join_frame,
        {"id": 1, "op": "heartbeat", "state": {"native_state": "busy", "stopped": True, "plan_mode": True}},
        {"id": 2, "op": "status"},
        {"id": 3, "op": "end"},
    )
    assert result.returncode == 0 and result.stderr == ""
    frames = [json.loads(line) for line in result.stdout.splitlines()]
    assert [frame["id"] for frame in frames] == [0, 1, 2, 3]
    assert frames[2]["result"]["native_state"] == "busy"
    assert frames[2]["result"]["stopped"] is True and frames[2]["result"]["plan_mode"] is True
    # The record is gone after a clean end, so a leak check cannot read the token back: no instance
    # token (64 hex characters) may appear in any frame at all.
    assert not re.search(r"[0-9a-f]{64}", result.stdout) and join_frame["host_token"] not in result.stdout
    assert not Path(frames[0]["result"]["instance_file"]).exists()
    row = db.execute("SELECT * FROM agent_chat.instances").fetchone()
    assert row["ended_at"] is not None
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


@pytest.mark.parametrize(
    "next_frame", [None, {"id": 1, "op": "arbitrary-http", "path": "/v1/sessions"}, {"id": 8, "op": "status"}]
)
def test_eof_and_protocol_failure_end_only_owned_instance(join_frame, db, next_frame):
    result = worker(join_frame, *([] if next_frame is None else [next_frame]))
    assert result.returncode == (0 if next_frame is None else 1)
    assert result.stderr == ""
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is not None
    if next_frame:
        assert json.loads(result.stdout.splitlines()[-1])["error"]["code"] == "INVALID_REQUEST"


@pytest.mark.parametrize("closing", [[], [{"id": 1, "op": "end"}], [{"id": 1, "op": "unknown"}]])
def test_clean_end_eof_and_failure_cleanup_remove_only_the_own_record(join_frame, db, closing):
    sibling = prepare_instance(
        Path(join_frame["directory"]), "peer-native", uuid4(), server_origin=join_frame["server_origin"]
    )
    result = worker(join_frame, *closing)
    assert json.loads(result.stdout.splitlines()[0])["result"]["instance_file"]
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is not None
    # A young peer record is outside the sweep's age gate: only the own file disappears.
    assert [path.name for path in Path(join_frame["directory"]).iterdir()] == [f"{sibling.boot_id}.json"]


def test_failed_end_still_discards_the_record_and_leaves_the_instance_to_the_server_lease(join_frame, db):
    directory = Path(join_frame["directory"])
    with subprocess.Popen(
        worker_cmd(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(json.dumps(join_frame) + "\n")
            process.stdin.flush()
            joined = json.loads(process.stdout.readline())["result"]
            # The server now refuses this binding definitively, so both end attempts fail.
            db.execute("UPDATE agent_chat.principals SET revoked = true WHERE kind = 'agent'")
            process.stdin.write(json.dumps({"id": 1, "op": "end"}) + "\n")
            process.stdin.flush()
            assert json.loads(process.stdout.readline())["error"]["code"] == "UNAUTHENTICATED"
            process.wait(timeout=30)
            assert process.returncode == 1 and process.stderr is not None and process.stderr.read() == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
    assert not Path(joined["instance_file"]).exists()  # nothing local can use a binding whose end failed
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is None  # the lease ends it
    assert list(directory.iterdir()) == []


def test_worker_start_sweeps_only_long_untouched_records_and_never_uses_the_network(join_frame, db):
    directory = Path(join_frame["directory"])
    with socket.socket() as watched:
        # A stale record whose origin is this socket: any probe of it would show up as a connection.
        watched.bind(("127.0.0.1", 0))
        watched.listen(4)
        watched.setblocking(False)
        origin = f"http://127.0.0.1:{watched.getsockname()[1]}"
        stale = prepare_instance(directory, "crashed-native", uuid4(), server_origin=origin)
        fresh = prepare_instance(directory, "other-native", uuid4(), server_origin=origin)
        os.utime(directory / f"{stale.boot_id}.json", (time.time() - 7200, time.time() - 7200))
        result = worker(join_frame, {"id": 1, "op": "end"})
        assert result.returncode == 0 and result.stderr == ""
        with pytest.raises(BlockingIOError):
            watched.accept()
    assert [path.name for path in directory.iterdir()] == [f"{fresh.boot_id}.json"]


def test_heartbeat_touches_only_the_own_record(join_frame, db):
    directory = Path(join_frame["directory"])
    sibling = prepare_instance(directory, "other-native", uuid4(), server_origin=join_frame["server_origin"])
    sibling_path = directory / f"{sibling.boot_id}.json"
    with subprocess.Popen(
        worker_cmd(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(json.dumps(join_frame) + "\n")
            process.stdin.flush()
            own = Path(json.loads(process.stdout.readline())["result"]["instance_file"])
            long_ago = time.time() - 1800
            os.utime(own, (long_ago, long_ago))
            os.utime(sibling_path, (long_ago, long_ago))
            state = {"native_state": "idle", "stopped": False, "plan_mode": False}
            process.stdin.write(json.dumps({"id": 1, "op": "heartbeat", "state": state}) + "\n")
            process.stdin.flush()
            assert "result" in json.loads(process.stdout.readline())
            assert own.stat().st_mtime > time.time() - 60
            assert abs(sibling_path.stat().st_mtime - long_ago) < 1
            process.stdin.close()
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


def _frame(process: subprocess.Popen[str], request: dict[str, Any]) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(json.dumps(request) + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


def test_live_worker_survives_a_server_restart_and_keeps_its_instance(
    process_api, credentials, send, join_frame, db,
) -> None:
    with subprocess.Popen(
        worker_cmd(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            joined = _frame(process, join_frame)["result"]
            record = Path(joined["instance_file"])
            beat = _frame(process, {"id": 1, "op": "heartbeat", "state": HEARTBEAT_STATE})
            assert beat["result"]["instance_id"] == joined["instance_id"]
            process_api.stop()
            # The listener stays open, so each request waits out the client's 3-second socket timeout.
            assert _frame(process, {"id": 2, "op": "pending"}) == {
                "id": 2, "result": {"refused": "TRANSPORT_UNAVAILABLE"}
            }
            assert _frame(process, {"id": 3, "op": "heartbeat", "state": HEARTBEAT_STATE}) == {
                "id": 3, "result": {"refused": "REQUEST_UNCERTAIN"}
            }
            assert process.poll() is None and record.exists()
            row = db.execute("SELECT id, ended_at FROM agent_chat.instances").fetchone()
            assert str(row["id"]) == joined["instance_id"] and row["ended_at"] is None
            process_api.restart(enable_delivery=True)
            assert _frame(process, {"id": 4, "op": "heartbeat", "state": HEARTBEAT_STATE})["result"][
                "instance_id"
            ] == joined["instance_id"]
            message = send(
                process_api, credentials, "synthetic coordination", kind="question",
                recipients=[joined["session_id"]],
            )
            assert _frame(process, {"id": 5, "op": "pending"}) == {
                "id": 5, "result": {"messages": [message["id"]]}
            }
            assert record.exists()
            assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is None
            assert process.stdin is not None
            process.stdin.close()
            process.wait(timeout=30)
            assert process.returncode == 0 and process.stderr is not None and process.stderr.read() == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is not None


#: How long the stalled read holds the clock: past the service's 3 s lock limit, well inside the worker's 20 s request.
CLOCK_HELD_SECONDS = 4


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_settle_waits_out_a_stalled_read_that_holds_the_event_clock(
    process_api, credentials, send, join_frame, db, database, lock_wait,
) -> None:
    """#176: a read that stalls holds the event clock shared. The settle of another instance waits for it past the
    service's 3 s lock limit, so its first try ends without an answer or with a 503, and the client reports either as
    REQUEST_UNCERTAIN. The worker used to end there, the reservation lapsed as uncertain and the message was never
    offered again. Now the worker sends the same settlement again, and the retry lands once the read lets go.
    """
    with subprocess.Popen(
        worker_cmd(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            assert process.stdin is not None and process.stdout is not None
            joined = _frame(process, join_frame)["result"]
            assert "result" in _frame(process, {"id": 1, "op": "heartbeat", "state": HEARTBEAT_STATE})
            message = send(
                process_api, credentials, "synthetic coordination", kind="question",
                recipients=[joined["session_id"]],
            )
            pending = _frame(process, {"id": 2, "op": "pending"})["result"]
            assert pending == {"messages": [message["id"]]}
            grant = _frame(process, {"id": 3, "op": "claim", "key": str(uuid4()), "messages": pending["messages"]})[
                "result"
            ]
            assert grant["dispatch"] is True
            handed = {"outcome": "handed", "reason": None}
            settle = {"id": 4, "op": "settle", "attempt": grant["attempt_id"], "result": handed}
            with connect(database) as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT 1 FROM agent_chat.event_clock WHERE singleton FOR SHARE")
                try:
                    process.stdin.write(json.dumps(settle) + "\n")
                    process.stdin.flush()
                    # Counted from the settle's own wait on the clock, so its first try outlasts the lock limit.
                    lock_wait("agent_chat.event_clock")
                    time.sleep(CLOCK_HELD_SECONDS)
                finally:
                    reader.execute("ROLLBACK")
            # The answer is read after the release: the worker is still inside its request, with the alarm armed.
            answer = process.stdout.readline()
            assert json.loads(answer) == {"id": 4, "result": {"attempt_id": grant["attempt_id"]} | handed}
            attempt = db.execute(
                "SELECT outcome, reason FROM agent_chat.delivery_attempts WHERE id = %s", (grant["attempt_id"],)
            ).fetchone()
            assert attempt == handed
            recipient = db.execute(
                "SELECT handed_at FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
                (message["id"], joined["session_id"]),
            ).fetchone()
            assert recipient is not None and recipient["handed_at"] is not None
            process.stdin.close()
            process.wait(timeout=30)
            assert process.returncode == 0 and process.stderr is not None and process.stderr.read() == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


@contextlib.contextmanager
def _losing_the_first_claim_answer(upstream: str) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """A relay to the service that reads the first claim answer and closes without passing it on.

    Yields its origin and the claim answers that the service gave.
    """
    target = urlsplit(upstream)
    claims: list[dict[str, Any]] = []

    class Relay(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: Any) -> None:
            pass

        def _relay(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            headers = {
                name: value for name, value in self.headers.items()
                if name.lower() not in ("host", "content-length", "connection")
            }
            with closing(HTTPConnection(str(target.hostname), target.port, timeout=10)) as service:
                service.request(self.command, self.path, body or None, headers)
                answer = service.getresponse()
                status, data = answer.status, answer.read()
            if self.path == "/v1/instance/deliveries/claim":
                claims.append(json.loads(data))
                if len(claims) == 1:
                    self.close_connection = True
                    return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _relay

    with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}", claims
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_claim_that_committed_before_its_answer_was_lost_is_deferred_and_offered_again(
    process_api, credentials, send, join_frame, db,
) -> None:
    # The real service and ledger. Only the first answer is lost, after the service committed the claim.
    with (
        _losing_the_first_claim_answer(join_frame["server_origin"]) as (origin, claims),
        subprocess.Popen(
            worker_cmd(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
        ) as process,
    ):
        try:
            joined = _frame(process, join_frame | {"server_origin": origin})["result"]
            assert "result" in _frame(process, {"id": 1, "op": "heartbeat", "state": HEARTBEAT_STATE})
            message = send(
                process_api, credentials, "synthetic coordination", kind="question",
                recipients=[joined["session_id"]],
            )
            offered = {"messages": [message["id"]]}
            assert _frame(process, {"id": 2, "op": "pending"})["result"] == offered
            claim = {"id": 3, "op": "claim", "key": str(uuid4()), "budget_ms": 6000} | offered
            assert _frame(process, claim) == {"id": 3, "result": {"refused": "DELIVERY_BACKOFF"}}
            assert [answer["dispatch"] for answer in claims] == [True, False]
            attempts = db.execute("SELECT id::text, outcome, reason FROM agent_chat.delivery_attempts").fetchall()
            assert attempts == [{"id": claims[0]["attempt"]["id"], "outcome": "deferred", "reason": "unknown"}]
            assert _frame(process, {"id": 4, "op": "pending"})["result"] == {"messages": []}
            # Past the back-off of the ledger, and past the 2 s for which the worker repeats an empty answer.
            time.sleep(max(BACKOFF_SECONDS[0], 2) + 0.1)
            assert _frame(process, {"id": 5, "op": "pending"})["result"] == offered
            assert process.stdin is not None and process.stderr is not None
            process.stdin.close()
            assert process.wait(timeout=30) == 0 and process.stderr.read() == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_grant_that_its_parent_left_is_offered_to_the_next_instance(
    process_api, credentials, send, join_frame, db,
) -> None:
    """#599 against the real ledger: the settlement comes before the end, so the batch is not lost as uncertain."""
    message = None
    for boot in range(2):
        join_frame["boot_id"] = str(uuid4())
        with subprocess.Popen(
            worker_cmd(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
        ) as process:
            try:
                joined = _frame(process, join_frame)["result"]
                assert "result" in _frame(process, {"id": 1, "op": "heartbeat", "state": HEARTBEAT_STATE})
                if message is None:
                    message = send(
                        process_api, credentials, "synthetic coordination", kind="question",
                        recipients=[joined["session_id"]],
                    )
                else:
                    time.sleep(BACKOFF_SECONDS[0] + 0.5)
                assert _frame(process, {"id": 2, "op": "pending"})["result"] == {"messages": [message["id"]]}
                claim = {"id": 3, "op": "claim", "key": str(uuid4()), "messages": [message["id"]]}
                # The input ends right behind the claim, long before the service can answer it.
                output, errors = process.communicate(json.dumps(claim) + "\n", timeout=30)
                assert (process.returncode, output, errors) == (0, "", "")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
        attempts = db.execute("SELECT outcome, reason FROM agent_chat.delivery_attempts").fetchall()
        assert attempts == [{"outcome": "deferred", "reason": "unknown"}] * (boot + 1)
    assert db.execute("SELECT count(*) AS n FROM agent_chat.instances WHERE ended_at IS NULL").fetchone()["n"] == 0


def test_worker_reads_and_marks_sender_receipts_over_real_http(join_frame, db):
    foreign = str(uuid4())
    result = worker(
        join_frame,
        {"id": 1, "op": "receipts"},
        {"id": 2, "op": "receipts_delivered", "receipts": [foreign]},
        {"id": 3, "op": "status"},
        {"id": 4, "op": "end"},
    )
    assert result.returncode == 0 and result.stderr == ""
    frames = [json.loads(line) for line in result.stdout.splitlines()]
    assert frames[1] == {"id": 1, "result": {"receipts": [], "muted": False}}  # the feed carries the session's flag
    # An ID the session does not own is ignored, never disclosed.
    assert frames[2] == {"id": 2, "result": {"delivered": []}}
    assert frames[3]["result"]["muted"] is False  # `status` reports the same flag


# integrations/shared/worker-suite.mjs has the same pair, so the packages and the server agree on the digest.
CONNECTION_KEY = "ack_" + "Ab0-_" * 9
JOIN_DIGEST = "69cee7ece3c44f9c429143b3413bd9b20caa7edb57d66aaaa5ae7d7153672120"


def test_a_join_registers_the_connection_key_digest_and_a_rejoin_moves_the_key(join_frame, process_api, db):
    assert connection_key_digest(CONNECTION_KEY) == JOIN_DIGEST
    instances = []
    for boot in (str(uuid4()), str(uuid4())):
        with subprocess.Popen(
            worker_cmd(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
        ) as process:
            joined = _frame(process, join_frame | {"boot_id": boot, "connection_key_hash": JOIN_DIGEST})
            instances.append(joined["result"]["instance_id"])
            assert JOIN_DIGEST not in Path(joined["result"]["instance_file"]).read_text()
            status, own = process_api.request("GET", "/v1/instance/status", token=CONNECTION_KEY)
            assert status == 200 and own["instance_id"] == instances[-1]
            output, errors = process.communicate(timeout=30)
            assert process.returncode == 0 and errors == ""
            assert JOIN_DIGEST not in json.dumps(joined) + output
    assert instances[0] != instances[1]
    rows = db.execute("SELECT connection_key_hash FROM agent_chat.instances").fetchall()
    assert [row["connection_key_hash"] for row in rows] == [JOIN_DIGEST] * 2


@pytest.mark.parametrize("value", [CONNECTION_KEY, "${AGENT_CHAT_CONNECTION_KEY}", "A" * 64, "", None, 1])
def test_a_join_with_a_malformed_connection_key_digest_is_refused_before_any_request(join_frame, db, value):
    result = worker(join_frame | {"connection_key_hash": value})
    assert result.returncode == 1 and result.stderr == ""
    assert json.loads(result.stdout) == {"id": 0, "error": {"code": "INVALID_REQUEST"}}
    assert not list(Path(join_frame["directory"]).iterdir())
    assert db.execute("SELECT count(*) AS n FROM agent_chat.instances").fetchone()["n"] == 0
