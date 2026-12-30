"""Real private HTTP/PG and Python pipe boundaries; no production credentials."""

from __future__ import annotations

import fcntl
import http.client
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from agent_chat import instance_client, instance_worker
from agent_chat.contract import ChatError, DeliveryClaim, DeliveryResult
from agent_chat.instance_file import InstanceSecret, prepare_instance
from agent_chat.models import BACKOFF_SECONDS, Heartbeat
from agent_chat.protocol import connection_key_digest
from agent_chat.storage import connect
from tests.agent_chat.test_worker_conformance import worker_cmd

ROOT = Path(__file__).resolve().parents[2]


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
    }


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


def test_end_drops_the_record_before_the_end_request(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    def discard(directory, boot_id):
        calls.append("discard")

    monkeypatch.setattr(instance_worker.instance_file, "discard_instance", discard)
    monkeypatch.setattr(instance_worker.signal, "setitimer", lambda *args: None)  # no alarm in the test process

    def end(instance, *, deadline=None):
        calls.append("end")
        raise ChatError("TRANSPORT_UNAVAILABLE")

    monkeypatch.setattr(instance_worker.instance_client, "end", end)
    instance = type("Joined", (), {"binding": type("Binding", (), {"boot_id": uuid4()})()})()
    with pytest.raises(ChatError):
        instance_worker._end(instance, Path("/nonexistent"))
    assert calls == ["discard", "end"]


def test_a_stalled_end_is_interrupted_after_a_removal_that_used_up_the_alarm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instance_worker, "REQUEST_SECONDS", 0.2)
    previous = signal.signal(signal.SIGALRM, instance_worker._interrupt)
    try:
        def stalled_discard(directory, boot_id):
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            try:
                time.sleep(5)
            except TimeoutError:
                pass  # the removal swallows the worker's alarm

        deadlines: list[float | None] = []

        def stalled_end(instance, *, deadline=None):
            deadlines.append(deadline)
            time.sleep(5)  # stands for a stall before the request is sent, such as loading the trust store
            return {"ended": True}

        monkeypatch.setattr(instance_worker.instance_file, "discard_instance", stalled_discard)
        monkeypatch.setattr(instance_worker.instance_client, "end", stalled_end)
        instance = type("Joined", (), {"binding": type("Binding", (), {"boot_id": uuid4()})()})()
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            instance_worker._end(instance, Path("/nonexistent"))
        assert time.monotonic() - started < 2  # the alarm armed again after the removal interrupted the end
        assert deadlines == [None]  # under the alarm, like every other worker request
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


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


def test_worker_initial_partial_frame_has_whole_process_deadline(tmp_path):
    started = time.monotonic()
    # Lower the real signal deadline in the child so this exercises the same
    # whole-process alarm without spending the production 20 seconds.
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import agent_chat.instance_worker as worker; "
            "worker.REQUEST_SECONDS = 0.25; "
            "raise SystemExit(worker.main())",
        ],
        cwd=ROOT,
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdin is not None
            process.stdin.write(b"{")
            process.stdin.flush()
            process.wait(timeout=10)
            assert process.stdout is not None and process.stderr is not None
            assert json.loads(process.stdout.read())["error"]["code"] == "REQUEST_UNCERTAIN"
            assert process.stderr.read() == b"" and process.returncode == 1
            assert time.monotonic() - started >= 0.2
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


def _pipe_size(fd: int, size: int) -> None:
    """Set a pipe's capacity where Linux allows it. A refusal (the per-user pipe quota, say) keeps the default."""
    try:
        fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, size)
    except (AttributeError, OSError):
        pass


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_parent_that_keeps_stdout_open_but_never_reads_cannot_hold_the_worker_past_its_deadline(join_frame, db):
    # Issue #150. An empty pending answer inside the worker's own backoff needs no request, so these replies come
    # at once and overfill the 64 KiB stdout pipe. The stalled write, the one-second error reply and the end request
    # each run under a deadline, and nothing may be left buffered for the interpreter to flush at exit.
    limit = 1.0
    requests = [join_frame] + [{"id": index, "op": "pending"} for index in range(1, 2501)]
    payload = "".join(json.dumps(request) + "\n" for request in requests).encode()
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import agent_chat.instance_worker as worker; "
            f"worker.REQUEST_SECONDS = {limit}; "
            "raise SystemExit(worker.main())",
        ],
        cwd=ROOT,
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        stdin = process.stdin.fileno()
        # Known capacities before the worker writes anything: stdout fills at 64 KiB, and stdin holds every request.
        _pipe_size(process.stdout.fileno(), 64 * 1024)
        _pipe_size(stdin, len(payload))

        def feed() -> None:
            # Past the Python buffer, so closing stdin afterwards flushes nothing. A worker that has exited ends it.
            view = memoryview(payload)
            try:
                while view:
                    view = view[os.write(stdin, view) :]
            except BrokenPipeError:
                pass

        # A thread, so that a worker which stops reading stdin cannot keep the parent from its deadline.
        writer = threading.Thread(target=feed, daemon=True)
        try:
            started = time.monotonic()
            writer.start()
            # Stdin stays open, so only the stalled write can end the worker before its 90-second idle limit.
            assert process.wait(timeout=2 * limit + 1 + 3) == 1
            assert time.monotonic() - started >= limit + 1  # both writes stalled: the pipe was full
            assert process.stderr.read() == b""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            writer.join(timeout=3)  # the dead worker's pipe ends the write
    assert not writer.is_alive()
    assert db.execute("SELECT ended_at FROM agent_chat.instances").fetchone()["ended_at"] is not None


def _timed_worker(
    monkeypatch: pytest.MonkeyPatch,
    script: list[tuple[float, dict[str, Any]]],
    pending_results: list[dict[str, Any] | ChatError | OSError],
    *,
    failures: dict[str, list[Any]] | None = None,
    handlers: dict[int, Any] | None = None,
    feed: list[dict[str, Any]] | None = None,
    muted: Any = False,
) -> tuple[int, list[dict[str, Any]], list[tuple[float, str]]]:
    now = 0.0
    instance = instance_client.JoinedInstance(
        InstanceSecret("timed-native", uuid4(), "1" * 64, "http://127.0.0.1:1"),
        uuid4(), uuid4(), uuid4(), "synthetic-host", "pi",
    )
    attempt = str(uuid4())
    frames = iter(
        [(0.0, {"id": 0, "op": "join", "directory": "/synthetic", "host_token": "synthetic-host-secret"})]
        + [(at, {"id": index, **frame}) for index, (at, frame) in enumerate(script, 1)]
    )
    results = iter(pending_results)
    # `feed` is the receipt rows the server lists; `muted` is the flag its feed carries, omitted while it is None.
    # Per-operation outcomes keyed by the last path segment: None succeeds; an error or a callable's raise fails.
    injected = {name: iter(items) for name, items in (failures or {}).items()}
    output = io.BytesIO()
    calls: list[tuple[float, str]] = []

    def readline(_size: int) -> bytes:
        nonlocal now
        item = next(frames, None)
        if item is None:
            return b""
        now, frame = item
        return (json.dumps(frame) + "\n").encode()

    def request(
        _client: Any, method: str, path: str, payload: Any = None, key: Any = None, *, invalid: Any = None
    ) -> dict[str, Any]:
        calls.append((now, path))
        binding = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
        outcome = next(injected.get(path.rsplit("/", 1)[-1], iter(())), None)
        if callable(outcome):
            outcome = outcome()
        if outcome is not None:
            raise outcome
        if path == "/v1/instance/deliveries/pending":
            result = next(results)
            if callable(result):
                result = result()
            if isinstance(result, (ChatError, OSError)):
                raise result
            assert isinstance(result, dict)
            return binding | result
        if path == "/v1/instance/deliveries/claim":
            return {
                "attempt": {
                    "id": attempt, "instance_id": str(instance.instance_id),
                    "admitted_at": "2026-10-19T00:00:00+00:00",
                    "expires_at": "2026-10-19T00:00:30+00:00", "outcome": None,
                },
                "dispatch": False, "messages": [],
            }
        if path.endswith("/result"):
            return binding | {"id": path.split("/")[-2], **payload}
        if path == "/v1/instance/receipts/feed":
            return binding | {"receipts": feed or []} | ({} if muted is None else {"muted": muted})
        if path == "/v1/instance/receipts/feed/delivered":
            return binding | {"delivered": payload["receipts"]}
        if path == "/v1/instance/status":
            return binding
        assert (method, path) in {("POST", "/v1/instance/heartbeat"), ("POST", "/v1/instance/end")}
        if path == "/v1/instance/heartbeat":
            # The real server returns the stored row: the sent state and the lease timestamp.
            return binding | {"heartbeat_at": "2026-10-19T00:00:00+00:00"} | {
                key: payload[key] for key in ("native_state", "stopped", "plan_mode")
            }
        return binding

    with monkeypatch.context() as patch:
        patch.setattr(instance_worker, "_join", lambda _request: instance)
        patch.setattr(instance_worker, "monotonic", lambda: now, raising=False)
        patch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=output)),
        )
        patch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=14, SIGTERM=15, ITIMER_REAL=0,
                            signal=(lambda number, handler: None) if handlers is None
                            else handlers.__setitem__, setitimer=lambda *_args: None,
                            getitimer=lambda *_args: (0.0, 0.0)),  # no alarm is armed, as in the worker's unit tests
        )
        patch.setattr(instance_client.Client, "request", request)
        patch.setattr(time, "sleep", lambda *_args: pytest.fail("worker must not sleep between frames"))
        code = instance_worker.main()
    return code, [json.loads(line) for line in output.getvalue().splitlines()], calls


def _pending_times(calls: list[tuple[float, str]]) -> list[float]:
    return [at for at, path in calls if path == "/v1/instance/deliveries/pending"]


def test_empty_pending_backoff_uses_monotonic_two_four_eight_second_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = [0, 1.99, 2, 3.99, 5.99, 6, 7, 13.99, 14, 15.99, 21.99, 22]
    code, frames, calls = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in times], [{"messages": []}] * len(times)
    )
    assert code == 0
    assert _pending_times(calls) == [0, 2, 6, 14, 22]
    assert [frame["result"] for frame in frames[1:]] == [{"messages": []}] * len(times)
    assert calls[-1] == (22, "/v1/instance/end")


def test_nonempty_pending_resets_backoff_and_is_never_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    message = str(uuid4())
    times = [0, 2, 6, 7, 8, 9, 12, 13]
    code, frames, calls = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in times],
        [{"messages": []}, {"messages": []}, {"messages": [message]}] + [{"messages": []}] * len(times),
    )
    assert code == 0
    assert _pending_times(calls) == [0, 2, 6, 7, 9, 13]
    assert frames[3]["result"] == {"messages": [message]}
    assert [frame["result"] for frame in frames[4:]] == [{"messages": []}] * 5


@pytest.mark.parametrize(
    "changed", [{"native_state": "busy"}, {"stopped": True}, {"plan_mode": True}]
)
def test_only_a_changed_heartbeat_resets_empty_backoff(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any],
) -> None:
    state = {"native_state": "idle", "stopped": False, "plan_mode": False}
    code, _frames, calls = _timed_worker(
        monkeypatch,
        [
            (0, {"op": "heartbeat", "state": state}),
            (1, {"op": "pending"}), (3, {"op": "pending"}),
            (6, {"op": "heartbeat", "state": state}), (6, {"op": "pending"}),
            (7, {"op": "pending"}),
            (8, {"op": "heartbeat", "state": state | changed}), (8, {"op": "pending"}),
            (9, {"op": "pending"}), (10, {"op": "pending"}),
        ],
        [{"messages": []}] * 7,
    )
    assert code == 0
    assert _pending_times(calls) == [1, 3, 7, 8, 10]
    assert [at for at, path in calls if path.endswith("/heartbeat")] == [0, 6, 8]


def test_empty_backoff_never_suppresses_other_lifecycle_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"native_state": "idle", "stopped": False, "plan_mode": False}
    code, frames, calls = _timed_worker(
        monkeypatch,
        [
            (0, {"op": "pending"}),
            (1, {"op": "status"}),
            (1, {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())]}),
            (1, {"op": "settle", "attempt": str(uuid4()),
                 "result": {"outcome": "deferred", "reason": "busy"}}),
            (1, {"op": "heartbeat", "state": state}), (2, {"op": "pending"}),
            (3, {"op": "heartbeat", "state": state}), (3, {"op": "end"}),
        ],
        [{"messages": []}] * 2,
    )
    assert code == 0 and len(frames) == 9
    assert _pending_times(calls) == [0, 2]
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == [
        "pending", "status", "claim", "result", "heartbeat", "pending", "heartbeat", "end"
    ]


@pytest.mark.parametrize("invalid", [{"unexpected": True}, {"id": 99}])
def test_pending_frame_validation_precedes_the_empty_cache(
    monkeypatch: pytest.MonkeyPatch, invalid: dict[str, Any],
) -> None:
    code, frames, calls = _timed_worker(
        monkeypatch, [(0, {"op": "pending"}), (1, {"op": "pending", **invalid})], [{"messages": []}] * 2
    )
    assert code == 1 and frames[-1] == {"id": 2, "error": {"code": "INVALID_REQUEST"}}
    assert _pending_times(calls) == [0]
    assert calls[-1] == (1, "/v1/instance/end")


def test_definite_pending_refusal_is_not_cached_as_an_empty_success(monkeypatch: pytest.MonkeyPatch) -> None:
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(at, {"op": "pending"}) for at in [0, 2, 3, 4, 7]],
        [{"messages": []}, ChatError("DELIVERY_BLOCKED"), {"messages": []}, {"messages": []},
         {"messages": []}],
    )
    assert code == 0
    assert _pending_times(calls) == [0, 2, 3, 7]
    assert frames[2] == {"id": 2, "result": {"refused": "DELIVERY_BLOCKED"}}
    assert frames[3] == {"id": 3, "result": {"messages": []}}


@pytest.mark.parametrize(
    ("bad_result", "error_code"),
    [
        ({}, "INVALID_RESPONSE"),
        ({"messages": "malformed"}, "INVALID_RESPONSE"),
        ({"messages": [str(uuid4()), "not-a-uuid"]}, "INVALID_RESPONSE"),
        # A malformed or foreign binding in the envelope is a protocol violation, not an outage.
        ({"instance_id": "not-a-uuid", "messages": []}, "INVALID_RESPONSE"),
        ({"instance_id": str(uuid4()), "messages": []}, "INVALID_RESPONSE"),
        ({"session_id": str(uuid4()), "messages": []}, "INVALID_RESPONSE"),
        (OSError("synthetic network failure"), "REQUEST_UNCERTAIN"),
    ],
)
def test_pending_failure_still_ends_the_worker_without_replaying_empty_metadata(
    monkeypatch: pytest.MonkeyPatch, bad_result: dict[str, Any] | ChatError | OSError, error_code: str,
) -> None:
    code, frames, calls = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in [0, 2, 3]], [{"messages": []}, bad_result]
    )
    assert code == 1 and frames[-1] == {"id": 2, "error": {"code": error_code}}
    assert _pending_times(calls) == [0, 2]
    assert calls[-1] == (2, "/v1/instance/end")


def test_empty_pending_backoff_is_owned_by_each_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in [0, 2, 6]], [{"messages": []}] * 3
    )
    second = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in [0, 1, 2]], [{"messages": []}] * 3
    )
    assert first[0] == second[0] == 0
    assert _pending_times(first[2]) == [0, 2, 6]
    assert _pending_times(second[2]) == [0, 2]


def test_the_first_pending_request_has_no_monotonic_epoch_assumption(monkeypatch: pytest.MonkeyPatch) -> None:
    code, frames, calls = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in [-100, -99, -98]], [{"messages": []}] * 3
    )
    assert code == 0 and len(frames) == 4
    assert _pending_times(calls) == [-100, -98]


# Short transport outages: a bounded outage must not end the session.
HEARTBEAT_STATE = {"native_state": "idle", "stopped": False, "plan_mode": False}
LEASE = instance_worker.LEASE_SECONDS


def _ends(calls: list[tuple[float, str]]) -> int:
    return sum(1 for _at, path in calls if path == "/v1/instance/end")


def _sigterm(handlers: dict[int, Any], code: str = "TRANSPORT_UNAVAILABLE", *, unanswered: bool = False) -> Any:
    """A request that fails the way the HTTP client does when SIGTERM interrupts it (`unanswered`: with no answer)."""

    def interrupted() -> ChatError:
        with pytest.raises(TimeoutError):
            handlers[15](15, None)
        return ChatError(code, unanswered=unanswered)

    return interrupted


def test_the_lease_bound_is_the_server_lease() -> None:
    assert LEASE == 90


@pytest.mark.parametrize("code", ["TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE"])
def test_pending_outage_inside_the_bound_is_a_soft_refusal_and_is_not_cached(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    times = [1, 2, 1 + LEASE - 0.1, 1 + LEASE - 0.05]
    code_, frames, calls = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in times],
        [ChatError(code), ChatError(code), ChatError(code), {"messages": []}],
    )
    assert code_ == 0
    assert [frame["result"] for frame in frames[1:]] == [{"refused": code}] * 3 + [{"messages": []}]
    # A refusal never arms the empty backoff, so every poll reaches HTTP; the worker itself does not retry.
    assert _pending_times(calls) == times
    assert _ends(calls) == 1 and calls[-1][1] == "/v1/instance/end"


@pytest.mark.parametrize("code", ["TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE"])
def test_pending_outage_at_the_bound_ends_the_worker(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    # The streak starts at its first failure, not at the join.
    code_, frames, calls = _timed_worker(
        monkeypatch, [(at, {"op": "pending"}) for at in (5, 5 + LEASE, 5 + LEASE + 1)], [ChatError(code)] * 3
    )
    assert code_ == 1 and frames[-1] == {"id": 2, "error": {"code": code}}
    assert _pending_times(calls) == [5, 5 + LEASE]
    assert calls[-1] == (5 + LEASE, "/v1/instance/end")


@pytest.mark.parametrize("code", ["TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "REQUEST_UNCERTAIN"])
def test_heartbeat_outage_inside_the_bound_is_a_soft_refusal_that_publishes_nothing(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    touched: list[Path] = []
    monkeypatch.setattr(instance_worker.instance_file, "touch_instance", lambda *args: touched.append(args[0]))
    beat = {"op": "heartbeat", "state": HEARTBEAT_STATE}
    code_, frames, calls = _timed_worker(
        monkeypatch,
        [(30, beat), (60, beat), (61, beat)],
        [],
        failures={"heartbeat": [ChatError(code), ChatError(code), None]},
    )
    assert code_ == 0
    assert [frame["result"].get("refused") for frame in frames[1:]] == [code, code, None]
    assert [at for at, path in calls if path.endswith("/heartbeat")] == [30, 60, 61]
    assert len(touched) == 1  # only the successful heartbeat touches the record


@pytest.mark.parametrize("code", ["TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "REQUEST_UNCERTAIN"])
def test_heartbeat_outage_at_the_bound_ends_the_worker(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    beat = {"op": "heartbeat", "state": HEARTBEAT_STATE}
    code_, frames, calls = _timed_worker(
        monkeypatch, [(30, beat), (30 + LEASE - 0.1, beat), (30 + LEASE, beat)], [],
        failures={"heartbeat": [ChatError(code)] * 3},
    )
    assert code_ == 1 and frames[-1] == {"id": 3, "error": {"code": code}}
    assert [frame["result"] for frame in frames[1:3]] == [{"refused": code}] * 2
    assert calls[-1] == (30 + LEASE, "/v1/instance/end")


def test_a_pending_outage_ends_the_worker_while_heartbeats_keep_succeeding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The silent-deafness case: the lease is renewed, yet the poll has failed for the whole bound.
    beat = {"op": "heartbeat", "state": HEARTBEAT_STATE}
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "pending"}), (30, beat), (45, {"op": "pending"}), (60, beat), (89, beat),
         (1 + LEASE - 0.1, {"op": "pending"}), (1 + LEASE, {"op": "pending"})],
        [ChatError("TRANSPORT_UNAVAILABLE")] * 4,
    )
    assert code == 1 and frames[-1] == {"id": 7, "error": {"code": "TRANSPORT_UNAVAILABLE"}}
    assert [frame["result"].get("refused") for frame in frames[1:7]] == [
        "TRANSPORT_UNAVAILABLE", None, "TRANSPORT_UNAVAILABLE", None, None, "TRANSPORT_UNAVAILABLE"
    ]
    assert calls[-1] == (1 + LEASE, "/v1/instance/end")


def test_a_pending_success_does_not_clear_a_heartbeat_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    beat = {"op": "heartbeat", "state": HEARTBEAT_STATE}
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, beat), (30, {"op": "pending"}), (60, {"op": "pending"}), (1 + LEASE, beat)],
        [{"messages": []}] * 2,
        failures={"heartbeat": [ChatError("REQUEST_UNCERTAIN")] * 2},
    )
    assert code == 1 and frames[-1] == {"id": 4, "error": {"code": "REQUEST_UNCERTAIN"}}
    assert calls[-1] == (1 + LEASE, "/v1/instance/end")


@pytest.mark.parametrize("operation", ["pending", "heartbeat"])
def test_a_success_of_the_same_op_resets_its_streak(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    # The streak started at 1 would end the worker at 91. The success at 50 starts a new one at 60.
    outcomes: list[ChatError | None] = [
        ChatError("TRANSPORT_UNAVAILABLE"), None, ChatError("SERVICE_UNAVAILABLE"),
        ChatError("SERVICE_UNAVAILABLE"), ChatError("SERVICE_UNAVAILABLE"),
    ]
    op_frame = {"op": "pending"} if operation == "pending" else {"op": "heartbeat", "state": HEARTBEAT_STATE}
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(at, op_frame) for at in (1, 50, 60, 100, 60 + LEASE)],
        [{"messages": []} if outcome is None else outcome for outcome in outcomes] if operation == "pending" else [],
        failures={"heartbeat": list(outcomes)} if operation == "heartbeat" else None,
    )
    assert code == 1 and frames[-1] == {"id": 5, "error": {"code": "SERVICE_UNAVAILABLE"}}
    assert [frame["result"].get("refused") for frame in frames[1:5]] == [
        "TRANSPORT_UNAVAILABLE", None, "SERVICE_UNAVAILABLE", "SERVICE_UNAVAILABLE",
    ]
    assert calls[-1] == (60 + LEASE, "/v1/instance/end")


def test_an_admission_refusal_proves_the_server_answered_and_resets_the_pending_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, frames, _calls = _timed_worker(
        monkeypatch,
        [(at, {"op": "pending"}) for at in (1, 2, 1 + LEASE)],
        [ChatError("TRANSPORT_UNAVAILABLE"), ChatError("DELIVERY_BLOCKED"), ChatError("TRANSPORT_UNAVAILABLE")],
    )
    assert code == 0
    assert [frame["result"] for frame in frames[1:]] == [
        {"refused": "TRANSPORT_UNAVAILABLE"}, {"refused": "DELIVERY_BLOCKED"}, {"refused": "TRANSPORT_UNAVAILABLE"},
    ]


def test_a_failed_heartbeat_does_not_count_as_published_state(monkeypatch: pytest.MonkeyPatch) -> None:
    busy = HEARTBEAT_STATE | {"native_state": "busy"}
    code, _frames, calls = _timed_worker(
        monkeypatch,
        [
            (0, {"op": "heartbeat", "state": HEARTBEAT_STATE}),
            (1, {"op": "pending"}),
            (1.5, {"op": "heartbeat", "state": busy}),
            (1.6, {"op": "pending"}),
            (2, {"op": "heartbeat", "state": busy}),
            (2.1, {"op": "pending"}),
        ],
        [{"messages": []}] * 2,
        failures={"heartbeat": [None, ChatError("REQUEST_UNCERTAIN"), None]},
    )
    assert code == 0
    # The empty backoff set at 1 still holds at 1.6; the retried change at 2 is the first publication.
    assert _pending_times(calls) == [1, 2.1]


@pytest.mark.parametrize("operation", ["pending", "heartbeat"])
@pytest.mark.parametrize(
    "code",
    ["STALE_INSTANCE", "UNAUTHENTICATED", "INVALID_REQUEST", "INVALID_RESPONSE", "HTTP_REFUSED", "REDIRECT_REFUSED"],
)
def test_other_pending_and_heartbeat_failures_stay_fatal_inside_the_lease(
    monkeypatch: pytest.MonkeyPatch, operation: str, code: str,
) -> None:
    frame = {"op": "pending"} if operation == "pending" else {"op": "heartbeat", "state": HEARTBEAT_STATE}
    code_, frames, calls = _timed_worker(
        monkeypatch, [(1, frame)], [ChatError(code)],
        failures={"heartbeat": [ChatError(code)]},
    )
    assert code_ == 1 and frames[-1] == {"id": 1, "error": {"code": code}}
    assert calls[-1] == (1, "/v1/instance/end")


def test_pending_request_uncertain_stays_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, {"op": "pending"})], [ChatError("REQUEST_UNCERTAIN")]
    )
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "REQUEST_UNCERTAIN"}}
    assert calls[-1] == (1, "/v1/instance/end")


@pytest.mark.parametrize("code", ["TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE"])
def test_status_outage_at_the_bound_ends_the_worker(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    status = {"op": "status"}
    code_, frames, calls = _timed_worker(
        monkeypatch, [(5, status), (5 + LEASE - 0.1, status), (5 + LEASE, status)], [],
        failures={"status": [ChatError(code)] * 3},
    )
    assert code_ == 1 and frames[-1] == {"id": 3, "error": {"code": code}}
    assert [frame["result"] for frame in frames[1:3]] == [{"refused": code}] * 2
    assert calls[-1] == (5 + LEASE, "/v1/instance/end")


@pytest.mark.parametrize("between", ["claim", "status"])
def test_an_answered_claim_or_status_ends_a_status_outage(monkeypatch: pytest.MonkeyPatch, between: str) -> None:
    # A status is asked only after a grant, so two brief outages can lie far apart with no other status between them.
    frames_in = {
        "claim": {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())]},
        "status": {"op": "status"},
    }
    failures = [ChatError("SERVICE_UNAVAILABLE"), None, ChatError("SERVICE_UNAVAILABLE")]
    if between == "claim":
        del failures[1]
    code, frames, _calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "status"}), (30, frames_in[between]), (1 + LEASE, {"op": "status"})],
        [],
        failures={"status": failures},
    )
    assert code == 0
    assert frames[-1]["result"] == {"refused": "SERVICE_UNAVAILABLE"}


@pytest.mark.parametrize(
    ("operation", "code"),
    [(operation, code) for operation in ("claim", "end")
     for code in ("TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "REQUEST_UNCERTAIN")]
    # A status is a GET, which the client never reports as uncertain: the rule of `pending`.
    + [("status", "REQUEST_UNCERTAIN")],
)
def test_claim_and_end_outages_and_an_uncertain_status_stay_fatal(
    monkeypatch: pytest.MonkeyPatch, operation: str, code: str,
) -> None:
    """A settle outage is sent again until the request deadline instead (#176); its tests follow below."""
    frames_in = {
        "claim": {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())]},
        "status": {"op": "status"},
        "end": {"op": "end"},
    }
    key = {"claim": "claim", "status": "status", "end": "end"}[operation]
    code_, frames, calls = _timed_worker(
        monkeypatch, [(1, frames_in[operation])], [], failures={key: [ChatError(code)] * 2}
    )
    assert code_ == 1 and frames[-1] == {"id": 1, "error": {"code": code}}
    # The failed request, then the failure path's own end attempt.
    assert calls[-2][0] == 1 and calls[-2][1].endswith(key) and calls[-1] == (1, "/v1/instance/end")
    assert len(frames) == 2  # the join reply and the one error frame


@pytest.mark.parametrize(
    "code", ["DELIVERY_CLOSED", "DELIVERY_EXHAUSTED", "DELIVERY_INELIGIBLE", "MESSAGE_EXPIRED", "NOT_FOUND"],
)
def test_a_definite_settlement_refusal_is_soft_and_the_worker_keeps_serving(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    """A reservation that lapsed while the native send ran answers DELIVERY_CLOSED. That is the ledger's
    decision, not a failed transport, so the session must not end over it."""
    settle = {"op": "settle", "attempt": str(uuid4()), "result": {"outcome": "handed", "reason": None}}
    code_, frames, calls = _timed_worker(
        monkeypatch, [(1, settle), (2, {"op": "status"})], [], failures={"result": [ChatError(code)]},
    )
    assert code_ == 0
    assert frames[1]["result"] == {"refused": code}
    assert frames[2]["result"]["instance_id"]
    assert calls[-1] == (2, "/v1/instance/end")


# #176: a settlement that gets no answer is sent again, with the same attempt and result, inside the request's
# deadline. These tests call `_delivery` on a clock they own: the worker's `monotonic` reads it and its `sleep`
# advances it. `tests/agent_chat/test_instance_client.py` runs the same loop against the real client and server.
SETTLE_NO_ANSWER = ["REQUEST_UNCERTAIN", "SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE"]


def _no_answer(code: str) -> ChatError:
    """What the client raises when the request got no status, or a 5xx."""
    return ChatError(code, unanswered=True)


class _Clock:
    def __init__(self) -> None:
        self.start = self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _scripted_settle(
    monkeypatch: pytest.MonkeyPatch,
    script: list[ChatError | dict[str, Any]],
    *,
    cost: float = 0.0,
    armed: float = 0.0,
) -> tuple[_Clock, list[SimpleNamespace]]:
    """`instance_client.settle` replaced by a script: an error is raised, a dict is the answer.

    The last entry repeats. Each try takes `cost` seconds. A try that would cross its deadline ends at it with
    CLI_INTERRUPTED, as the client does. `armed` is what the process alarm has left; 0 means none is armed.
    """
    clock = _Clock()
    calls: list[SimpleNamespace] = []

    def settle(
        instance: Any, attempt: UUID, result: DeliveryResult, *, deadline: float | None = None
    ) -> dict[str, Any]:
        calls.append(SimpleNamespace(at=clock.now, attempt=attempt, result=result, deadline=deadline))
        step = script[min(len(calls), len(script)) - 1]
        if deadline is not None and clock.now + cost >= deadline:
            clock.now = deadline
            raise ChatError("CLI_INTERRUPTED")
        clock.now += cost
        if isinstance(step, ChatError):
            raise step
        return step

    monkeypatch.setattr(instance_worker.instance_client, "settle", settle)
    monkeypatch.setattr(instance_worker, "monotonic", clock)
    monkeypatch.setattr(instance_worker, "sleep", clock.sleep, raising=False)  # the worker imports it for the retry
    monkeypatch.setattr(instance_worker.signal, "getitimer", lambda _which: (armed, 0.0))
    return clock, calls


def _deliver_settle(attempt: UUID) -> dict[str, Any]:
    frame = {"id": 1, "op": "settle", "attempt": str(attempt), "result": {"outcome": "handed", "reason": None}}
    return instance_worker._delivery(SimpleNamespace(), frame)


@pytest.mark.parametrize("code", SETTLE_NO_ANSWER)
def test_a_settle_with_no_answer_is_sent_again_with_the_same_attempt_and_result(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    attempt = uuid4()
    settled = {"attempt_id": str(attempt), "outcome": "handed", "reason": None}
    clock, calls = _scripted_settle(monkeypatch, [_no_answer(code), _no_answer(code), settled], cost=3.0)
    assert _deliver_settle(attempt) == settled
    result = DeliveryResult(outcome="handed", reason=None)
    assert [(call.attempt, call.result) for call in calls] == [(attempt, result)] * 3
    # One deadline for every try, inside the request's alarm; one short fixed pause between the tries.
    deadline = calls[0].deadline
    assert deadline is not None and clock.start < deadline < clock.start + instance_worker.REQUEST_SECONDS
    assert {call.deadline for call in calls} == {deadline}
    assert len(clock.sleeps) == 2 and len(set(clock.sleeps)) == 1 and 0 < clock.sleeps[0] <= 1


@pytest.mark.parametrize("code", SETTLE_NO_ANSWER)
def test_the_tries_of_a_settle_stop_at_the_deadline_and_the_last_error_propagates(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    # Every try fails at once, as a refused connection does.
    clock, calls = _scripted_settle(monkeypatch, [_no_answer(code)])
    with pytest.raises(ChatError) as caught:
        _deliver_settle(uuid4())
    assert caught.value.code == code
    assert len(calls) > 2
    deadline = calls[0].deadline
    assert deadline is not None and clock.start < deadline < clock.start + instance_worker.REQUEST_SECONDS
    assert all(call.at < deadline for call in calls)  # no try began once the deadline was spent
    assert clock.now <= deadline  # and the worker is done before its alarm


def test_a_settle_pause_that_oversleeps_the_deadline_starts_no_try_and_keeps_the_last_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The client would refuse a try begun after the deadline before sending it, with CLI_INTERRUPTED, which leaves as
    # REQUEST_UNCERTAIN; the worker instead reports the failure it saw last, here a connection that was refused.
    clock, calls = _scripted_settle(monkeypatch, [_no_answer("TRANSPORT_UNAVAILABLE")])

    def oversleep(seconds: float) -> None:
        clock.now += 100.0

    monkeypatch.setattr(instance_worker, "sleep", oversleep)
    with pytest.raises(ChatError) as caught:
        _deliver_settle(uuid4())
    assert caught.value.code == "TRANSPORT_UNAVAILABLE" and len(calls) == 1


@pytest.mark.parametrize("armed", [0.0, 7.0, 12.5])
def test_the_deadline_of_a_settle_follows_the_alarm_that_is_armed(
    monkeypatch: pytest.MonkeyPatch, armed: float,
) -> None:
    # `getitimer` reports what is left of the alarm armed for the request; 0 means none is armed, and the worker then
    # assumes a whole request. The tries end the margin before the alarm, wherever it stands.
    clock, calls = _scripted_settle(monkeypatch, [_no_answer("REQUEST_UNCERTAIN")], armed=armed)
    with pytest.raises(ChatError):
        _deliver_settle(uuid4())
    deadline = clock.start + (armed or instance_worker.REQUEST_SECONDS) - instance_worker.SETTLE_MARGIN_SECONDS
    assert {call.deadline for call in calls} == {deadline}
    assert len(calls) > 2 and all(call.at < deadline for call in calls) and clock.now <= deadline


def test_a_try_that_the_deadline_cut_short_leaves_as_request_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    # The client ends such a try with CLI_INTERRUPTED. The parent knows no such code, so it would fail where it rejoins
    # for REQUEST_UNCERTAIN, the code of a request that may have been sent.
    clock, calls = _scripted_settle(monkeypatch, [_no_answer("REQUEST_UNCERTAIN")], cost=100.0)
    with pytest.raises(ChatError) as caught:
        _deliver_settle(uuid4())
    assert caught.value.code == "REQUEST_UNCERTAIN"
    assert len(calls) == 1 and calls[0].deadline is not None and clock.now == calls[0].deadline


@pytest.mark.parametrize("sent_before", [0, 1, 2])
@pytest.mark.parametrize("code", ["DELIVERY_CLOSED", "NOT_FOUND"])
def test_a_definite_refusal_ends_the_tries_of_a_settle_and_is_answered_as_refused(
    monkeypatch: pytest.MonkeyPatch, code: str, sent_before: int,
) -> None:
    script = [_no_answer("REQUEST_UNCERTAIN")] * sent_before + [ChatError(code)]
    _clock, calls = _scripted_settle(monkeypatch, script, cost=3.0)
    assert _deliver_settle(uuid4()) == {"refused": code}
    assert len(calls) == sent_before + 1


@pytest.mark.parametrize("code", SETTLE_NO_ANSWER)
def test_a_complete_reply_that_cannot_be_accepted_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    # A redirect, a body that is not the service's or a 200 that names another attempt is an answer. The client still
    # gives it the code of a request that may have been sent, but does not mark it unanswered.
    _clock, calls = _scripted_settle(monkeypatch, [ChatError(code)])
    with pytest.raises(ChatError) as caught:
        _deliver_settle(uuid4())
    assert caught.value.code == code and len(calls) == 1


@pytest.mark.parametrize("unanswered", [False, True])
@pytest.mark.parametrize(
    "code",
    ["STALE_INSTANCE", "UNAUTHENTICATED", "INVALID_RESPONSE", "HTTP_REFUSED", "REDIRECT_REFUSED", "INVALID_REQUEST"],
)
def test_any_other_failure_of_a_settle_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, code: str, unanswered: bool,
) -> None:
    _clock, calls = _scripted_settle(monkeypatch, [ChatError(code, unanswered=unanswered)])
    with pytest.raises(ChatError) as caught:
        _deliver_settle(uuid4())
    assert caught.value.code == code and len(calls) == 1


def test_sigterm_during_a_settle_still_ends_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    # SIGTERM fails the request in flight as an unanswered REQUEST_UNCERTAIN, which is sent again. A stop is not an
    # outage.
    handlers: dict[int, Any] = {}
    settle = {"op": "settle", "attempt": str(uuid4()), "result": {"outcome": "handed", "reason": None}}
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, settle), (2, {"op": "status"})], [],
        failures={"result": [_sigterm(handlers, "REQUEST_UNCERTAIN", unanswered=True)]}, handlers=handlers,
    )
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "REQUEST_UNCERTAIN"}}
    assert len(frames) == 2  # no second try answered, and the second frame was never read
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == ["result", "end"]


def test_sigterm_during_a_settle_pause_ends_the_worker_without_another_try(monkeypatch: pytest.MonkeyPatch) -> None:
    # The handler raises, so the pause ends at once. The worker reports REQUEST_UNCERTAIN, as for any request a stop
    # interrupts, even though the last try failed with TRANSPORT_UNAVAILABLE.
    handlers: dict[int, Any] = {}
    paused: list[float] = []

    def pause(seconds: float) -> None:
        paused.append(seconds)
        handlers[15](15, None)

    monkeypatch.setattr(instance_worker, "sleep", pause)
    settle = {"op": "settle", "attempt": str(uuid4()), "result": {"outcome": "handed", "reason": None}}
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, settle), (2, {"op": "status"})], [],
        failures={"result": [ChatError("TRANSPORT_UNAVAILABLE", unanswered=True)]}, handlers=handlers,
    )
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "REQUEST_UNCERTAIN"}} and len(paused) == 1
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == ["result", "end"]


# #184: a claim that gets no answer is sent again once, with the same key and messages, inside the budget that its
# frame carries. The tests call `_delivery` on the same scripted clock as the settlement tests above.
CLAIM_KEY, CLAIM_MESSAGE, CLAIM_ATTEMPT = uuid4(), uuid4(), uuid4()
GRANT = {"dispatch": True, "attempt_id": str(CLAIM_ATTEMPT), "reservation_ms": 30_000.0, "messages": []}
COMMITTED = GRANT | {"dispatch": False}  # the ledger's answer to a repeat of a key that has its attempt
DEFERRED = DeliveryResult(outcome="deferred", reason="unknown")


def _scripted_claim(
    monkeypatch: pytest.MonkeyPatch,
    script: list[tuple[float, ChatError | dict[str, Any]]],
    settles: list[ChatError | dict[str, Any]] | None = None,
    *,
    armed: float = 0.0,
) -> tuple[_Clock, list[SimpleNamespace], list[SimpleNamespace]]:
    """`_scripted_settle`, and `instance_client.claim` replaced by a script of (seconds it takes, answer or error)."""
    clock, settled = _scripted_settle(monkeypatch, settles or [], armed=armed)
    claims: list[SimpleNamespace] = []

    def claim(
        _instance: Any, key: UUID, wanted: Any, bodies: bool = False, *, deadline: float | None = None, **_: Any,
    ) -> Any:
        cost, step = script[len(claims)]
        claims.append(SimpleNamespace(at=clock.now, sent=(key, wanted.messages, bodies), deadline=deadline))
        if deadline is not None and clock.now + cost >= deadline:
            clock.now = deadline
            raise ChatError("CLI_INTERRUPTED")
        clock.now += cost
        if isinstance(step, ChatError):
            raise step
        return step

    monkeypatch.setattr(instance_worker.instance_client, "claim", claim)
    return clock, claims, settled


def _deliver_claim(abandoned: Callable[[], bool] = lambda: False, **fields: Any) -> dict[str, Any]:
    frame = {"id": 1, "op": "claim", "key": str(CLAIM_KEY), "messages": [str(CLAIM_MESSAGE)], **fields}
    return instance_worker._delivery(SimpleNamespace(), frame, abandoned=abandoned)


@pytest.mark.parametrize("code", SETTLE_NO_ANSWER)
def test_a_claim_with_no_answer_is_sent_again_once_and_its_grant_is_an_ordinary_one(
    monkeypatch: pytest.MonkeyPatch, code: str,
) -> None:
    clock, claims, settled = _scripted_claim(monkeypatch, [(3.0, _no_answer(code)), (0.1, GRANT)])
    assert _deliver_claim(budget_ms=8000, bodies=True) == GRANT
    assert [claim.sent for claim in claims] == [(CLAIM_KEY, (CLAIM_MESSAGE,), True)] * 2
    # The repeat ends where the time kept back for a settlement begins.
    assert claims[1].deadline == clock.start + 8.0 - instance_worker.CLAIM_SETTLE_SECONDS
    assert settled == []


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_claim_that_committed_before_its_answer_was_lost_is_deferred_and_offered_again(
    process_api, credentials, send, join_frame, db, monkeypatch,
) -> None:
    # The real client and server. Only the first answer is lost, after the service committed the claim.
    instance = instance_worker._join(join_frame)
    instance_client.heartbeat(instance, Heartbeat(native_state="idle", stopped=False, plan_mode=False))
    message = send(
        process_api, credentials, "synthetic coordination", kind="question", recipients=[str(instance.session_id)],
    )
    offered = {"messages": [message["id"]]}
    assert instance_client.pending(instance) == offered
    real, answers = instance_client.claim, []

    def lose_the_first(*arguments: Any, **options: Any) -> dict[str, Any]:
        answers.append(real(*arguments, **options))
        if len(answers) == 1:
            raise _no_answer("REQUEST_UNCERTAIN")
        return answers[-1]

    monkeypatch.setattr(instance_client, "claim", lose_the_first)
    frame = {"id": 1, "op": "claim", "key": str(uuid4()), "budget_ms": 6000, **offered}
    assert instance_worker._delivery(instance, frame) == {"refused": "DELIVERY_BACKOFF"}
    assert [answer["dispatch"] for answer in answers] == [True, False]
    attempts = db.execute("SELECT id::text, outcome, reason FROM agent_chat.delivery_attempts").fetchall()
    assert attempts == [{"id": answers[0]["attempt_id"], "outcome": "deferred", "reason": "unknown"}]
    assert instance_client.pending(instance) == {"messages": []}
    time.sleep(BACKOFF_SECONDS[0] + 0.1)
    assert instance_client.pending(instance) == offered


@pytest.mark.parametrize(("budget", "cost"), [(0, 0.0), (4400, 0.0), (7400, 3.0)])
def test_a_claim_is_not_sent_again_without_time_for_the_repeat_and_a_settlement(
    monkeypatch: pytest.MonkeyPatch, budget: int, cost: float,
) -> None:
    _clock, claims, _settled = _scripted_claim(monkeypatch, [(cost, _no_answer("REQUEST_UNCERTAIN"))])
    with pytest.raises(ChatError, match="^REQUEST_UNCERTAIN$"):
        _deliver_claim(budget_ms=budget)
    assert len(claims) == 1


def test_a_claim_without_a_budget_is_sent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _clock, claims, _settled = _scripted_claim(monkeypatch, [(0.0, _no_answer("TRANSPORT_UNAVAILABLE"))])
    with pytest.raises(ChatError, match="^TRANSPORT_UNAVAILABLE$"):
        _deliver_claim()
    assert [claim.deadline for claim in claims] == [None]


@pytest.mark.parametrize("repeat", [(100.0, GRANT), (0.0, _no_answer("TRANSPORT_UNAVAILABLE"))])
def test_a_repeated_claim_with_no_answer_ends_as_request_uncertain_before_the_alarm(
    monkeypatch: pytest.MonkeyPatch, repeat: tuple[float, Any],
) -> None:
    # A budget longer than the request ends with the alarm that is armed, less the worker's margin.
    clock, claims, settled = _scripted_claim(
        monkeypatch, [(3.0, _no_answer("REQUEST_UNCERTAIN")), repeat], armed=12.0,
    )
    with pytest.raises(ChatError, match="^REQUEST_UNCERTAIN$"):
        _deliver_claim(budget_ms=3_600_000)
    end = clock.start + 12.0 - instance_worker.SETTLE_MARGIN_SECONDS
    assert claims[1].deadline == end - instance_worker.CLAIM_SETTLE_SECONDS
    assert len(claims) == 2 and settled == [] and clock.now < end


def test_the_settlement_of_a_repeated_claim_ends_with_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    clock, _claims, settled = _scripted_claim(
        monkeypatch, [(3.0, _no_answer("REQUEST_UNCERTAIN")), (0.1, COMMITTED)], [_no_answer("REQUEST_UNCERTAIN")],
    )
    with pytest.raises(ChatError, match="^REQUEST_UNCERTAIN$"):
        _deliver_claim(budget_ms=8000)
    assert {(call.attempt, call.result, call.deadline) for call in settled} == {
        (CLAIM_ATTEMPT, DEFERRED, clock.start + 8.0)
    }
    assert clock.now <= clock.start + 8.0


@pytest.mark.parametrize(
    ("repeat", "settles"),
    [(ChatError("DELIVERY_CLOSED"), []), (COMMITTED, [ChatError("DELIVERY_CLOSED")])],
    ids=["the repeat", "its settlement"],
)
def test_a_definite_refusal_after_a_claim_with_no_answer_is_the_answer(
    monkeypatch: pytest.MonkeyPatch, repeat: Any, settles: list[Any],
) -> None:
    _scripted_claim(monkeypatch, [(0.0, _no_answer("REQUEST_UNCERTAIN")), (0.0, repeat)], settles)
    assert _deliver_claim(budget_ms=6000) == {"refused": "DELIVERY_CLOSED"}


def test_a_claim_is_not_submitted_when_its_connection_left_too_little_time(
    process_api, join_frame, monkeypatch,
) -> None:
    instance = instance_worker._join(join_frame)
    submitted: list[Any] = []
    connect_ = http.client.HTTPConnection.connect
    monkeypatch.setattr(http.client.HTTPConnection, "connect", lambda self: (time.sleep(0.3), connect_(self))[1])
    monkeypatch.setattr(http.client.HTTPConnection, "request", lambda *arguments, **_: submitted.append(arguments))
    with pytest.raises(ChatError, match="^CLI_INTERRUPTED$"):
        instance_client.claim(
            instance, uuid4(), DeliveryClaim(messages=(uuid4(),)), deadline=time.monotonic() + 3.2, submit_seconds=3.0,
        )
    assert submitted == []


def test_a_claim_is_not_sent_again_for_a_parent_that_left(monkeypatch: pytest.MonkeyPatch) -> None:
    _clock, claims, _settled = _scripted_claim(monkeypatch, [(0.0, _no_answer("REQUEST_UNCERTAIN"))])
    with pytest.raises(ChatError, match="^REQUEST_UNCERTAIN$"):
        _deliver_claim(abandoned=lambda: True, budget_ms=20_000)
    assert len(claims) == 1


def test_the_grant_of_a_repeat_is_deferred_when_the_parent_left_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    script = [(0.0, _no_answer("REQUEST_UNCERTAIN")), (0.1, GRANT)]
    _clock, claims, settled = _scripted_claim(monkeypatch, script, [{}])
    assert _deliver_claim(abandoned=lambda: len(claims) == 2, budget_ms=20_000) == {"refused": "DELIVERY_BACKOFF"}
    assert [(call.attempt, call.result) for call in settled] == [(CLAIM_ATTEMPT, DEFERRED)]


def test_a_parent_has_left_once_its_end_of_the_pipe_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    read, write = os.pipe()
    with open(read, "rb") as ours:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=ours))
        assert not instance_worker._parent_left()
        os.close(write)
        assert instance_worker._parent_left()


def test_sigterm_during_a_claim_with_a_budget_still_ends_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Any] = {}
    claim = {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())], "budget_ms": 6000}
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, claim)], [],
        failures={"claim": [_sigterm(handlers, "REQUEST_UNCERTAIN", unanswered=True)]}, handlers=handlers,
    )
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "REQUEST_UNCERTAIN"}}
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == ["claim", "end"]


@pytest.mark.parametrize("budget", [None, True, "6000", 1.5, -1])
def test_a_claim_budget_that_is_not_a_whole_number_from_zero_is_an_invalid_request(
    monkeypatch: pytest.MonkeyPatch, budget: Any,
) -> None:
    _clock, claims, _settled = _scripted_claim(monkeypatch, [])
    with pytest.raises(ChatError, match="^INVALID_REQUEST$"):
        _deliver_claim(budget_ms=budget)
    assert claims == []


# Receipts are advisory: a receipt fault of any code is a soft refusal and never ends the worker. The instance's
# liveness is decided by heartbeat, pending and claim, which still fail closed.
RECEIPT_OPERATIONS = {
    "receipts": ({"op": "receipts"}, "feed"),
    "receipts_delivered": ({"op": "receipts_delivered", "receipts": [str(uuid4())]}, "delivered"),
}
RECEIPT_CODES = [
    "TRANSPORT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "REQUEST_UNCERTAIN",
    "INVALID_RESPONSE", "STALE_INSTANCE", "UNAUTHENTICATED", "HTTP_REFUSED", "SOME_UNKNOWN_CODE",
    "NOT_FOUND",  # the answer of a server that has no such route
]


def _receipt_row(state: str = "acked") -> dict[str, str]:
    return {
        "id": str(uuid4()), "message_id": str(uuid4()), "state": state, "recipient_session_id": str(uuid4()),
        "recipient_harness": "codex", "recipient_host": "host-a", "created_at": "2026-10-31T10:00:00+00:00",
    }


@pytest.mark.parametrize("code", RECEIPT_CODES)
@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_a_receipt_failure_of_any_code_is_a_soft_refusal_and_the_worker_keeps_serving(
    monkeypatch: pytest.MonkeyPatch, operation: str, code: str,
) -> None:
    frame, key = RECEIPT_OPERATIONS[operation]
    code_, frames, calls = _timed_worker(
        monkeypatch, [(1, frame), (2, frame), (3, {"op": "status"})], [],
        failures={key: [ChatError(code), None]},
    )
    assert code_ == 0
    assert frames[1] == {"id": 1, "result": {"refused": code}}
    assert "refused" not in frames[2]["result"]  # the next call is a real request, never a cached refusal
    assert set(frames[3]["result"]) == {"instance_id", "session_id"}  # the same worker still serves status
    assert [at for at, path in calls if path.endswith(key)] == [1, 2]
    assert _ends(calls) == 1 and calls[-1][1] == "/v1/instance/end"


@pytest.mark.parametrize("code", ["SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE", "INVALID_RESPONSE"])
@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_a_receipt_failure_streak_longer_than_the_lease_never_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch, operation: str, code: str,
) -> None:
    frame, key = RECEIPT_OPERATIONS[operation]
    times = [5, 5 + LEASE - 0.1, 5 + LEASE, 5 + 3 * LEASE]
    code_, frames, calls = _timed_worker(
        monkeypatch, [(at, frame) for at in times] + [(5 + 3 * LEASE, {"op": "status"})], [],
        failures={key: [ChatError(code)] * 4},
    )
    assert code_ == 0
    assert [frame_["result"] for frame_ in frames[1:5]] == [{"refused": code}] * 4
    assert set(frames[5]["result"]) == {"instance_id", "session_id"}
    assert [at for at, path in calls if path.endswith(key)] == times
    assert _ends(calls) == 1 and calls[-1][1] == "/v1/instance/end"


@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_sigterm_during_a_receipt_call_still_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    frame, key = RECEIPT_OPERATIONS[operation]
    handlers: dict[int, Any] = {}
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, frame), (2, {"op": "status"})], [],
        failures={key: [_sigterm(handlers)]}, handlers=handlers,
    )
    assert code == 1
    assert frames[-1]["error"]["code"] == "TRANSPORT_UNAVAILABLE"
    assert len(frames) == 2  # no soft refusal was written, and the second frame was never read
    assert calls[-1] == (1, "/v1/instance/end") and _ends(calls) == 1


# The server's `receipts/feed` route carries the session's mute flag and the worker's `receipts` answer passes it on,
# so a parent never needs the fatal `status` request to decide whether to show a receipt: one read, and one failure.
@pytest.mark.parametrize("muted", [False, True])
def test_a_receipts_answer_with_rows_carries_the_mute_flag_of_the_feed_and_reads_no_status(
    monkeypatch: pytest.MonkeyPatch, muted: bool,
) -> None:
    rows = [_receipt_row("handed"), _receipt_row()]
    code, frames, calls = _timed_worker(monkeypatch, [(1, {"op": "receipts"})], [], feed=rows, muted=muted)
    assert code == 0
    assert frames[1] == {"id": 1, "result": {"receipts": rows, "muted": muted}}
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == ["feed", "end"]


def test_an_empty_feed_carries_the_mute_flag_too(monkeypatch: pytest.MonkeyPatch) -> None:
    code, frames, calls = _timed_worker(monkeypatch, [(1, {"op": "receipts"})], [], feed=[], muted=True)
    assert code == 0 and frames[1] == {"id": 1, "result": {"receipts": [], "muted": True}}
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == ["feed", "end"]


@pytest.mark.parametrize("muted", [None, "yes", "false", 1, 0, [], {}])
def test_a_missing_or_non_boolean_mute_flag_refuses_the_receipts_answer(
    monkeypatch: pytest.MonkeyPatch, muted: Any,
) -> None:
    code, frames, _calls = _timed_worker(
        monkeypatch, [(1, {"op": "receipts"}), (2, {"op": "pending"})], [{"messages": []}],
        feed=[_receipt_row()], muted=muted,
    )
    assert code == 0
    assert frames[1] == {"id": 1, "result": {"refused": "INVALID_RESPONSE"}}
    assert frames[2] == {"id": 2, "result": {"messages": []}}


@pytest.mark.parametrize("operation", ["pending", "heartbeat"])
def test_sigterm_during_a_tolerated_outage_still_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    handlers: dict[int, Any] = {}
    interrupted = _sigterm(handlers, "TRANSPORT_UNAVAILABLE" if operation == "pending" else "REQUEST_UNCERTAIN")
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "pending"} if operation == "pending" else {"op": "heartbeat", "state": HEARTBEAT_STATE}),
         (2, {"op": "pending"})],
        [interrupted],
        failures={"heartbeat": [interrupted]},
        handlers=handlers,
    )
    assert code == 1
    assert frames[-1]["error"]["code"] in {"TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"}
    assert len(frames) == 2  # no soft refusal was written, and the second frame was never read
    assert calls[-1] == (1, "/v1/instance/end")
    assert _ends(calls) == 1


def test_the_same_outage_without_sigterm_is_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    # The control for the SIGTERM test: only the recorded signal differs.
    code, frames, _calls = _timed_worker(
        monkeypatch, [(1, {"op": "pending"})], [ChatError("TRANSPORT_UNAVAILABLE")], handlers={}
    )
    assert code == 0 and frames[1] == {"id": 1, "result": {"refused": "TRANSPORT_UNAVAILABLE"}}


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


def test_pending_with_bodies_keeps_the_empty_backoff_and_passes_the_sizing_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = str(uuid4())
    sized = {"messages": [message], "sizes": {message: 12}, "retry": False}
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(at, {"op": "pending", "bodies": True}) for at in [0, 1, 2, 3, 6]],
        [{"messages": []}, {"messages": []}, sized],
    )
    assert code == 0
    assert _pending_times(calls) == [0, 2, 6]  # the same 2 s then 4 s deadlines as a plain pending
    assert [frame["result"] for frame in frames[1:]] == [{"messages": []}] * 4 + [sized]
    assert frames[-1]["result"] == sized


def test_a_plain_pending_never_returns_the_sizing_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    message = str(uuid4())
    sized = {"messages": [message], "sizes": {message: 12}, "retry": True}
    code, frames, _calls = _timed_worker(monkeypatch, [(0, {"op": "pending"})], [sized])
    assert code == 0 and frames[1] == {"id": 1, "result": {"messages": [message]}}


@pytest.mark.parametrize("flag", ["yes", 1, 0, None, [], "true"])
def test_a_non_boolean_bodies_flag_is_an_invalid_request_before_any_call(
    monkeypatch: pytest.MonkeyPatch, flag: Any
) -> None:
    code, frames, calls = _timed_worker(monkeypatch, [(0, {"op": "pending", "bodies": flag})], [{"messages": []}])
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "INVALID_REQUEST"}}
    assert _pending_times(calls) == []
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(0, {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())], "bodies": flag})],
        [],
    )
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "INVALID_REQUEST"}}
    assert "/v1/instance/deliveries/claim" not in [path for _at, path in calls]


@pytest.mark.parametrize("operation", ["pending", "claim"])
def test_any_other_extra_key_is_still_refused_beside_bodies(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    frame: dict[str, Any] = {"op": operation, "bodies": True, "unexpected": True}
    if operation == "claim":
        frame |= {"key": str(uuid4()), "messages": [str(uuid4())]}
    code, frames, calls = _timed_worker(monkeypatch, [(0, frame)], [{"messages": []}])
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "INVALID_REQUEST"}}
    assert [path for _at, path in calls if "deliveries" in path] == []


def test_a_claim_with_bodies_returns_the_grant_clock_and_a_plain_claim_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = str(uuid4())
    claim = {"op": "claim", "key": str(uuid4()), "messages": [message]}
    code, frames, _calls = _timed_worker(monkeypatch, [(0, claim | {"bodies": True}), (1, claim)], [])
    assert code == 0
    assert frames[1]["result"]["admitted_at"] == "2026-10-19T00:00:00+00:00"
    assert "admitted_at" not in frames[2]["result"]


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


def test_receipt_ops_reach_http_inside_the_empty_pending_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    receipt = str(uuid4())
    code, frames, calls = _timed_worker(
        monkeypatch,
        [
            (0, {"op": "pending"}),
            (1, {"op": "receipts"}),
            (1, {"op": "receipts_delivered", "receipts": [receipt, receipt]}),
            (1, {"op": "pending"}),
        ],
        [{"messages": []}],
    )
    assert code == 0
    assert frames[2] == {"id": 2, "result": {"receipts": [], "muted": False}}
    assert frames[3] == {"id": 3, "result": {"delivered": [receipt]}}
    assert _pending_times(calls) == [0]  # the receipt ops neither reset nor consume the pending backoff
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == ["pending", "feed", "delivered", "end"]


@pytest.mark.parametrize(
    "frame",
    [
        {"op": "receipts", "unexpected": True},
        {"op": "receipts_delivered"},
        {"op": "receipts_delivered", "receipts": []},
        {"op": "receipts_delivered", "receipts": "not-a-list"},
        {"op": "receipts_delivered", "receipts": ["not-a-uuid"]},
        {"op": "receipts_delivered", "receipts": [str(uuid4()) for _ in range(51)]},
        {"op": "receipts_delivered", "receipts": [str(uuid4())], "unexpected": True},
    ],
)
def test_receipt_frames_are_whitelisted_before_any_call(
    monkeypatch: pytest.MonkeyPatch, frame: dict[str, Any]
) -> None:
    code, frames, calls = _timed_worker(monkeypatch, [(0, frame)], [])
    assert code == 1 and frames[-1] == {"id": 1, "error": {"code": "INVALID_REQUEST"}}
    assert [path for _at, path in calls if "receipts" in path] == []


# A receipts request holds the parent's one request slot, and a hook's delivery queues behind it. It has a deadline
# of its own, inside what a hook has left for its claim, and a request that runs out is a soft refusal like any
# receipts failure.
def test_the_receipts_deadline_leaves_a_hook_the_time_a_claim_needs() -> None:
    # A hook has 6 s of patience and a claim needs the last 2.5 s (PATIENCE_MS and CLAIM_MARGIN_MS in the Claude
    # Code and Codex packages), so a request that holds the slot for its whole deadline must still leave room for
    # the hook's own pending read.
    assert 0 < instance_worker.RECEIPT_SECONDS <= 6.0 - 2.5 - 1.0


def test_only_the_receipts_operations_carry_the_receipts_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    deadlines: list[float | None] = []
    real_client = instance_client._client

    def recording(instance: Any, deadline: float | None) -> Any:
        deadlines.append(deadline)
        return real_client(instance, deadline)

    monkeypatch.setattr(instance_client, "_client", recording)
    state = {"native_state": "idle", "stopped": False, "plan_mode": False}
    code, _frames, calls = _timed_worker(
        monkeypatch,
        [
            (1, {"op": "heartbeat", "state": state}),
            (2, {"op": "pending"}),
            (3, {"op": "receipts"}),
            (4, {"op": "receipts_delivered", "receipts": [str(uuid4())]}),
            (5, {"op": "status"}),
        ],
        [{"messages": []}],
        feed=[_receipt_row()],
        muted=False,
    )
    assert code == 0
    assert [path.rsplit("/", 1)[-1] for _at, path in calls] == [
        "heartbeat", "pending", "feed", "delivered", "status", "end",
    ]
    bound = instance_worker.RECEIPT_SECONDS
    # The feed carries the flag, so the `receipts` answer is one request with the deadline taken when it was read; the
    # mark has its own. Nothing else has one: the alarm bounds them.
    assert deadlines == [None, None, 3 + bound, 4 + bound, None, None]


class _ReceiptsServer(BaseHTTPRequestHandler):
    """The server's routes for the receipts requests, and for the status and end that follow them.

    A path in `stalled` answers its headers at once and then keeps the body back one byte at a time, each well
    inside the socket timeout and for much longer than the receipts deadline: only a deadline ends such a read.
    """

    stalled: frozenset[str] = frozenset()
    identity: dict[str, str] = {}

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib signature
        pass

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        posted = json.loads(self.rfile.read(length)) if length else {}
        if self.path in self.stalled:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "4096")
            self.end_headers()
            try:
                for _ in range(160):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        extra: dict[str, Any] = {}
        if self.path == "/v1/instance/receipts/feed":
            extra = {"receipts": [], "muted": False}
        elif self.path == "/v1/instance/receipts/feed/delivered":
            extra = {"delivered": posted["receipts"]}
        body = json.dumps({**self.identity, **extra}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer


@pytest.mark.parametrize("stalled", [False, True], ids=["prompt-server", "stalled-server"])
@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_a_stalled_receipts_request_is_refused_inside_its_deadline_and_the_worker_serves_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, operation: str, stalled: bool
) -> None:
    """A real socket and the real clock: the worker's own clock stub would make every deadline look long past."""
    frame, _key = RECEIPT_OPERATIONS[operation]
    path = "/v1/instance/receipts/feed" if operation == "receipts" else "/v1/instance/receipts/feed/delivered"
    instance = instance_client.JoinedInstance(
        InstanceSecret("stalled-native", uuid4(), "1" * 64, "http://127.0.0.1:1"),
        uuid4(), uuid4(), uuid4(), "synthetic-host", "pi",
    )
    _ReceiptsServer.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    _ReceiptsServer.stalled = frozenset({path}) if stalled else frozenset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ReceiptsServer)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        # The addresses a join resolved, as every real worker request has them: no lookup, no resolver child.
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("stalled-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        frames = iter(
            [{"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"}]
            + [{"id": 1, **frame}, {"id": 2, "op": "status"}]
        )
        read_at: list[float] = []
        wrote_at: list[float] = []
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            read_at.append(time.monotonic())
            item = next(frames, None)
            return b"" if item is None else (json.dumps(item) + "\n").encode()

        class Stdout:
            def write(self, view: memoryview) -> int:
                wrote_at.append(time.monotonic())
                return output.write(view)

        monkeypatch.setattr(instance_worker, "RECEIPT_SECONDS", 0.3)
        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=Stdout())),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=14, SIGTERM=15, ITIMER_REAL=0, signal=lambda *_args: None,
                            setitimer=lambda *_args: None),
        )
        code = instance_worker.main()
    finally:
        server.shutdown()
        server.server_close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert code == 0
    if stalled:
        assert replies[1]["result"] == {"refused": "CLI_INTERRUPTED"}
        # The stall lasts 8 s. The deadline, not the end of the stall, answered; the slack is for a loaded host.
        assert wrote_at[1] - read_at[1] < 4.0
    else:
        # The control: a server that answers gets its real answer, so the refusal above is the deadline and not a clock
        # or a connection that always fails.
        expected = {"receipts": []} if operation == "receipts" else {"delivered": frame["receipts"]}
        assert {key: value for key, value in replies[1]["result"].items() if key in expected} == expected
        assert "refused" not in replies[1]["result"]
    # The next request is served by the same worker.
    assert replies[2]["result"] == _ReceiptsServer.identity


class _FeedServer(_ReceiptsServer):
    """The receipts server with a feed that has rows, recording each path that reaches it.

    Its `status` answers the opposite flag to the feed's, so a flag that came from there would show in the reply.
    """

    paths: list[str] = []
    rows: list[dict[str, str]] = []
    muted = False

    def _answer(self) -> None:
        type(self).paths.append(self.path)
        extra: dict[str, Any] = {}
        if self.path == "/v1/instance/receipts/feed":
            extra = {"receipts": type(self).rows, "muted": type(self).muted}
        elif self.path == "/v1/instance/status":
            extra = {"muted": not type(self).muted}
        body = json.dumps({**self.identity, **extra}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer


# The two routes a server of a release before the feed lacks: the read of the feed, and the mark that goes with it.
FEED_ROUTES = ("/v1/instance/receipts/feed", "/v1/instance/receipts/feed/delivered")


class _NoFeedServer(_FeedServer):
    """A server of a release before the feed: it has neither `receipts/feed` route, and its router answers NOT_FOUND.

    Its other routes answer as `_FeedServer` does, the released receipts and mark routes included, so a request that
    fell back to one of them would show in `paths`.
    """

    def _refuse(self, status: int, code: str) -> None:
        """Answer the request with an error body and no row, after the request body is read, and record its path."""
        type(self).paths.append(self.path)
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"error": {"code": code}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _answer(self) -> None:
        if self.path not in FEED_ROUTES:
            return super()._answer()
        self._refuse(404, "NOT_FOUND")

    do_GET = do_POST = _answer


def _serve_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, handler: type[_ReceiptsServer], frames: list[dict[str, Any]]
) -> tuple[int, list[dict[str, Any]]]:
    """Run the worker on a real socket to `handler`, with `frames` on its stdin; return its exit code and replies."""
    instance = instance_client.JoinedInstance(
        InstanceSecret("http-native", uuid4(), "1" * 64, "http://127.0.0.1:1"),
        uuid4(), uuid4(), uuid4(), "synthetic-host", "pi",
    )
    handler.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("http-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        lines = iter(
            [{"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"}]
            + [{"id": index, **frame} for index, frame in enumerate(frames, 1)]
        )
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            item = next(lines, None)
            return b"" if item is None else (json.dumps(item) + "\n").encode()

        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=output)),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=14, SIGTERM=15, ITIMER_REAL=0, signal=lambda *_args: None,
                            setitimer=lambda *_args: None),
        )
        code = instance_worker.main()
    finally:
        server.shutdown()
        server.server_close()
    return code, [json.loads(line) for line in output.getvalue().splitlines()]


@pytest.mark.parametrize("muted", [False, True])
def test_a_receipts_request_with_rows_is_one_request_and_takes_its_flag_from_the_feed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, muted: bool
) -> None:
    """A real socket and the real client: the feed has rows, and the worker reads no `status` to learn the flag.

    `status` takes the shared event clock on the server, so a stall there delays the settles of other sessions. The
    feed carries the session's flag, and the receipts request is that one GET.
    """
    rows = [_receipt_row("handed"), _receipt_row()]
    _FeedServer.paths, _FeedServer.rows, _FeedServer.muted = [], rows, muted
    code, replies = _serve_worker(monkeypatch, tmp_path, _FeedServer, [{"op": "receipts"}])
    assert code == 0
    # The flag is the feed's: `status` would have answered the opposite one.
    assert replies[1] == {"id": 1, "result": {"receipts": rows, "muted": muted}}
    # One request for the receipts operation; the end after it is the worker's own, at the end of its input.
    assert _FeedServer.paths == ["/v1/instance/receipts/feed", "/v1/instance/end"]


def test_a_server_without_the_feed_route_is_refused_once_per_request_and_asked_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A real socket and the real client: a server of a release before the feed answers 404 NOT_FOUND to both routes.

    The `receipts`, `delivered` and `status` routes of such a server take the shared event clock, so the worker asks
    it for none of them: the read goes to the feed and the mark to `feed/delivered`, and neither falls back. NOT_FOUND
    is a soft refusal like any other. The worker answers `refused`, serves the next request, and asks again: no latch
    stops it.
    """
    _NoFeedServer.paths = []
    frames = [{"op": "receipts"}, {"op": "receipts"}, RECEIPT_OPERATIONS["receipts_delivered"][0]]
    code, replies = _serve_worker(monkeypatch, tmp_path, _NoFeedServer, frames)
    assert code == 0
    refused = {"refused": "NOT_FOUND"}
    assert replies[1:] == [{"id": 1, "result": refused}, {"id": 2, "result": refused}, {"id": 3, "result": refused}]
    # One request for each frame: the reads to the feed and the mark to the mark that goes with it, none to the
    # released `receipts` route, to `status` or to the released `delivered`. The end after them is the worker's own,
    # at the end of its input.
    assert _NoFeedServer.paths == (
        ["/v1/instance/receipts/feed"] * 2 + ["/v1/instance/receipts/feed/delivered", "/v1/instance/end"]
    )


class _RolledBackServer(_NoFeedServer):
    """A server that is rolled back to a release before the feed, between a mark that fails and its retry.

    Until then its feed answers rows and its mark answers a bare 503, as a server does that has lost its database. Then
    it is the server of `_NoFeedServer`, which has neither feed route and takes the clock in its released ones.
    """

    rolled_back = False

    def _answer(self) -> None:
        if type(self).rolled_back:
            return _NoFeedServer._answer(self)
        if self.path == "/v1/instance/receipts/feed/delivered":
            type(self).rolled_back = True
            return self._refuse(503, "DATABASE_UNAVAILABLE")
        return _FeedServer._answer(self)

    do_GET = do_POST = _answer


def test_a_mark_kept_across_a_rollback_of_the_server_reaches_no_route_that_takes_the_clock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """A real socket and the real client: the package keeps the confirmed ids after a refused mark, and retries them.

    The feed read gives rows and the first mark is refused. The server is then rolled back to a release before the
    feed, and the retry has no new feed read before it. It posts to `feed/delivered`, which that server lacks, and gets
    NOT_FOUND from the router. The released `delivered` route of that server takes the event clock, and no request of
    the worker reaches it, nor the released `receipts` route.
    """
    rows = [_receipt_row("handed"), _receipt_row()]
    mark = {"op": "receipts_delivered", "receipts": [row["id"] for row in rows]}
    _RolledBackServer.paths, _RolledBackServer.rows, _RolledBackServer.muted = [], rows, False
    _RolledBackServer.rolled_back = False
    code, replies = _serve_worker(monkeypatch, tmp_path, _RolledBackServer, [{"op": "receipts"}, mark, mark])
    assert code == 0
    assert [reply["result"] for reply in replies[1:]] == [
        {"receipts": rows, "muted": False},
        {"refused": "REQUEST_UNCERTAIN"},  # the 503 of a POST: whether the mark landed is not known
        {"refused": "NOT_FOUND"},  # the retry, after the rollback
    ]
    # The mark route twice and nothing else: the worker never asks the released `delivered` or `receipts` route. The
    # end after them is the worker's own, at the end of its input.
    assert _RolledBackServer.paths == [
        "/v1/instance/receipts/feed",
        "/v1/instance/receipts/feed/delivered",
        "/v1/instance/receipts/feed/delivered",
        "/v1/instance/end",
    ]


# The receipts cancel. A parent with a delivery, a heartbeat or a state report to send ends a receipts request that
# holds the worker's one slot by signalling SIGUSR1; the request answers `refused` and the worker serves on. The signal
# can land at any point of the worker's life, and it must never end the worker or leave a request without exactly one
# frame. The windows are held open here, not raced: the handler is called at the named point, as the interpreter would
# call it, and the real-signal tests send a real signal once the request is known to be in the server's hands.
CANCEL = instance_worker.CANCEL_SIGNAL
MESSAGE = str(uuid4())
CANCELLED = {"refused": "CLI_INTERRUPTED"}


def _signal_cancel(handlers: dict[int, Any]) -> Any:
    """A request that the cancel signal reaches: the handler raises out of it, as it does out of a socket read."""

    def cancel() -> None:
        handlers[CANCEL](CANCEL, None)

    return cancel


def _client_cancelled(handlers: dict[int, Any], code: str = "TRANSPORT_UNAVAILABLE") -> Any:
    """A request that fails the way the HTTP client does when the cancel signal interrupts it."""

    def interrupted() -> ChatError:
        with pytest.raises(instance_worker._ReceiptsCancelled):
            handlers[CANCEL](CANCEL, None)
        return ChatError(code)

    return interrupted


def _assert_one_frame_each(frames: list[dict[str, Any]], requests: int) -> None:
    """The join reply, then one frame per request in order, each an answer or an error and never both."""
    assert [frame["id"] for frame in frames] == list(range(requests + 1))
    assert all(("result" in frame) != ("error" in frame) for frame in frames)


def _paths(calls: list[tuple[float, str]]) -> list[str]:
    return [path.rsplit("/", 1)[-1] for _at, path in calls]


def test_the_join_reply_names_the_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    code, frames, _calls = _timed_worker(monkeypatch, [], [])
    assert code == 0
    assert frames[0]["result"]["capabilities"] == ["receipts-cancel", "claim-budget"]
    assert CANCEL == signal.SIGUSR1  # the signal the packages send by name


@pytest.mark.parametrize("where", ["raw", "converted by the client"])
@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_a_cancel_inside_a_receipts_request_refuses_it_and_the_worker_serves_on(
    monkeypatch: pytest.MonkeyPatch, operation: str, where: str
) -> None:
    frame, key = RECEIPT_OPERATIONS[operation]
    handlers: dict[int, Any] = {}
    cancel = _signal_cancel(handlers) if where == "raw" else _client_cancelled(handlers, "REQUEST_UNCERTAIN")
    expected = {"receipts": [], "muted": False} if operation == "receipts" else {"delivered": frame["receipts"]}
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, frame), (2, {"op": "pending"}), (3, frame)], [{"messages": [MESSAGE]}],
        failures={key: [cancel]}, handlers=handlers,
    )
    assert code == 0
    _assert_one_frame_each(frames, 3)
    assert frames[1]["result"] == CANCELLED  # one code, whichever way the client reported the interrupted request
    assert frames[2]["result"] == {"messages": [MESSAGE]}  # the next pending is served
    assert frames[3]["result"] == expected  # and the receipts request after it is not refused
    assert _paths(calls) == [key, "pending", key, "end"]


def test_a_cancel_after_the_answer_is_computed_and_before_the_request_returns_refuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers: dict[int, Any] = {}
    real = instance_client.receipts

    def answered_then_cancelled(instance: Any, *, deadline: float) -> dict[str, Any]:
        answer = real(instance, deadline=deadline)
        handlers[CANCEL](CANCEL, None)  # the request is still open: this raises out of it
        return answer

    monkeypatch.setattr(instance_client, "receipts", answered_then_cancelled)
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, {"op": "receipts"}), (2, {"op": "pending"})], [{"messages": [MESSAGE]}], handlers=handlers
    )
    assert code == 0
    _assert_one_frame_each(frames, 2)
    assert frames[1]["result"] == CANCELLED
    assert frames[2]["result"] == {"messages": [MESSAGE]}
    assert _paths(calls) == ["feed", "pending", "end"]


def test_a_cancel_after_the_request_closed_and_before_its_frame_is_written_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers: dict[int, Any] = {}
    real_write = instance_worker._write

    def write(frame: dict[str, Any], credentials: tuple[str, ...]) -> None:
        if frame.get("id") == 1 and "result" in frame:
            handlers[CANCEL](CANCEL, None)  # no request is open: it is remembered, not raised
        real_write(frame, credentials)

    monkeypatch.setattr(instance_worker, "_write", write)
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "receipts"}), (2, {"op": "pending"}), (3, {"op": "receipts"})],
        [{"messages": [MESSAGE]}],
        handlers=handlers,
    )
    assert code == 0
    _assert_one_frame_each(frames, 3)
    assert frames[1]["result"] == {"receipts": [], "muted": False}  # the answer that was computed goes out whole
    assert frames[2]["result"] == {"messages": [MESSAGE]}
    # The signal was for the request that had ended. The pending after it cleared it, so the next receipts request
    # asks the server.
    assert frames[3]["result"] == {"receipts": [], "muted": False}
    assert _paths(calls) == ["feed", "pending", "feed", "end"]


def test_a_cancel_while_the_frame_is_being_written_never_tears_it(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Any] = {}
    real_write = instance_worker._write
    written: list[int] = []

    def write(frame: dict[str, Any], credentials: tuple[str, ...]) -> None:
        if not (frame.get("id") == 1 and "result" in frame):
            return real_write(frame, credentials)
        target = instance_worker.sys.stdout.buffer

        class OneByteAtATime:
            def write(self, view: memoryview) -> int:
                taken = target.write(bytes(view[:1]))
                written.append(taken)
                if len(written) == 1:
                    handlers[CANCEL](CANCEL, None)  # lands after the first byte of the frame is out
                return taken

        original = instance_worker.sys
        torn = SimpleNamespace(stdin=original.stdin, stdout=SimpleNamespace(buffer=OneByteAtATime()))
        setattr(instance_worker, "sys", torn)
        try:
            real_write(frame, credentials)
        finally:
            setattr(instance_worker, "sys", original)

    monkeypatch.setattr(instance_worker, "_write", write)
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, {"op": "receipts"}), (2, {"op": "pending"})], [{"messages": [MESSAGE]}], handlers=handlers
    )
    assert code == 0
    assert len(written) > 1  # the frame really went out a byte at a time, and the signal landed inside it
    _assert_one_frame_each(frames, 2)
    assert frames[1]["result"] == {"receipts": [], "muted": False}
    assert frames[2]["result"] == {"messages": [MESSAGE]}
    assert _paths(calls) == ["feed", "pending", "end"]


@pytest.mark.parametrize("between", ["a frame written", "a frame read"])
def test_a_cancel_that_comes_before_a_receipts_request_refuses_it_without_asking(
    monkeypatch: pytest.MonkeyPatch, between: str
) -> None:
    handlers: dict[int, Any] = {}
    if between == "a frame written":
        real_write = instance_worker._write

        def write(frame: dict[str, Any], credentials: tuple[str, ...]) -> None:
            real_write(frame, credentials)
            if frame.get("id") == 1:
                handlers[CANCEL](CANCEL, None)  # the worker is idle, waiting for its next request

        monkeypatch.setattr(instance_worker, "_write", write)
    else:
        real_read = instance_worker._read

        def read(expected: int) -> dict[str, Any] | None:
            request = real_read(expected)
            if request is not None and request["id"] == 2:
                handlers[CANCEL](CANCEL, None)  # the first receipts request: read, and not yet begun
            return request

        monkeypatch.setattr(instance_worker, "_read", read)
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "heartbeat", "state": HEARTBEAT_STATE}), (2, {"op": "receipts"}), (3, {"op": "receipts"}),
         (4, {"op": "pending"})],
        [{"messages": [MESSAGE]}], handlers=handlers,
    )
    assert code == 0
    _assert_one_frame_each(frames, 4)
    assert frames[2]["result"] == CANCELLED  # refused at once, and the server was not asked
    # The signal was answered once: the next request is asked.
    assert frames[3]["result"] == {"receipts": [], "muted": False}
    assert frames[4]["result"] == {"messages": [MESSAGE]}
    assert _paths(calls) == ["heartbeat", "feed", "pending", "end"]


def test_a_cancel_that_comes_before_another_kind_of_request_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Any] = {}
    real_write = instance_worker._write

    def write(frame: dict[str, Any], credentials: tuple[str, ...]) -> None:
        real_write(frame, credentials)
        if frame.get("id") == 1:
            handlers[CANCEL](CANCEL, None)

    monkeypatch.setattr(instance_worker, "_write", write)
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "heartbeat", "state": HEARTBEAT_STATE}), (2, {"op": "status"}), (3, {"op": "receipts"})],
        [], handlers=handlers,
    )
    assert code == 0
    _assert_one_frame_each(frames, 3)
    # Not cancelled: the status request in between took the signal.
    assert frames[3]["result"] == {"receipts": [], "muted": False}
    assert _paths(calls) == ["heartbeat", "status", "feed", "end"]


@pytest.mark.parametrize("first", ["refused", "answered"])
@pytest.mark.parametrize("when", ["before its frame is written", "after its frame is written"])
def test_a_late_cancel_for_an_answered_receipts_request_never_reaches_the_next_one(
    monkeypatch: pytest.MonkeyPatch, when: str, first: str
) -> None:
    """The signal lands once the mark has its answer, and the next request is a retry of the same mark.

    The parent signalled for the mark that has just been answered. That signal must not refuse the retry that follows,
    which the server has never seen: the retry is sent, and answered.
    """
    handlers: dict[int, Any] = {}
    frame, key = RECEIPT_OPERATIONS["receipts_delivered"]
    real_write = instance_worker._write

    def write(reply: dict[str, Any], credentials: tuple[str, ...]) -> None:
        if when == "before its frame is written" and reply.get("id") == 1:
            handlers[CANCEL](CANCEL, None)
        real_write(reply, credentials)
        if when == "after its frame is written" and reply.get("id") == 1:
            handlers[CANCEL](CANCEL, None)  # the worker is idle, waiting for its next request

    monkeypatch.setattr(instance_worker, "_write", write)
    code, frames, calls = _timed_worker(
        monkeypatch, [(1, frame), (2, frame)], [],
        failures={key: [ChatError("SERVICE_UNAVAILABLE") if first == "refused" else None]}, handlers=handlers,
    )
    assert code == 0
    _assert_one_frame_each(frames, 2)
    answered = {"delivered": frame["receipts"]}
    assert frames[1]["result"] == ({"refused": "SERVICE_UNAVAILABLE"} if first == "refused" else answered)
    assert frames[2]["result"] == answered  # the retry was asked, not refused by the signal
    assert _paths(calls) == [key, key, "end"]


def test_a_second_cancel_after_the_first_interrupted_the_request_is_remembered_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handlers: dict[int, Any] = {}

    def twice() -> None:
        with pytest.raises(instance_worker._ReceiptsCancelled):
            handlers[CANCEL](CANCEL, None)
        # The first signal ended the interrupt window itself, before it raised: a second one, while the first is being
        # answered, finds nothing open. This call would raise out of the request if the window were still open.
        handlers[CANCEL](CANCEL, None)

    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "receipts"}), (2, {"op": "pending"}), (3, {"op": "receipts"})],
        [{"messages": [MESSAGE]}],
        failures={"feed": [twice]}, handlers=handlers,
    )
    assert code == 0
    _assert_one_frame_each(frames, 3)
    assert frames[1]["result"] == {"receipts": [], "muted": False}  # nothing escaped the request
    assert frames[2]["result"] == {"messages": [MESSAGE]}
    # And the second signal did not reach the request after the pending.
    assert frames[3]["result"] == {"receipts": [], "muted": False}


def test_the_cancel_signal_never_ends_a_worker_outside_a_receipts_request(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Any] = {}
    code, frames, calls = _timed_worker(
        monkeypatch,
        [(1, {"op": "heartbeat", "state": HEARTBEAT_STATE}), (3, {"op": "pending"}), (4, {"op": "status"})],
        [{"messages": [MESSAGE]}],
        failures={name: [_signal_cancel(handlers)] for name in ("heartbeat", "pending", "status")},
        handlers=handlers,
    )
    assert code == 0  # three requests, each with the signal landing inside it: none of them is interrupted
    _assert_one_frame_each(frames, 3)
    assert frames[2]["result"] == {"messages": [MESSAGE]}
    assert _paths(calls) == ["heartbeat", "pending", "status", "end"]


# What the cancel must not touch: SIGTERM and the alarm still end the worker, in a receipts request as anywhere else.
@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
@pytest.mark.parametrize("where", ["raw", "converted by the client"])
def test_sigterm_during_a_receipts_request_still_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch, operation: str, where: str
) -> None:
    frame, key = RECEIPT_OPERATIONS[operation]
    handlers: dict[int, Any] = {}
    if where == "converted by the client":
        stop = _sigterm(handlers, "TRANSPORT_UNAVAILABLE")
    else:
        def stop() -> None:
            handlers[15](15, None)

    code, frames, calls = _timed_worker(
        monkeypatch, [(1, frame), (2, {"op": "pending"})], [{"messages": [MESSAGE]}],
        failures={key: [stop]}, handlers=handlers,
    )
    assert code == 1
    assert len(frames) == 2 and frames[1]["error"]["code"] in {"TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"}
    assert _paths(calls) == [key, "end"]  # the second frame was never read, and the instance was ended


@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_the_alarm_during_a_receipts_request_is_not_taken_for_a_cancel(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    frame, key = RECEIPT_OPERATIONS[operation]
    handlers: dict[int, Any] = {}

    def alarm() -> None:
        handlers[14](14, None)  # the 20 s alarm, outside any conversion by the client

    code, frames, calls = _timed_worker(
        monkeypatch, [(1, frame), (2, {"op": "pending"})], [{"messages": [MESSAGE]}],
        failures={key: [alarm]}, handlers=handlers,
    )
    assert code == 1
    assert len(frames) == 2 and frames[1] == {"id": 1, "error": {"code": "REQUEST_UNCERTAIN"}}
    assert _paths(calls) == [key, "end"]


def test_sigterm_that_comes_with_a_cancel_still_ends_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers: dict[int, Any] = {}

    def both() -> None:
        with pytest.raises(TimeoutError):
            handlers[15](15, None)
        handlers[CANCEL](CANCEL, None)  # the cancel raises while the stop is recorded: the stop wins

    code, frames, calls = _timed_worker(
        monkeypatch, [(1, {"op": "receipts"}), (2, {"op": "pending"})], [{"messages": [MESSAGE]}],
        failures={"feed": [both]}, handlers=handlers,
    )
    assert code == 1
    assert len(frames) == 2 and frames[1]["error"]["code"] == "REQUEST_UNCERTAIN"
    assert _paths(calls) == ["feed", "end"]


class _HeldServer(_ReceiptsServer):
    """The receipts server, told when a request has reached it, so that a signal is sent only after that."""

    reached = threading.Event()

    def _answer(self) -> None:
        type(self).reached.set()
        super()._answer()

    do_GET = do_POST = _answer


@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_a_real_cancel_signal_ends_a_held_receipts_request_at_once_and_the_worker_serves_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, operation: str
) -> None:
    """A real socket, the real client, the real clock and a real signal sent once the server holds the request."""
    frame, _key = RECEIPT_OPERATIONS[operation]
    path = "/v1/instance/receipts/feed" if operation == "receipts" else "/v1/instance/receipts/feed/delivered"
    instance = instance_client.JoinedInstance(
        InstanceSecret("held-native", uuid4(), "1" * 64, "http://127.0.0.1:1"), uuid4(), uuid4(), uuid4(),
        "synthetic-host", "pi",
    )
    _HeldServer.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    _HeldServer.stalled = frozenset({path})  # its answer drips for 8 s
    _HeldServer.reached = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HeldServer)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    installed: list[Any] = []
    try:
        port = server.server_address[1]
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("held-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        frames = iter(
            [{"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"}]
            + [{"id": 1, **frame}, {"id": 2, "op": "status"}]
        )
        read_at: list[float] = []
        wrote_at: list[float] = []
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            read_at.append(time.monotonic())
            item = next(frames, None)
            return b"" if item is None else (json.dumps(item) + "\n").encode()

        class Stdout:
            def write(self, view: memoryview) -> int:
                wrote_at.append(time.monotonic())
                return output.write(view)

        def install(number: int, handler: Any) -> None:
            if number == CANCEL:  # the real handler for the real signal; the alarm and SIGTERM stay off
                installed.append(signal.signal(number, handler))

        def send_when_held() -> None:
            assert _HeldServer.reached.wait(10)
            os.kill(os.getpid(), CANCEL)

        sender = threading.Thread(target=send_when_held, daemon=True)
        monkeypatch.setattr(instance_worker, "RECEIPT_SECONDS", 30.0)  # the deadline cannot be what ends the request
        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=Stdout())),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=14, SIGTERM=15, ITIMER_REAL=0, signal=install, setitimer=lambda *_args: None),
        )
        sender.start()
        code = instance_worker.main()
        sender.join(10)
    finally:
        for previous in installed:
            signal.signal(CANCEL, previous)
        server.shutdown()
        server.server_close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert code == 0
    assert replies[1]["result"] == CANCELLED
    assert wrote_at[1] - read_at[1] < 4.0  # the signal ended it; the server held it for 8 s and the deadline was 30 s
    assert replies[2]["result"] == _HeldServer.identity  # the same worker answers the next request


@pytest.mark.parametrize("operation", sorted(RECEIPT_OPERATIONS))
def test_a_real_alarm_during_a_held_receipts_request_still_ends_the_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, operation: str
) -> None:
    """A real socket, the real client and a real SIGALRM: the client turns the alarm's interrupt into a ChatError.

    The receipts deadline is long and the server holds the answer for 8 s, so only the alarm can end the request. A
    receipts request that took the converted alarm for an ordinary failure would answer `refused` and serve on.
    """
    frame, _key = RECEIPT_OPERATIONS[operation]
    path = "/v1/instance/receipts/feed" if operation == "receipts" else "/v1/instance/receipts/feed/delivered"
    instance = instance_client.JoinedInstance(
        InstanceSecret("alarmed-native", uuid4(), "1" * 64, "http://127.0.0.1:1"), uuid4(), uuid4(), uuid4(),
        "synthetic-host", "pi",
    )
    _HeldServer.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    _HeldServer.stalled = frozenset({path})  # its answer drips for 8 s
    _HeldServer.reached = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HeldServer)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    previous = signal.getsignal(signal.SIGALRM)
    try:
        port = server.server_address[1]
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("alarmed-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        frames = iter(
            [{"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"}]
            + [{"id": 1, **frame}, {"id": 2, "op": "status"}]
        )
        read_at: list[float] = []
        wrote_at: list[float] = []
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            read_at.append(time.monotonic())
            item = next(frames, None)
            return b"" if item is None else (json.dumps(item) + "\n").encode()

        class Stdout:
            def write(self, view: memoryview) -> int:
                wrote_at.append(time.monotonic())
                return output.write(view)

        def install(number: int, handler: Any) -> None:
            if number == signal.SIGALRM:  # the real alarm handler on the real timer; SIGTERM and the cancel stay off
                signal.signal(number, handler)

        monkeypatch.setattr(instance_worker, "RECEIPT_SECONDS", 30.0)  # the receipts deadline cannot end the request
        monkeypatch.setattr(instance_worker, "REQUEST_SECONDS", 0.5)
        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=Stdout())),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=signal.SIGALRM, SIGTERM=signal.SIGTERM, ITIMER_REAL=signal.ITIMER_REAL,
                            signal=install, setitimer=signal.setitimer),
        )
        code = instance_worker.main()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        server.shutdown()
        server.server_close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert _HeldServer.reached.is_set()  # the request was in the server's hands when the alarm fired
    assert code == 1
    assert len(replies) == 2
    assert replies[1]["id"] == 1 and replies[1]["error"]["code"] in {"TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN"}
    assert len(read_at) == 2  # the join and the receipts request: the status after it was never read
    assert wrote_at[1] - read_at[1] < 4.0  # the alarm ended it, not the end of the 8 s answer


class _CountingServer(_ReceiptsServer):
    """The receipts server, recording each path that reaches it."""

    paths: list[str] = []

    def _answer(self) -> None:
        type(self).paths.append(self.path)
        super()._answer()

    do_GET = do_POST = _answer


@pytest.mark.parametrize(
    ("name", "number", "code", "refusal"),
    [
        ("cancel", CANCEL, 0, CANCELLED),
        ("sigterm", signal.SIGTERM, 1, None),
        ("alarm", signal.SIGALRM, 1, None),
    ],
)
def test_a_signal_that_lands_while_the_client_starts_its_timer_waits_and_acts_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, name: str, number: int, code: int, refusal: dict[str, str] | None
) -> None:
    """A real socket, the real client and a real signal that is sent while the request's timer thread starts.

    The three handlers raise, and an exception inside `Thread.start` is not safe, so each is asked to wait there
    (`client.defer_signal`) and the client runs it again once the timer is running. The reply cannot show that: the
    cancel answers `refused` and the other two end the worker with or without the wait. What shows it is where the
    handler ran: the first call, inside the start, returns and changes nothing; the second, after it, raises.
    """
    instance = instance_client.JoinedInstance(
        InstanceSecret("deferred-native", uuid4(), "1" * 64, "http://127.0.0.1:1"), uuid4(), uuid4(), uuid4(),
        "synthetic-host", "pi",
    )
    _CountingServer.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    _CountingServer.stalled = frozenset()
    _CountingServer.paths = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CountingServer)
    server.daemon_threads = True
    # The server's threads are where the kernel takes the signal: the main thread blocks it while the timer starts.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    installed: list[tuple[int, Any]] = []
    timers: list[threading.Timer] = []
    # Each call of the handler, in order: was it inside the timer's start, and did it raise? Plain lists, as in the
    # retry test below: the handler runs on the main thread.
    calls: list[tuple[bool, bool]] = []
    phase = {"in_start": False, "sent": False}

    class SignallingTimer(threading.Timer):
        def start(self) -> None:
            timers.append(self)
            if phase["sent"]:  # only the first request's timer; the request after it is a plain one
                return super().start()
            phase["sent"] = phase["in_start"] = True
            try:
                os.kill(os.getpid(), number)
                # `kill` returns before another thread has taken the signal, and the interpreter runs the handler on
                # this thread between two statements. Wait for its first call, so the signal lands inside the start.
                until = time.monotonic() + 5
                while not calls and time.monotonic() < until:
                    time.sleep(0.005)
                super().start()
            finally:
                phase["in_start"] = False

    try:
        port = server.server_address[1]
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("deferred-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        frames = iter(
            [{"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"}]
            + [{"id": 1, "op": "receipts"}, {"id": 2, "op": "receipts"}]
        )
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            item = next(frames, None)
            return b"" if item is None else (json.dumps(item) + "\n").encode()

        def install(signum: int, handler: Any) -> None:
            if signum == number:  # the real handler for the real signal; the others stay off

                def counted(received: int, frame: Any) -> None:
                    inside = phase["in_start"]
                    try:
                        handler(received, frame)
                    except BaseException:
                        calls.append((inside, True))
                        raise
                    calls.append((inside, False))

                installed.append((signum, signal.signal(signum, counted)))

        monkeypatch.setattr(threading, "Timer", SignallingTimer)  # the one the client's watchdog creates
        monkeypatch.setattr(instance_worker, "RECEIPT_SECONDS", 30.0)  # only a cancelled timer is gone before then
        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=output)),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=signal.SIGALRM, SIGTERM=signal.SIGTERM, ITIMER_REAL=0, signal=install,
                            setitimer=lambda *_args: None),
        )
        assert instance_worker.main() == code
    finally:
        for signum, previous in installed:
            signal.signal(signum, previous)
        server.shutdown()
        server.server_close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert calls == [(True, False), (False, True)], name  # asked to wait inside the start, then run after it
    if refusal is not None:
        _assert_one_frame_each(replies, 2)
        assert replies[1]["result"] == refusal
        # The cancel was answered once: the request after it is asked, and answered. The one before was never sent.
        assert replies[2]["result"]["receipts"] == [] and "refused" not in replies[2]["result"]
        assert _CountingServer.paths == ["/v1/instance/receipts/feed", "/v1/instance/end"]
    else:
        # SIGTERM and the alarm still end the worker, which then ends its instance: nothing was swallowed.
        assert replies[1:] == [{"id": 1, "error": {"code": "TRANSPORT_UNAVAILABLE"}}]
        assert _CountingServer.paths == ["/v1/instance/end"]
    timers[0].join(timeout=5)
    assert not timers[0].is_alive()  # cancelled as the exception left: its interval was 30 s


@pytest.mark.parametrize(("name", "number"), [("sigterm", signal.SIGTERM), ("alarm", signal.SIGALRM)])
def test_a_fatal_signal_held_through_the_start_still_ends_the_worker_when_a_cancel_runs_first_in_its_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, name: str, number: int
) -> None:
    """SIGTERM or the alarm lands in the timer's start, and a fresh cancel runs ahead of its replay.

    The client holds a fatal signal back while it starts the request's timer, and replays it afterwards. A cancel that
    lands in that replay runs inside the fatal handler's wrapper, before the handler body that used to record the
    signal, and raises out of the replay. The worker must not take that for a plain cancel and answer `refused`:
    the signal came, so it ends. The fatal flag is therefore set when the signal arrives, also when the client holds
    it back. Here the real cancel handler runs at that point of the replay, as the interpreter would run a signal that
    came meanwhile, and the fatal handler never gets past its wrapper.
    """
    instance = instance_client.JoinedInstance(
        InstanceSecret("fatal-native", uuid4(), "1" * 64, "http://127.0.0.1:1"), uuid4(), uuid4(), uuid4(),
        "synthetic-host", "pi",
    )
    _CountingServer.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    _CountingServer.stalled = frozenset()
    _CountingServer.paths = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CountingServer)
    server.daemon_threads = True
    # The server's threads are where the kernel takes the signal: the main thread blocks it while the timer starts.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    handlers: dict[int, Any] = {}
    installed: list[tuple[int, Any]] = []
    timers: list[threading.Timer] = []
    held: list[int] = []  # the fatal signal, each time the client held its handler back inside the start
    sent: list[bool] = []
    real_defer = instance_worker.defer_signal

    def defer(signum: int) -> bool:
        waits = real_defer(signum)
        if signum == number:
            if waits:
                held.append(signum)
            else:
                handlers[CANCEL](CANCEL, None)  # the replay's call: a fresh cancel runs now, and raises out of it
        return waits

    class SignallingTimer(threading.Timer):
        def start(self) -> None:
            timers.append(self)
            if sent:  # only the first request's timer; the request after it is a plain one
                return super().start()
            sent.append(True)
            os.kill(os.getpid(), number)
            # `kill` returns before another thread has taken the signal, and the interpreter runs the handler on this
            # thread between two statements. Wait for its first call, so the signal lands inside the start.
            until = time.monotonic() + 5
            while not held and time.monotonic() < until:
                time.sleep(0.005)
            super().start()

    try:
        port = server.server_address[1]
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("fatal-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        frames = iter(
            [{"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"}]
            + [{"id": 1, "op": "receipts"}, {"id": 2, "op": "receipts"}]
        )
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            item = next(frames, None)
            return b"" if item is None else (json.dumps(item) + "\n").encode()

        def install(signum: int, handler: Any) -> None:
            handlers[signum] = handler
            if signum == number:  # the real handler for the real signal; the cancel is called by hand, never sent
                installed.append((signum, signal.signal(signum, handler)))

        monkeypatch.setattr(threading, "Timer", SignallingTimer)  # the one the client's watchdog creates
        monkeypatch.setattr(instance_worker, "defer_signal", defer)
        monkeypatch.setattr(instance_worker, "RECEIPT_SECONDS", 30.0)  # only a cancelled timer is gone before then
        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=output)),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=signal.SIGALRM, SIGTERM=signal.SIGTERM, ITIMER_REAL=0, signal=install,
                            setitimer=lambda *_args: None),
        )
        code = instance_worker.main()
    finally:
        for signum, previous in installed:
            signal.signal(signum, previous)
        server.shutdown()
        server.server_close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    assert held == [number], name  # the fatal handler was held back inside the start, and only once
    # The worker ends on the signal, and then ends its instance: no `refused`, no second request.
    assert replies[1:] == [{"id": 1, "error": {"code": "TRANSPORT_UNAVAILABLE"}}], name
    assert code == 1
    assert _CountingServer.paths == ["/v1/instance/end"]
    timers[0].join(timeout=5)
    assert not timers[0].is_alive()  # cancelled as the exception left: its interval was 30 s


class _SecondHeldServer(_ReceiptsServer):
    """The receipts server, holding only the second request to a path, and none once `holding` is false."""

    hits: dict[str, int] = {}
    holding = True
    reached = threading.Event()

    def _answer(self) -> None:
        hit = type(self).hits[self.path] = type(self).hits.get(self.path, 0) + 1
        if hit == 2 and type(self).holding:
            self.stalled = frozenset({self.path})  # this request only; its answer drips for 8 s
            type(self).reached.set()
        super()._answer()

    do_GET = do_POST = _answer


@pytest.mark.parametrize("sender", ["repeats until answered", "signals once"])
def test_a_cancel_sent_before_the_worker_reads_a_mark_retry_ends_it_when_the_parent_repeats_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, sender: str
) -> None:
    """The race of a mark retry written right after the answer to the mark before it.

    The parent writes the retry and signals at once, before the worker has read it. That first signal lands where a
    signal for the answered mark lands, and the worker drops it, as it must: it cannot tell the two apart. A parent
    that repeats the signal until the request answers (`lib/worker.js`) ends the retry within milliseconds; the
    control, a parent that signals once, leaves it to its receipt deadline. A repeat that lands after the retry's
    answer is dropped too, so the mark after it is asked and answered. Real signals, a real socket and the real clock.
    """
    frame, _key = RECEIPT_OPERATIONS["receipts_delivered"]
    instance = instance_client.JoinedInstance(
        InstanceSecret("retry-native", uuid4(), "1" * 64, "http://127.0.0.1:1"), uuid4(), uuid4(), uuid4(),
        "synthetic-host", "pi",
    )
    _SecondHeldServer.identity = {"instance_id": str(instance.instance_id), "session_id": str(instance.session_id)}
    _SecondHeldServer.stalled = frozenset()  # an earlier test may have stalled a path on the base class
    _SecondHeldServer.hits = {}
    _SecondHeldServer.holding = True
    _SecondHeldServer.reached = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SecondHeldServer)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    installed: list[Any] = []
    # The worker has run its handler for a signal. A plain list, not an Event: the handler runs on the main thread,
    # and an Event's lock taken there could be the one that thread already holds inside `wait()`.
    handled: list[bool] = []
    retry_asked = threading.Event()  # the parent has written the retry: the worker is about to read it
    retry_answered = threading.Event()  # the parent has read the retry's answer and signals no more
    repeats = sender == "repeats until answered"
    deadline = 0.6 if not repeats else instance_worker.RECEIPT_SECONDS

    def parent() -> None:
        # What `cancel()` in lib/worker.js does: signal at once and, when it repeats, every 5 ms until the answer is
        # read.
        assert retry_asked.wait(10)
        os.kill(os.getpid(), CANCEL)
        while repeats and not retry_answered.wait(0.005):
            os.kill(os.getpid(), CANCEL)

    signaller = threading.Thread(target=parent, daemon=True)
    try:
        port = server.server_address[1]
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", port)),)
        bound = instance_client.JoinedInstance(
            InstanceSecret("retry-native", instance.binding.boot_id, "1" * 64, f"http://127.0.0.1:{port}"),
            instance.session_id, instance.instance_id, instance.room_id, "synthetic-host", "pi", pinned,
        )
        frames = [
            {"id": 0, "op": "join", "directory": str(tmp_path), "host_token": "synthetic-host-secret"},
            {"id": 1, **frame}, {"id": 2, **frame}, {"id": 3, **frame},
        ]
        read_at: list[float] = []
        wrote_at: list[float] = []
        output = io.BytesIO()

        def readline(_size: int) -> bytes:
            number = len(read_at)
            read_at.append(time.monotonic())
            if number == 2:
                # The retry is written and the first signal is sent; it is handled before the worker reads the frame.
                retry_asked.set()
                until = time.monotonic() + 10
                while not handled and time.monotonic() < until:
                    time.sleep(0.001)
                assert handled
            if number == 3:
                # The parent writes the next request only once it has read the retry's answer and stopped signalling. A
                # repeat that was already on its way lands now, after that answer and before this read.
                signaller.join(10)
                os.kill(os.getpid(), CANCEL)
                # A repeat can end the retry before it reaches the server; then the mark after it is the second
                # request to the path.
                _SecondHeldServer.holding = False
            return b"" if number >= len(frames) else (json.dumps(frames[number]) + "\n").encode()

        class Stdout:
            def write(self, view: memoryview) -> int:
                wrote_at.append(time.monotonic())
                written = output.write(view)
                if len(wrote_at) == 3:  # the join reply, the first mark's, then the retry's
                    retry_answered.set()
                return written

        def install(number: int, handler: Any) -> None:
            if number == CANCEL:  # the real handler for the real signal; the alarm and SIGTERM stay off

                def counted(signum: int, frame: Any) -> None:
                    handled.append(True)
                    handler(signum, frame)

                installed.append(signal.signal(number, counted))

        monkeypatch.setattr(instance_worker, "RECEIPT_SECONDS", deadline)
        monkeypatch.setattr(instance_worker, "_join", lambda _request: bound)
        monkeypatch.setattr(
            instance_worker, "sys",
            SimpleNamespace(stdin=SimpleNamespace(buffer=SimpleNamespace(readline=readline)),
                            stdout=SimpleNamespace(buffer=Stdout())),
        )
        monkeypatch.setattr(
            instance_worker, "signal",
            SimpleNamespace(SIGALRM=14, SIGTERM=15, ITIMER_REAL=0, signal=install, setitimer=lambda *_args: None),
        )
        signaller.start()
        code = instance_worker.main()
    finally:
        retry_answered.set()
        signaller.join(10)
        for previous in installed:
            signal.signal(CANCEL, previous)
        server.shutdown()
        server.server_close()
    replies = [json.loads(line) for line in output.getvalue().splitlines()]
    answered = {"delivered": frame["receipts"]}
    assert code == 0
    _assert_one_frame_each(replies, 3)
    assert {key: replies[1]["result"][key] for key in answered} == answered  # the mark before the retry was answered
    assert replies[2]["result"] == CANCELLED
    took = wrote_at[2] - read_at[2]
    if repeats:
        assert took < 0.5  # a repeat ended it: the server holds it for 8 s and the deadline is 2 s
    else:
        assert _SecondHeldServer.reached.is_set()  # the control: the retry reached the server, which held it,
        assert took >= deadline - 0.05  # and the one signal was dropped, so only the deadline ended it
    # The mark after it was asked and answered: no signal, the late repeat included, reached it.
    assert {key: replies[3]["result"][key] for key in answered} == answered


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


def test_worker_redacts_host_and_binding_tokens_after_join(monkeypatch: pytest.MonkeyPatch) -> None:
    host_token = "synthetic-host-secret"
    binding_token = "1" * 64
    real_write = instance_worker._write

    def write_reflecting(frame: dict[str, Any], credentials: tuple[str, ...]) -> None:
        if frame.get("id") == 0 and "result" in frame:
            frame = {**frame, "result": {**frame["result"], "host": f"h-{host_token}"}}
        real_write(frame, credentials)

    monkeypatch.setattr(instance_worker, "_write", write_reflecting)
    monkeypatch.setattr(
        instance_worker,
        "_delivery",
        lambda *_args: {
            "dispatch": True,
            "note": "keep=ok",
            "messages": [{"body": f"{host_token} {host_token.upper()} {binding_token}"}],
        },
    )
    code, frames, _calls = _timed_worker(
        monkeypatch, [(1, {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())], "bodies": True})], []
    )
    raw = json.dumps(frames)
    assert code == 0
    for forbidden in (host_token, host_token.upper(), binding_token):
        assert forbidden not in raw
    assert frames[0]["result"]["host"] == "h-[REDACTED]"
    assert frames[1]["result"]["note"] == "keep=ok"
    assert frames[1]["result"]["messages"][0]["body"] == "[REDACTED] [REDACTED] [REDACTED]"


def test_worker_redacts_encoded_and_split_credentials_after_join(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    host_token = "synthetic-host-secret"
    binding_token = "1" * 64
    host_b64 = base64.b64encode(host_token.encode("ascii")).decode("ascii")
    binding_hex = binding_token.encode("ascii").hex()
    split_host = " ".join(host_token[i : i + 4] for i in range(0, len(host_token), 4))
    monkeypatch.setattr(
        instance_worker,
        "_delivery",
        lambda *_args: {
            "dispatch": True,
            "note": "keep=ok",
            "messages": [{"b64": host_b64, "hex": binding_hex, "split": split_host}],
        },
    )
    code, frames, _calls = _timed_worker(
        monkeypatch, [(1, {"op": "claim", "key": str(uuid4()), "messages": [str(uuid4())], "bodies": True})], []
    )
    raw = json.dumps(frames)
    assert code == 0
    for forbidden in (host_token, binding_token, host_b64, binding_hex, split_host):
        assert forbidden not in raw
    assert frames[1]["result"]["note"] == "keep=ok"
    assert frames[1]["result"]["messages"][0] == {"b64": "[REDACTED]", "hex": "[REDACTED]", "split": "[REDACTED]"}
