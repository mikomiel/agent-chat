"""Language-neutral black-box conformance tests for the instance worker frame protocol.

The worker is the program that `python3 scripts/check_release_artifacts.py --build-native` puts into the packages of a
checkout. Set `AGENT_CHAT_WORKER_CMD` to run the same suite against another program, such as that of a packed package.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import resource
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
IDS = [f"00000000-0000-4000-8000-{number:012d}" for number in range(10)]
SESSION, INSTANCE, ROOM, ATTEMPT, FIRST, SECOND, KEY, SENDER, THREAD, BOOT = IDS
WHO = {"session_id": SESSION, "instance_id": INSTANCE}
HOST_TOKEN = "a" * 64
# A file can have an access list there that its mode does not show, so a join also names the config file for a check.
MACOS = sys.platform == "darwin"
CONN_DIGEST = "b" * 64
STATE = {"native_state": "idle", "stopped": False, "plan_mode": False, "title": "Title ż", "model": None}
BODY = 'text "q" \\ <&>\u2028\x7f\n\U0001f600'
CLAIM = {"op": "claim", "key": KEY, "messages": [SECOND, FIRST]}
SETTLE = {"op": "settle", "attempt": ATTEMPT, "result": {"outcome": "deferred", "reason": "busy"}}
RECEIPT = {
    "id": FIRST, "message_id": SECOND, "state": "acked", "recipient_session_id": SENDER, "recipient_harness": "pi",
    "recipient_host": "synthetic", "created_at": "2026-01-02T03:04:05.000001+00:00", "extra": 1,
}
BEAT = (200, WHO | STATE | {"heartbeat_at": "2026-01-02T03:04:05Z", "big": 12345678901234567890})


def worker_cmd() -> list[str]:
    if override := os.environ.get("AGENT_CHAT_WORKER_CMD"):
        return shlex.split(override)
    host = os.uname()
    native = ROOT / "integrations/claude-code/lib/native"
    program = native / f"sessionyard-session-{host.sysname}-{host.machine}"
    # A failure, not a skip: a run without the program would test no worker and still be green.
    assert program.is_file(), "build the worker first: python3 scripts/check_release_artifacts.py --build-native"
    return [str(program), "worker"]


def _msg(identifier: str, body: str, **sender: Any) -> dict[str, Any]:
    return {
        "id": identifier, "room_id": ROOM, "history_after": "0012", "kind": "question", "body": body, "extra": "no",
        "sender": {"session_id": SENDER, "principal_id": SENDER} | sender, "thread_id": THREAD,
        "created_at": "2026-01-02T03:04:05.120000+02:00",
    }


def _grant(
    *messages: dict[str, Any],
    dispatch: bool = True,
    admitted: str = "2026-01-02T03:04:05Z",
    expires: str = "2026-01-02T03:04:30.500000Z",
) -> tuple[int, dict[str, Any]]:
    attempt = {"id": ATTEMPT, "instance_id": INSTANCE, "outcome": None, "admitted_at": admitted, "expires_at": expires}
    return 200, {"attempt": attempt, "dispatch": dispatch, "messages": list(messages)}


def _error(code: str) -> dict[str, Any]:
    return {"error": {"code": code}}


def _refused(code: str) -> dict[str, Any]:
    return {"result": {"refused": code}}


PAIR = (_msg(FIRST, BODY), _msg(SECOND, "ż" * 5000, session_id=None))
# The keys of a join result without names. The header and name keys are literals: they are the wire contract.
JOIN_KEYS = {"session_id", "instance_id", "room_id", "host", "harness", "instance_file", "capabilities"}
NAMES = {
    "room_slug": "synthetic-room", "room_label": "Synthetic room ż",
    "session_label": "claude@synthetic/native", "session_title": "Title ż \"q\" \u2028\n",
}


HEARTBEAT = "/v1/instance/heartbeat"
STATUS = "/v1/instance/status"
FEED = "/v1/instance/receipts/feed"
DELIVERED = f"{FEED}/delivered"
RESULT = f"/v1/instance/deliveries/{ATTEMPT}/result"
# One request as the service must see it: method, path and JSON body.
Sent = tuple[str, str, dict[str, Any] | None]
BEAT_SENT: Sent = ("POST", HEARTBEAT, STATE)
PENDING_SENT: Sent = ("GET", "/v1/instance/deliveries/pending", None)
CLAIM_SENT: Sent = ("POST", "/v1/instance/deliveries/claim", {"messages": [FIRST, SECOND]})  # sorted
SETTLE_SENT: Sent = ("POST", RESULT, {"outcome": "deferred", "reason": "busy"})
DEFER_SENT: Sent = ("POST", RESULT, {"outcome": "deferred", "reason": "unknown"})
FEED_SENT: Sent = ("GET", FEED, None)
MARK_SENT: Sent = ("POST", DELIVERED, {"receipts": [FIRST, SECOND]})  # sorted, each once
STATUS_SENT: Sent = ("GET", STATUS, None)
END_SENT: Sent = ("POST", "/v1/instance/end", {})
SETTLED = (200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "busy"})
DEFERRED = (200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "unknown"})
FED = (200, WHO | {"receipts": [], "muted": False})
SETTLE_RESULT = {"result": {"attempt_id": ATTEMPT, "outcome": "deferred", "reason": "busy"}}
NOT_JSON = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1\r\n\r\n{"
CUT_BODY = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 99\r\n\r\n{"
# Replies that the worker and the Python client accept: a length that is negative or no number counts as none, any two
# bytes end a chunk, and the last of two equal names counts.
BOUND = json.dumps(WHO).encode("ascii")
REPLY = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
NEGATIVE_LENGTH = REPLY + b"Content-Length: -1\r\n\r\n" + BOUND
NO_NUMBER = NEGATIVE_LENGTH.replace(b"-1", b"bogus")
ODD_CHUNK_END = REPLY + b"Transfer-Encoding: chunked\r\n\r\n%x\r\n%sXX0\r\n\r\n" % (len(BOUND), BOUND)
EQUAL_NAMES = REPLY + b'\r\n{"session_id": {"a": 1}, ' + BOUND[1:]
CANCELLED = _refused("CLI_INTERRUPTED")
# A worker that takes signals on another thread needs a moment before the next frame, or the two race.
SIGNAL_PAUSE = 0.2
# The claim results, as the parent gets them. Rows keep the service's order, not the order of the claim.
META = {"room_id": ROOM, "history_after": "12", "kind": "question"}
GRANT = {"dispatch": True, "attempt_id": ATTEMPT, "reservation_ms": 25500}
PLAIN_GRANT = GRANT | {"messages": [{"id": FIRST} | META, {"id": SECOND} | META]}
FULL = META | {
    "sender_principal_id": SENDER, "thread_id": THREAD, "created_at": "2026-01-02T01:04:05.120000+00:00",
}
BODIES_GRANT = GRANT | {
    "admitted_at": "2026-01-02T03:04:05+00:00",
    "messages": [
        FULL | {"id": FIRST, "body": BODY, "body_truncated": False, "sender_session_id": SENDER},
        FULL | {"id": SECOND, "body": "ż" * 2048, "body_truncated": True, "sender_session_id": None},
    ],
}

ROLE_GRANT = BODIES_GRANT | {
    "messages": [BODIES_GRANT["messages"][0] | {"sender_role": "pm"}, BODIES_GRANT["messages"][1]]
}
# A role that the header of a notice could not show is no role. It does not refuse the claim.
BAD_ROLES = {
    "null": None, "upper": "PM", "newline": "pm\n", "space": "pm sent", "long": "r" * 33, "number": 7, "list": ["pm"],
}


class _Hold:
    """A script step that keeps its request without an answer until `release`, then gives `reply`."""

    def __init__(self, reply: Any = None) -> None:
        self.reply = reply
        self.reached = threading.Event()
        self.release = threading.Event()


class _ScriptedServer(ThreadingHTTPServer):
    """Answers each request after the join with the next step: a status and JSON reply, raw bytes and a close, or a
    `_Hold`."""

    daemon_threads = True

    def __init__(
        self, script: list[Any], *, join_host: str = "synthetic", join_extra: dict[str, Any] | None = None
    ) -> None:
        self.script = list(script)
        self.join_host = join_host
        self.join_extra = dict(join_extra or {})
        self.seen: list[dict[str, Any]] = []
        self.bearer = ""

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def _handle(self) -> None:
                srv: _ScriptedServer = self.server  # type: ignore[assignment]
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null")
                auth = self.headers.get("Authorization", "")
                if self.path == "/v1/sessions":
                    status = 200
                    reply: dict[str, Any] = WHO | {"room_id": ROOM, "host": srv.join_host, "harness": "claude"}
                    reply |= srv.join_extra
                else:
                    srv.bearer = auth.removeprefix("Bearer ")
                    step = srv.script.pop(0) if srv.script else (200, WHO)
                srv.seen.append({
                    "method": self.command, "path": self.path, "body": body, "authorization": auth,
                    "accept": self.headers.get("Accept"), "content_type": self.headers.get("Content-Type"),
                    "connection_key_digest": self.headers.get("Agent-Chat-Connection-Key-Digest"),
                    "idempotency_key": self.headers.get("Idempotency-Key"),
                    "join_names": self.headers.get("Agent-Chat-Join-Names"),
                })
                if self.path != "/v1/sessions":
                    if isinstance(step, _Hold):
                        step.reached.set()
                        step.release.wait(60)
                        step = step.reply if step.reply is not None else b""
                    if isinstance(step, bytes):
                        self.wfile.write(step)
                        self.close_connection = True
                        return
                    status, reply = (200, WHO | {"note": srv.bearer.upper()}) if step == "reflect" else step
                data = json.dumps(reply).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                with contextlib.suppress(OSError):  # a cancelled request has closed its connection
                    self.wfile.write(data)

            do_GET = do_POST = _handle

        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server_address[1]}"
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=5)


def _config_file(directory: Path) -> Path:
    """The config file of a package, beside its state directory. Here only its place and its safety count."""
    path = directory.parent / "chat.json"
    path.touch(mode=0o600)
    return path


def config_field(directory: Path) -> dict[str, str]:
    """The join field that only macOS has."""
    return {"config_file": str(_config_file(directory))} if MACOS else {}


def _join_frame(origin: str, target_dir: Path, **overrides: Any) -> dict[str, Any]:
    if "config_file" not in overrides:
        overrides |= config_field(target_dir)
    return {
        "id": 0, "op": "join", "enabled": True, "directory": str(target_dir), "native_session_id": "native",
        "boot_id": BOOT, "server_origin": origin, "host_token": HOST_TOKEN, "harness": "claude",
        "connection_key_hash": CONN_DIGEST,
    } | overrides


def _start(directory: Path, before_exec: Callable[[], None] | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(
        worker_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=ROOT, env={}, preexec_fn=before_exec,
    )


def _ask(process: subprocess.Popen[str], frame: dict[str, Any] | str) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    raw = frame if isinstance(frame, str) else json.dumps(frame)
    process.stdin.write(raw + "\n")
    process.stdin.flush()
    line = process.stdout.readline()
    assert line.endswith("\n"), f"worker exited before reply for {raw!r}"
    return json.loads(line)


def _requests(bearer: str, *sent: Sent) -> list[dict[str, Any]]:
    """Every request of one worker, whole: the join, `sent` and the end. Only headers of the contract are compared."""
    assert len(bearer) == 64 and bearer != HOST_TOKEN
    join = {
        "native_session_id": "native", "boot_id": BOOT,
        "instance_token_hash": hashlib.sha256(bearer.encode("ascii")).hexdigest(),
    }
    return [
        {
            "method": method, "path": path, "body": body,
            "authorization": f"Bearer {HOST_TOKEN if path == '/v1/sessions' else bearer}",
            "accept": "application/json", "content_type": None if body is None else "application/json",
            "connection_key_digest": CONN_DIGEST if path == "/v1/sessions" else None,
            "idempotency_key": KEY if path == CLAIM_SENT[1] else None,
            "join_names": "1" if path == "/v1/sessions" else None,
        }
        for method, path, body in (("POST", "/v1/sessions", join), *sent, END_SENT)
    ]


@contextlib.contextmanager
def _joined(tmp_path: Path, script: list[Any]) -> Iterator[tuple[subprocess.Popen[str], _ScriptedServer, Path]]:
    """A joined worker, its server and its binding directory."""
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer(script)
    process = _start(directory)
    try:
        assert "result" in _ask(process, _join_frame(server.origin, directory))
        yield process, server, directory
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for step in script:
            if isinstance(step, _Hold):
                step.release.set()
        server.close()


def _send(process: subprocess.Popen[str], frame: dict[str, Any]) -> None:
    assert process.stdin is not None
    process.stdin.write(json.dumps(frame) + "\n")
    process.stdin.flush()


def _reply(process: subprocess.Popen[str]) -> dict[str, Any]:
    assert process.stdout is not None
    return json.loads(process.stdout.readline())


def _finish(process: subprocess.Popen[str], directory: Path) -> int:
    """Close stdin and return the exit code. Nothing may be left on disk or on the pipes."""
    output, errors = process.communicate(timeout=30)
    assert output == "" and errors == "" and list(directory.iterdir()) == []
    return process.returncode


def _play(
    tmp_path: Path, frames: list[dict[str, Any] | str], script: list[Any], *, join_host: str = "synthetic"
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, str, list[Path], str]:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer(script, join_host=join_host)
    process = _start(directory)
    try:
        replies = [_ask(process, _join_frame(server.origin, directory))]
        for index, frame in enumerate(frames, 1):
            replies.append(_ask(process, frame if isinstance(frame, str) else {"id": index} | frame))
            if "error" in replies[-1]:
                break
        assert process.stdin is not None and process.stderr is not None
        process.stdin.close()
        code = process.wait(timeout=30)
        stderr = process.stderr.read()
        return replies, server.seen, code, stderr, list(directory.iterdir()), server.bearer
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def test_a_partial_first_frame_ends_at_the_request_deadline(tmp_path: Path) -> None:
    started = time.monotonic()
    process = _start(tmp_path)
    try:
        assert process.stdin is not None
        process.stdin.write("{")
        process.stdin.flush()
        assert process.wait(timeout=40) == 1
        assert time.monotonic() - started >= 20
        output, errors = process.communicate(timeout=5)
        assert json.loads(output) == {"id": 0} | _error("REQUEST_UNCERTAIN") and errors == ""
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_join_creates_private_binding_redacts_host_token_and_cleans_up_on_eof(tmp_path: Path) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([_grant(_msg(FIRST, f"h-{HOST_TOKEN}"), _msg(SECOND, "ok"))], join_host="synthetic-host")
    process = _start(directory)
    try:
        joined = _ask(process, _join_frame(server.origin, directory))
        assert HOST_TOKEN not in json.dumps(joined)
        capabilities = joined["result"].pop("capabilities")
        assert joined == {"id": 0, "result": WHO | {
            "room_id": ROOM, "host": "synthetic-host", "harness": "claude",
            "instance_file": str(directory / f"{BOOT}.json"),
        }}
        assert {"receipts-cancel", "claim-budget"} <= set(capabilities)
        claimed = _ask(process, {"id": 1, **CLAIM, "bodies": True})
        assert HOST_TOKEN not in json.dumps(claimed)
        assert claimed["result"]["messages"][0]["body"] == "h-[REDACTED]"
        record_path = Path(joined["result"]["instance_file"])
        assert record_path.stat().st_mode & 0o777 == 0o600
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["token"] != HOST_TOKEN and len(record["token"]) == 64
        assert "connection_key_hash" not in json.dumps(record) and CONN_DIGEST not in json.dumps(record)
        assert process.stdin is not None and process.stderr is not None
        process.stdin.close()
        assert process.wait(timeout=30) == 0 and process.stderr.read() == ""
        assert record["token"] == server.bearer
        assert server.seen == _requests(record["token"], CLAIM_SENT)
        assert list(directory.iterdir()) == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def _join_once(
    tmp_path: Path, join_extra: dict[str, Any], **overrides: Any
) -> tuple[dict[str, Any], list[dict[str, Any]], int, str]:
    """One join and, when it succeeds, EOF. Returns the reply, the requests, the exit code and stderr."""
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([], join_extra=join_extra)
    process = _start(directory)
    try:
        reply = _ask(process, _join_frame(server.origin, directory, **overrides))
        assert process.stdin is not None and process.stderr is not None
        process.stdin.close()
        code = process.wait(timeout=30)
        return reply, server.seen, code, process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def test_join_takes_a_boot_id_in_braces(tmp_path: Path) -> None:
    reply, seen, code, _ = _join_once(tmp_path, {}, boot_id=f"{{{BOOT}}}")
    assert code == 0 and "result" in reply and seen[0]["body"]["boot_id"] == BOOT


def test_join_names_its_file_with_the_directory_as_pathlib_spells_it(tmp_path: Path) -> None:
    for prefix, root in (("/", "/"), ("//", "")):
        own = tmp_path / str(len(prefix))
        own.mkdir()
        reply, _, code, _ = _join_once(own, {}, directory=f"{prefix}{own}/./binding/")
        assert code == 0 and reply["result"]["instance_file"] == f"{root}{own}/binding/{BOOT}.json"


def test_join_asks_for_names_on_the_registration_only(tmp_path: Path) -> None:
    reply, seen, code, stderr = _join_once(tmp_path, {})
    assert "result" in reply and code == 0 and stderr == ""
    assert [(item["path"], item["join_names"]) for item in seen] == [
        ("/v1/sessions", "1"), ("/v1/instance/end", None),
    ]


def test_join_result_without_names_has_only_the_base_keys(tmp_path: Path) -> None:
    """An older service ignores the header and sends no names; the join frame must not change."""
    reply, _, code, stderr = _join_once(tmp_path, {})
    assert set(reply["result"]) == JOIN_KEYS and code == 0 and stderr == ""


@pytest.mark.parametrize("title", [NAMES["session_title"], None])
def test_join_result_carries_the_names_unchanged(tmp_path: Path, title: str | None) -> None:
    names = NAMES | {"session_title": title}
    reply, _, code, stderr = _join_once(tmp_path, names)
    assert code == 0 and stderr == ""
    assert set(reply["result"]) == JOIN_KEYS | set(NAMES)
    assert {key: reply["result"][key] for key in NAMES} == names


def test_join_result_redacts_a_host_token_reflected_in_a_name(tmp_path: Path) -> None:
    reply, _, code, _ = _join_once(tmp_path, NAMES | {"session_title": f"t-{HOST_TOKEN}"})
    assert code == 0 and reply["result"]["session_title"] == "t-[REDACTED]"


@pytest.mark.parametrize(
    "join_extra",
    [
        *({key: value for key, value in NAMES.items() if key != missing} for missing in NAMES),
        {"room_slug": NAMES["room_slug"]},
        {"unknown": "x"},
        NAMES | {"unknown": "x"},
        NAMES | {"room_slug": "Not A Slug"},
        NAMES | {"room_slug": None},
        NAMES | {"room_label": ""},
        NAMES | {"room_label": None},
        NAMES | {"session_label": 7},
        NAMES | {"session_label": ""},
        NAMES | {"session_title": 7},
    ],
)
def test_join_refuses_any_other_registration_answer(tmp_path: Path, join_extra: dict[str, Any]) -> None:
    reply, seen, code, stderr = _join_once(tmp_path, join_extra)
    assert reply == {"id": 0, "error": {"code": "REQUEST_UNCERTAIN"}}
    assert code == 1 and stderr == ""
    assert [item["path"] for item in seen] == ["/v1/sessions"]


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"enabled": False}, "INTEGRATION_DISABLED"),
        ({"connection_key_hash": "A" * 64}, "INVALID_REQUEST"),
        ({"connection_key_hash": ""}, "INVALID_REQUEST"),
        ({"directory": "relative/dir"}, "INVALID_REQUEST"),
    ],
)
def test_invalid_join_refuses_before_http_or_disk_write(
    tmp_path: Path, overrides: dict[str, Any], expected_code: str
) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([])
    process = _start(directory)
    try:
        reply = _ask(process, _join_frame(server.origin, directory, **overrides))
        assert reply == {"id": 0, "error": {"code": expected_code}}
        assert process.wait(timeout=30) == 1
        assert process.stderr is not None and process.stderr.read() == ""
        assert server.seen == [] and list(directory.iterdir()) == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


@pytest.mark.parametrize(
    ("name", "frames", "script", "expected", "sent"),
    [
        ("heartbeat_ok", [{"op": "heartbeat", "state": STATE}], [BEAT], {"result": BEAT[1]}, [BEAT_SENT]),
        ("heartbeat_wake_ready", [{"op": "heartbeat", "state": STATE | {"wake_ready": True}}],
         [(200, BEAT[1] | {"wake_ready": True})], {"result": BEAT[1] | {"wake_ready": True}},
         [("POST", HEARTBEAT, STATE | {"wake_ready": True})]),
        ("heartbeat_wake_ready_mismatch", [{"op": "heartbeat", "state": STATE | {"wake_ready": True}}],
         [(200, BEAT[1] | {"wake_ready": False})], _error("INVALID_RESPONSE"),
         [("POST", HEARTBEAT, STATE | {"wake_ready": True})]),
        ("heartbeat_wake_ready_422_fallback",
         [{"op": "heartbeat", "state": STATE | {"wake_ready": True}},
          {"op": "heartbeat", "state": STATE | {"wake_ready": False}}],
         [(422, {"error": {"code": "INVALID_REQUEST"}}), BEAT, BEAT],
         {"result": BEAT[1]},
         [("POST", HEARTBEAT, STATE | {"wake_ready": True}), BEAT_SENT, BEAT_SENT]),
        ("heartbeat_503_soft", [{"op": "heartbeat", "state": STATE}], [(503, {})], _refused("REQUEST_UNCERTAIN"),
         [BEAT_SENT]),
        ("heartbeat_201", [{"op": "heartbeat", "state": STATE}], [(201, WHO)], _error("INVALID_RESPONSE"),
         [BEAT_SENT]),
        ("heartbeat_other_state", [{"op": "heartbeat", "state": STATE}], [(200, BEAT[1] | {"stopped": True})],
         _error("INVALID_RESPONSE"), [BEAT_SENT]),
        ("heartbeat_extra", [{"op": "heartbeat", "state": STATE | {"x": 1}}], [], _error("INVALID_REQUEST"), []),
        ("heartbeat_bad_title", [{"op": "heartbeat", "state": STATE | {"title": " x"}}], [],
         _error("INVALID_REQUEST"), []),
        ("pending_backoff", [{"op": "pending"}, {"op": "pending"}], [(200, WHO | {"messages": []})],
         {"result": {"messages": []}}, [PENDING_SENT]),
        ("pending_sizes", [{"op": "pending", "bodies": True}],
         [(200, WHO | {"messages": [FIRST], "sizes": {FIRST: 9}, "retry": True})],
         {"result": {"messages": [FIRST], "sizes": {FIRST: 9}, "retry": True}}, [PENDING_SENT]),
        ("pending_bad_sizes", [{"op": "pending", "bodies": True}],
         [(200, WHO | {"messages": [FIRST], "sizes": {FIRST: True}, "retry": True})], _error("INVALID_RESPONSE"),
         [PENDING_SENT]),
        ("pending_dupes", [{"op": "pending"}], [(200, WHO | {"messages": [FIRST, FIRST]})],
         _error("INVALID_RESPONSE"), [PENDING_SENT]),
        ("pending_wrong_binding", [{"op": "pending"}],
         [(200, {"messages": [], "session_id": SESSION, "instance_id": KEY})], _error("INVALID_RESPONSE"),
         [PENDING_SENT]),
        ("pending_refused_by_server", [{"op": "pending"}],
         [(200, WHO | {"messages": [], "refused": "TRANSPORT_UNAVAILABLE"})], _error("INVALID_RESPONSE"),
         [PENDING_SENT]),
        ("pending_403_soft", [{"op": "pending"}], [(403, {"error": {"code": "DELIVERY_DISABLED"}})],
         _refused("DELIVERY_DISABLED"), [PENDING_SENT]),
        ("pending_400_fatal", [{"op": "pending"}], [(400, {"error": {"code": "DELIVERY_DISABLED"}})],
         _error("HTTP_REFUSED"), [PENDING_SENT]),
        ("claim_plain", [CLAIM], [_grant(*PAIR)], {"result": PLAIN_GRANT}, [CLAIM_SENT]),
        ("claim_bodies", [CLAIM | {"bodies": True}], [_grant(*PAIR)], {"result": BODIES_GRANT}, [CLAIM_SENT]),
        ("claim_role", [CLAIM | {"bodies": True}], [_grant(_msg(FIRST, BODY, role="pm"), PAIR[1])],
         {"result": ROLE_GRANT}, [CLAIM_SENT]),
        *(
            (f"claim_bad_role_{name}", [CLAIM | {"bodies": True}], [_grant(_msg(FIRST, BODY, role=role), PAIR[1])],
             {"result": BODIES_GRANT}, [CLAIM_SENT])
            for name, role in BAD_ROLES.items()
        ),
        ("claim_plain_role", [CLAIM], [_grant(_msg(FIRST, BODY, role="pm"), PAIR[1])], {"result": PLAIN_GRANT},
         [CLAIM_SENT]),
        ("claim_short", [CLAIM], [_grant(PAIR[0])], _error("REQUEST_UNCERTAIN"), [CLAIM_SENT]),
        ("claim_too_long", [CLAIM], [_grant(*PAIR, expires="2026-01-02T03:04:35.000001Z")],
         _error("REQUEST_UNCERTAIN"), [CLAIM_SENT]),
        ("claim_naive_ts", [CLAIM], [_grant(*PAIR, admitted="2026-01-02T03:04:05")], _error("REQUEST_UNCERTAIN"),
         [CLAIM_SENT]),
        ("claim_replayed", [CLAIM], [_grant(dispatch=False)],
         {"result": GRANT | {"dispatch": False, "messages": []}}, [CLAIM_SENT]),
        ("claim_retry_grant", [CLAIM | {"budget_ms": 8000}], [(502, {}), _grant(*PAIR)], {"result": PLAIN_GRANT},
         [CLAIM_SENT] * 2),
        ("claim_retry_replayed", [CLAIM | {"budget_ms": 8000}], [(502, {}), _grant(dispatch=False), DEFERRED],
         _refused("DELIVERY_BACKOFF"), [CLAIM_SENT] * 2 + [DEFER_SENT]),
        ("claim_bad_budget", [CLAIM | {"budget_ms": 1.0}], [], _error("INVALID_REQUEST"), []),
        ("claim_key_in_braces", [CLAIM | {"key": f"{{{KEY}}}"}], [_grant(*PAIR)], {"result": PLAIN_GRANT},
         [CLAIM_SENT]),
        ("claim_id_in_braces", [CLAIM | {"messages": [f"{{{FIRST}}}"]}], [], _error("INVALID_REQUEST"), []),
        ("claim_empty_ids", [CLAIM | {"messages": []}], [], _error("INVALID_REQUEST"), []),
        ("settle_ok", [SETTLE], [SETTLED], SETTLE_RESULT, [SETTLE_SENT]),
        # A settlement that got no answer is sent again. After any answer it is not, so the next step stays unused.
        ("settle_retry", [SETTLE], [(503, {}), SETTLED], SETTLE_RESULT, [SETTLE_SENT] * 2),
        ("settle_retry_closed", [SETTLE], [b"", SETTLED], SETTLE_RESULT, [SETTLE_SENT] * 2),
        ("settle_retry_cut_status", [SETTLE], [b"HTTP/1.1 20", SETTLED], SETTLE_RESULT, [SETTLE_SENT] * 2),
        ("settle_redirect", [SETTLE], [(302, {}), SETTLED], _error("REQUEST_UNCERTAIN"), [SETTLE_SENT]),
        ("settle_other_attempt", [SETTLE], [(200, SETTLED[1] | {"id": KEY}), SETTLED], _error("REQUEST_UNCERTAIN"),
         [SETTLE_SENT]),
        ("settle_cut_body", [SETTLE], [CUT_BODY, SETTLED], _error("REQUEST_UNCERTAIN"), [SETTLE_SENT]),
        ("settle_bad_pair", [SETTLE | {"result": {"outcome": "handed", "reason": "busy"}}], [],
         _error("INVALID_REQUEST"), []),
        ("settle_attempt_as_urn", [SETTLE | {"attempt": f"urn:uuid:{ATTEMPT}"}], [SETTLED], SETTLE_RESULT,
         [SETTLE_SENT]),
        ("settle_closed_soft", [SETTLE], [(409, {"error": {"code": "DELIVERY_CLOSED"}}), SETTLED],
         _refused("DELIVERY_CLOSED"), [SETTLE_SENT]),
        ("receipts_ok", [{"op": "receipts"}], [(200, WHO | {"receipts": [RECEIPT], "muted": True})],
         {"result": {"receipts": [{key: RECEIPT[key] for key in RECEIPT if key != "extra"}], "muted": True}},
         [FEED_SENT]),
        ("receipts_bad_host", [{"op": "receipts"}],
         [(200, WHO | {"receipts": [RECEIPT | {"recipient_host": "A"}], "muted": True})],
         _refused("INVALID_RESPONSE"), [FEED_SENT]),
        ("receipts_marked", [{"op": "receipts_delivered", "receipts": [SECOND, FIRST, FIRST]}],
         [(200, WHO | {"delivered": [FIRST]})], {"result": {"delivered": [FIRST]}}, [MARK_SENT]),
        ("receipts_unasked", [{"op": "receipts_delivered", "receipts": [FIRST]}], [(200, WHO | {"delivered": [KEY]})],
         _refused("REQUEST_UNCERTAIN"), [("POST", DELIVERED, {"receipts": [FIRST]})]),
        # A status that got no answer read nothing and changed nothing: refused, and the worker serves on (#597).
        ("status_500", [{"op": "status"}], [(500, {})], _refused("SERVICE_UNAVAILABLE"), [STATUS_SENT]),
        ("status_closed", [{"op": "status"}], [b""], _refused("TRANSPORT_UNAVAILABLE"), [STATUS_SENT]),
        ("status_wrong_binding", [{"op": "status"}], [(200, {"session_id": SESSION, "instance_id": KEY})],
         _error("INVALID_RESPONSE"), [STATUS_SENT]),
        ("status_refused_by_server", [{"op": "status"}], [(200, WHO | {"refused": "TRANSPORT_UNAVAILABLE"})],
         _error("INVALID_RESPONSE"), [STATUS_SENT]),
        ("status_not_json", [{"op": "status"}], [NOT_JSON], _error("INVALID_RESPONSE"), [STATUS_SENT]),
        ("status_negative_length", [{"op": "status"}], [NEGATIVE_LENGTH], {"result": WHO}, [STATUS_SENT]),
        ("status_length_no_number", [{"op": "status"}], [NO_NUMBER], {"result": WHO}, [STATUS_SENT]),
        ("status_odd_chunk_end", [{"op": "status"}], [ODD_CHUNK_END], {"result": WHO}, [STATUS_SENT]),
        ("status_equal_names", [{"op": "status"}], [EQUAL_NAMES], {"result": WHO}, [STATUS_SENT]),
        ("frame_equal_names", ['{"id": 7, "op": {"a": 1}, "id": 1, "op": "status"}'], [(200, WHO)], {"result": WHO},
         [STATUS_SENT]),
        ("status_redirect", [{"op": "status"}], [(302, {})], _error("REDIRECT_REFUSED"), [STATUS_SENT]),
        ("status_reflects_bearer", [{"op": "status"}], ["reflect"], {"result": WHO | {"note": "[REDACTED]"}},
         [STATUS_SENT]),
        ("end_ok", [{"op": "end"}], [(200, WHO)], {"result": WHO}, []),
        ("end_stale", [{"op": "end"}], [(409, {"error": {"code": "STALE_INSTANCE"}})] * 2, _error("STALE_INSTANCE"),
         [END_SENT]),
        ("unknown_op", [{"op": "nothing"}], [], _error("INVALID_REQUEST"), []),
        ("wrong_id", [{"id": 9, "op": "status"}], [], _error("INVALID_REQUEST"), []),
        ("not_object", ["[]"], [], _error("INVALID_REQUEST"), []),
        ("invalid_json", ["{"], [], _error("INVALID_REQUEST"), []),
    ],
)
def test_worker_frame_conformance_cases(
    tmp_path: Path, name: str, frames: list[dict[str, Any] | str], script: list[Any], expected: dict[str, Any],
    sent: list[Sent],
) -> None:
    """Every frame of a row gets `expected`, and the server sees `sent` between the join and the end."""
    replies, seen, code, stderr, remaining, bearer = _play(tmp_path, frames, script)
    assert stderr == "" and remaining == []
    assert replies[1:] == [{"id": index} | expected for index in range(1, len(frames) + 1)], name
    assert seen == _requests(bearer, *sent), name
    assert code == (1 if "error" in expected else 0)


# The definite answers of the delivery ledger, each with its HTTP status. Literals: they are the wire contract.
LEDGER_REFUSALS = {
    "DELIVERY_DISABLED": 403, "DELIVERY_BLOCKED": 409, "DELIVERY_IN_FLIGHT": 409, "DELIVERY_BATCH_CONFLICT": 409,
    "DELIVERY_CLOSED": 409, "DELIVERY_EXHAUSTED": 409, "DELIVERY_BACKOFF": 409, "DELIVERY_INELIGIBLE": 409,
    "CONSULTATION_LIMIT": 409, "WAKE_LIMIT": 429, "NOT_FOUND": 404, "MESSAGE_EXPIRED": 410,
}


@pytest.mark.parametrize(("frame", "sent"), [(CLAIM, CLAIM_SENT), (SETTLE, SETTLE_SENT)], ids=["claim", "settle"])
@pytest.mark.parametrize("refusal", LEDGER_REFUSALS)
def test_a_ledger_refusal_is_a_result_and_the_worker_goes_on(
    tmp_path: Path, refusal: str, frame: dict[str, Any], sent: Sent
) -> None:
    script = [(LEDGER_REFUSALS[refusal], _error(refusal)), (200, WHO)]
    replies, seen, code, stderr, remaining, bearer = _play(tmp_path, [frame, {"op": "status"}], script)
    assert replies[1:] == [{"id": 1} | _refused(refusal), {"id": 2, "result": WHO}]
    assert seen == _requests(bearer, sent, STATUS_SENT)
    assert code == 0 and stderr == "" and remaining == []


def test_a_server_without_the_receipts_routes_is_refused_and_the_worker_goes_on(tmp_path: Path) -> None:
    """A server of an earlier release answers NOT_FOUND on the feed and on its mark."""
    missing = (404, _error("NOT_FOUND"))
    frames = [{"op": "receipts"}, {"op": "receipts_delivered", "receipts": [SECOND, FIRST]}, {"op": "status"}]
    replies, seen, code, stderr, remaining, bearer = _play(tmp_path, frames, [missing, missing, (200, WHO)])
    assert replies[1:] == [
        {"id": 1} | _refused("NOT_FOUND"), {"id": 2} | _refused("NOT_FOUND"), {"id": 3, "result": WHO},
    ]
    assert seen == _requests(bearer, FEED_SENT, MARK_SENT, STATUS_SENT)
    assert code == 0 and stderr == "" and remaining == []


@pytest.mark.parametrize("repeated", [False, True])
def test_a_cancel_ends_a_held_receipts_read_and_reaches_no_later_request(tmp_path: Path, repeated: bool) -> None:
    held = _Hold()
    script = [held, (200, WHO | {"delivered": [FIRST]}), (200, WHO | {"messages": [FIRST]}), FED]
    with _joined(tmp_path, script) as (process, server, directory):
        assert process.stdout is not None
        started = time.monotonic()
        _send(process, {"id": 1, "op": "receipts"})
        assert held.reached.wait(10)
        process.send_signal(signal.SIGUSR1)
        while repeated and not select.select([process.stdout], [], [], 0.005)[0]:
            process.send_signal(signal.SIGUSR1)
        assert _reply(process) == {"id": 1} | CANCELLED
        # A read that nobody cancels has the same answer, but not before its 2 s deadline.
        assert time.monotonic() - started < 2
        for index, frame, result in (
            (2, {"op": "receipts_delivered", "receipts": [SECOND, FIRST]}, {"delivered": [FIRST]}),
            (3, {"op": "pending"}, {"messages": [FIRST]}),
        ):
            # Late: the receipts request before it has its answer, or (the second time) a pending comes next.
            process.send_signal(signal.SIGUSR1)
            time.sleep(SIGNAL_PAUSE)
            assert _ask(process, {"id": index} | frame) == {"id": index, "result": result}
        assert _ask(process, {"id": 4, "op": "receipts"}) == {"id": 4, "result": {"receipts": [], "muted": False}}
        assert _finish(process, directory) == 0
        assert server.seen == _requests(server.bearer, FEED_SENT, MARK_SENT, PENDING_SENT, FEED_SENT)


def test_a_cancel_before_a_receipts_request_is_remembered_once_and_only_for_it(tmp_path: Path) -> None:
    with _joined(tmp_path, [FED, (200, WHO), (200, WHO), FED]) as (process, server, directory):
        for _ in range(3):
            process.send_signal(signal.SIGUSR1)
        time.sleep(SIGNAL_PAUSE)
        fed = {"result": {"receipts": [], "muted": False}}
        assert _ask(process, {"id": 1, "op": "receipts"}) == {"id": 1} | CANCELLED
        assert _ask(process, {"id": 2, "op": "receipts"}) == {"id": 2} | fed
        assert _ask(process, {"id": 3, "op": "status"}) == {"id": 3, "result": WHO}
        # After an answer to any other request the signal is remembered too, and that kind of request forgets it.
        process.send_signal(signal.SIGUSR1)
        time.sleep(SIGNAL_PAUSE)
        assert _ask(process, {"id": 4, "op": "status"}) == {"id": 4, "result": WHO}
        assert _ask(process, {"id": 5, "op": "receipts"}) == {"id": 5} | fed
        assert _finish(process, directory) == 0
        assert server.seen == _requests(server.bearer, FEED_SENT, STATUS_SENT, STATUS_SENT, FEED_SENT)


@pytest.mark.parametrize(("operation", "sent"), [("receipts", FEED_SENT), ("pending", PENDING_SENT)])
def test_sigterm_during_a_held_read_ends_the_worker(tmp_path: Path, operation: str, sent: Sent) -> None:
    """Both reads answer `refused` when their transport fails. A stop must not look like that."""
    held = _Hold()
    with _joined(tmp_path, [held]) as (process, server, directory):
        _send(process, {"id": 1, "op": operation})
        assert held.reached.wait(10)
        process.send_signal(signal.SIGTERM)
        reply = _reply(process)
        assert reply in [{"id": 1} | _error(code) for code in ("TRANSPORT_UNAVAILABLE", "REQUEST_UNCERTAIN")]
        assert process.wait(timeout=30) == 1  # stdin is still open
        assert _finish(process, directory) == 1
        assert server.seen == _requests(server.bearer, sent)


@pytest.mark.parametrize(
    ("frame", "sent"),
    [({"op": "receipts"}, FEED_SENT), ({"op": "receipts_delivered", "receipts": [SECOND, FIRST]}, MARK_SENT)],
)
def test_a_stalled_receipts_request_is_refused_at_its_deadline(
    tmp_path: Path, frame: dict[str, Any], sent: Sent
) -> None:
    with _joined(tmp_path, [_Hold(), (200, WHO)]) as (process, server, directory):
        started = time.monotonic()
        assert _ask(process, {"id": 1} | frame) == {"id": 1} | CANCELLED
        assert 2 <= time.monotonic() - started < 10
        assert _ask(process, {"id": 2, "op": "status"}) == {"id": 2, "result": WHO}
        assert _finish(process, directory) == 0
        assert server.seen == _requests(server.bearer, sent, STATUS_SENT)


@pytest.mark.parametrize(
    ("script", "expected", "sent"),
    [
        # The parent left during the first try: no repeat.
        ([_Hold((502, {})), _grant(*PAIR)], _error("REQUEST_UNCERTAIN"), [CLAIM_SENT]),
        # It left during the repeat: nobody can start the turn that the grant permits.
        ([(502, {}), _Hold(_grant(*PAIR)), DEFERRED], _refused("DELIVERY_BACKOFF"), [CLAIM_SENT] * 2 + [DEFER_SENT]),
    ],
)
def test_a_claim_whose_parent_closed_stdin_leaves_no_open_grant(
    tmp_path: Path, script: list[Any], expected: dict[str, Any], sent: list[Sent]
) -> None:
    with _joined(tmp_path, script) as (process, server, directory):
        _send(process, {"id": 1, **CLAIM, "budget_ms": 8000})
        held = next(step for step in script if isinstance(step, _Hold))
        assert held.reached.wait(10)
        assert process.stdin is not None and process.stderr is not None
        process.stdin.close()
        held.release.set()
        assert _reply(process) == {"id": 1} | expected
        assert process.wait(timeout=30) == (1 if "error" in expected else 0)
        assert process.stderr.read() == "" and list(directory.iterdir()) == []
        assert server.seen == _requests(server.bearer, *sent)


LEAVE = [
    pytest.param("eof", id="end-of-input"),
    pytest.param(signal.SIGTERM, id="SIGTERM"),
    pytest.param(signal.SIGINT, id="SIGINT"),
]


def _leave(process: subprocess.Popen[str], how: signal.Signals | str) -> None:
    if isinstance(how, signal.Signals):
        process.send_signal(how)
    else:
        assert process.stdin is not None
        process.stdin.close()


def _left(process: subprocess.Popen[str], directory: Path) -> list[dict[str, Any]]:
    """Wait for a worker whose parent left. Returns its last frames; nothing may be left on disk."""
    process.wait(timeout=30)
    assert process.stdout is not None and process.stderr is not None
    frames = [json.loads(line) for line in process.stdout.read().splitlines()]
    assert process.stderr.read() == "" and list(directory.iterdir()) == []
    return frames


def test_a_grant_whose_parent_left_during_the_claim_is_deferred_and_not_written(tmp_path: Path) -> None:
    """The parent leaves while the server still works on the claim, so nobody has shown the batch (#599)."""
    held = _Hold(_grant(*PAIR))
    with _joined(tmp_path, [held, DEFERRED]) as (process, server, directory):
        _send(process, {"id": 1} | CLAIM)
        assert held.reached.wait(10)
        _leave(process, "eof")
        held.release.set()
        assert _left(process, directory) == [] and process.returncode == 0
        assert server.seen == _requests(server.bearer, CLAIM_SENT, DEFER_SENT)


def test_a_worker_that_leaves_removes_its_record_once_before_it_settles(tmp_path: Path) -> None:
    """A retry of the join with the same boot identifier can write a new record while the old worker still settles."""
    claim, settle = _Hold(_grant(*PAIR)), _Hold(DEFERRED)
    with _joined(tmp_path, [claim, settle]) as (process, server, directory):
        _send(process, {"id": 1} | CLAIM)
        assert claim.reached.wait(10)
        _leave(process, "eof")
        claim.release.set()
        assert settle.reached.wait(10)
        assert list(directory.iterdir()) == []
        record = directory / f"{BOOT}.json"
        record.write_text("{}", encoding="utf-8")
        settle.release.set()
        assert process.wait(timeout=30) == 0
        assert record.exists()
        assert server.seen == _requests(server.bearer, CLAIM_SENT, DEFER_SENT)


def test_a_signal_during_a_claim_settles_nothing_because_no_attempt_is_known(tmp_path: Path) -> None:
    held = _Hold()
    with _joined(tmp_path, [held]) as (process, server, directory):
        _send(process, {"id": 1} | CLAIM)
        assert held.reached.wait(10)
        _leave(process, signal.SIGTERM)
        assert all("error" in frame for frame in _left(process, directory))
        assert server.seen == _requests(server.bearer, CLAIM_SENT)


@pytest.mark.parametrize("how", LEAVE[:2])
def test_a_grant_whose_parent_leaves_while_status_is_asked_is_deferred(
    tmp_path: Path, how: signal.Signals | str
) -> None:
    """An answer to `status` permits the hand-over, so a worker that settles by itself never gives one."""
    held = _Hold((200, WHO | {"muted": False}))
    with _joined(tmp_path, [_grant(*PAIR), held, DEFERRED]) as (process, server, directory):
        _ask(process, {"id": 1} | CLAIM)
        _send(process, {"id": 2, "op": "status"})
        assert held.reached.wait(10)
        _leave(process, how)
        if how == "eof":
            held.release.set()
        assert all("result" not in frame for frame in _left(process, directory))
        assert server.seen == _requests(server.bearer, CLAIM_SENT, STATUS_SENT, DEFER_SENT)


@pytest.mark.parametrize("how", LEAVE)
@pytest.mark.parametrize(
    ("frame", "step", "sent"),
    [
        # From the answer to `status` on, the parent may have shown the batch, and another offer could show it twice. A
        # parent that asks no `status` may have shown it as soon as it has the grant.
        pytest.param(None, None, None, id="grant-written"),
        pytest.param({"op": "status"}, (200, WHO | {"muted": False}), STATUS_SENT, id="status-answered"),
        pytest.param({"op": "status"}, (500, {}), STATUS_SENT, id="status-refused"),
        pytest.param(SETTLE, SETTLED, SETTLE_SENT, id="settled"),
        pytest.param(SETTLE, (409, {"error": {"code": "DELIVERY_CLOSED"}}), SETTLE_SENT, id="settle-refused"),
        pytest.param({"op": "heartbeat", "state": STATE}, BEAT, BEAT_SENT, id="another-request"),
    ],
)
def test_a_worker_settles_nothing_by_itself_once_the_batch_may_have_been_shown(
    tmp_path: Path, how: signal.Signals | str, frame: dict[str, Any] | None, step: Any, sent: Sent | None
) -> None:
    with _joined(tmp_path, [_grant(*PAIR), step]) as (process, server, directory):
        assert _ask(process, {"id": 1} | CLAIM) == {"id": 1, "result": PLAIN_GRANT}
        if frame is not None:
            assert "result" in _ask(process, {"id": 2} | frame)
        _leave(process, how)
        _left(process, directory)
        assert server.seen == _requests(server.bearer, CLAIM_SENT, *([] if sent is None else [sent]))


@pytest.mark.parametrize("how", LEAVE[:2])
@pytest.mark.parametrize(
    ("frame", "step", "sent"),
    [
        pytest.param({"op": "status"}, (200, WHO | {"muted": False}), STATUS_SENT, id="second-status"),
        pytest.param({"op": "heartbeat", "state": STATE}, BEAT, BEAT_SENT, id="status-after-another-request"),
    ],
)
def test_only_a_status_that_comes_next_after_the_grant_lets_the_worker_settle(
    tmp_path: Path, how: signal.Signals | str, frame: dict[str, Any], step: Any, sent: Sent
) -> None:
    held = _Hold((200, WHO | {"muted": False}))
    with _joined(tmp_path, [_grant(*PAIR), step, held]) as (process, server, directory):
        _ask(process, {"id": 1} | CLAIM)
        assert "result" in _ask(process, {"id": 2} | frame)
        _send(process, {"id": 3, "op": "status"})
        assert held.reached.wait(10)
        _leave(process, how)
        if how == "eof":
            held.release.set()
        _left(process, directory)
        assert server.seen == _requests(server.bearer, CLAIM_SENT, sent, STATUS_SENT)


def test_a_claim_without_a_dispatch_leaves_nothing_to_settle(tmp_path: Path) -> None:
    with _joined(tmp_path, [_grant(dispatch=False)]) as (process, server, directory):
        assert _ask(process, {"id": 1} | CLAIM)["result"]["dispatch"] is False
        assert _finish(process, directory) == 0
        assert server.seen == _requests(server.bearer, CLAIM_SENT)


def test_a_settlement_with_no_answer_is_sent_once_and_does_not_cost_the_end(tmp_path: Path) -> None:
    """A package sends SIGTERM 4 s after it closed the pipe, and SIGKILL 1 s after that. The end must fit before them,
    and a SIGTERM that comes while the settlement still waits must not take the end away."""
    claim, held = _Hold(_grant(*PAIR)), _Hold()
    with _joined(tmp_path, [claim, held]) as (process, server, directory):
        _send(process, {"id": 1} | CLAIM)
        assert claim.reached.wait(10)
        started = time.monotonic()
        _leave(process, "eof")
        claim.release.set()
        assert held.reached.wait(10)
        _leave(process, signal.SIGTERM)
        _left(process, directory)
        assert time.monotonic() - started < 4
        assert server.seen == _requests(server.bearer, CLAIM_SENT, DEFER_SENT)


def _small_files() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (40, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))


@pytest.mark.parametrize("existing", [None, b'{"partial":'])
def test_a_join_that_cannot_write_its_record_removes_only_a_record_that_it_created(
    tmp_path: Path, existing: bytes | None
) -> None:
    """A file size limit stands for the full disk (#600)."""
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    if existing is not None:
        record = directory / f"{BOOT}.json"
        record.touch(mode=0o600)
        record.write_bytes(existing)
    server = _ScriptedServer([])
    process = _start(directory, _small_files)
    try:
        code = "REQUEST_UNCERTAIN" if existing is None else "BINDING_FILE_INVALID"
        assert _ask(process, _join_frame(server.origin, directory)) == {"id": 0} | _error(code)
        assert process.wait(timeout=30) == 1 and server.seen == []
        assert [path.read_bytes() for path in directory.iterdir()] == ([] if existing is None else [existing])
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def test_a_parent_that_never_reads_stdout_cannot_hold_the_worker(tmp_path: Path) -> None:
    # An empty pending answer inside the back-off needs no request, so the replies overfill the 64 KiB pipe at once.
    script = [(200, WHO | {"messages": []})] * 20
    with _joined(tmp_path, script) as (process, server, directory):
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        with contextlib.suppress(OSError, AttributeError):  # a refusal keeps the default, which is 64 KiB on Linux
            fcntl.fcntl(process.stdout.fileno(), fcntl.F_SETPIPE_SZ, 64 * 1024)
        frames = "".join(json.dumps({"id": index, "op": "pending"}) + "\n" for index in range(1, 4001)).encode()
        stdin = process.stdin.fileno()

        def feed() -> None:
            view = memoryview(frames)
            with contextlib.suppress(OSError):  # the worker's exit ends the write
                while view:
                    view = view[os.write(stdin, view) :]

        started = time.monotonic()
        writer = threading.Thread(target=feed, daemon=True)
        writer.start()
        assert process.wait(timeout=60) == 1  # stdin stays open
        assert time.monotonic() - started >= 20
        writer.join(timeout=5)
        assert not writer.is_alive() and process.stderr.read() == "" and list(directory.iterdir()) == []
        assert server.seen[-1] == _requests(server.bearer)[-1]


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGINT, "closed stdout"])
def test_worker_shutdown_ends_instance_and_removes_binding_file(tmp_path: Path, how: signal.Signals | str) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([])
    process = _start(directory)
    try:
        _ask(process, _join_frame(server.origin, directory))
        if how == "closed stdout":
            assert process.stdout is not None and process.stdin is not None
            process.stdout.close()
            process.stdin.write(json.dumps({"id": 1, "op": "status"}) + "\n")
            process.stdin.flush()
        else:
            process.send_signal(how)
        assert process.wait(timeout=30) == 1
        assert [item["path"] for item in server.seen][-1] == "/v1/instance/end"
        assert list(directory.iterdir()) == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


OLD_TOKEN = "c" * 64
# A boot identifier with letters, so that its upper case is another file name.
OTHER = "abcdef00-0000-4000-8000-00000000000a"
RECORD = f"{BOOT}.json"


def _age(path: Path, seconds: int) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


def _record(path: Path, origin: str, *, mode: int = 0o600, age: int = 0, pad: int = 0, **changes: str) -> None:
    """A binding record as an earlier worker leaves it, `age` seconds old and followed by `pad` spaces."""
    data = {"native_session_id": "native", "boot_id": path.stem, "token": OLD_TOKEN, "server_origin": origin}
    path.write_text(json.dumps(data | changes) + " " * pad, encoding="utf-8")
    path.chmod(mode)
    _age(path, age)


def _record_link(directory: Path, origin: str) -> None:
    _record(directory / "target", origin, boot_id=BOOT)
    (directory / RECORD).symlink_to("target")


def _record_hard_link(directory: Path, origin: str) -> None:
    _record(directory / RECORD, origin)
    os.link(directory / RECORD, directory / "second-name")


def _files(directory: Path) -> dict[str, tuple[int, int, int, bytes | str | None]]:
    """Every entry of a directory: type and mode, links, mtime and the content or the target of a link."""
    found = {}
    for path in directory.iterdir():
        info = path.lstat()
        content = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        found[path.name] = (info.st_mode, info.st_nlink, info.st_mtime_ns, content)
    return found


@pytest.mark.parametrize(
    ("plant", "code"),
    [
        # A retry takes a record for 30 minutes, half of the age at which a sweep removes it.
        pytest.param(lambda d, o: _record(d / RECORD, o, age=2000), "STALE_INSTANCE", id="stale"),
        pytest.param(lambda d, o: _record(d / RECORD, o, native_session_id="other"), "BINDING_FILE_CONFLICT",
                     id="other-session"),
        pytest.param(lambda d, o: _record(d / RECORD, "http://127.0.0.1:1"), "BINDING_FILE_CONFLICT",
                     id="other-origin"),
        pytest.param(lambda d, o: _record(d / RECORD, o, boot_id=OTHER), "BINDING_FILE_CONFLICT", id="other-boot"),
        pytest.param(lambda d, o: _record(d / RECORD, o, mode=0o644), "BINDING_FILE_UNSAFE", id="mode-0644"),
        pytest.param(lambda d, o: _record(d / RECORD, o, mode=0o400), "BINDING_FILE_UNSAFE", id="mode-0400"),
        pytest.param(_record_hard_link, "BINDING_FILE_UNSAFE", id="hard-link"),
        pytest.param(lambda d, o: os.mkfifo(d / RECORD, 0o600), "BINDING_FILE_UNSAFE", id="fifo"),
        pytest.param(_record_link, "REQUEST_UNCERTAIN", id="symlink"),
        pytest.param(lambda d, o: (d / RECORD).symlink_to("nothing"), "REQUEST_UNCERTAIN", id="dangling-symlink"),
        pytest.param(lambda d, o: (d / RECORD).mkdir(mode=0o700), "REQUEST_UNCERTAIN", id="directory"),
        pytest.param(lambda d, o: _record(d / RECORD, o, pad=4096), "BINDING_FILE_INVALID", id="oversized"),
        pytest.param(lambda d, o: _record(d / RECORD, o, extra="x"), "BINDING_FILE_INVALID", id="extra-member"),
        pytest.param(lambda d, o: _record(d / RECORD, o, token="C" * 64), "UNAUTHENTICATED", id="bad-token"),
        pytest.param(lambda d, o: d.chmod(0o755), "BINDING_FILE_UNSAFE", id="directory-mode-0755"),
        pytest.param(lambda d, o: (d.parent / "link").symlink_to(d), "REQUEST_UNCERTAIN", id="directory-is-a-symlink"),
    ],
)
def test_a_join_refuses_an_unsafe_or_stale_record_and_changes_nothing(
    tmp_path: Path, plant: Callable[[Path, str], object], code: str
) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([])
    # The record of a dead process: only a join that succeeds sweeps it.
    _record(directory / f"{OTHER}.json", server.origin, age=7200)
    plant(directory, server.origin)
    link = tmp_path / "link"
    before = _files(directory)
    process = _start(directory)
    try:
        reply = _ask(process, _join_frame(server.origin, link if link.is_symlink() else directory))
        assert reply == {"id": 0} | _error(code)
        assert process.communicate(timeout=30) == ("", "") and process.returncode == 1
        assert server.seen == [] and _files(directory) == before
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def _allow(path: Path) -> None:
    """Add an entry to a macOS access list and prove that it is there. The mode does not change."""
    subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(path)], check=True)
    listing = subprocess.run(["/bin/ls", "-lde", str(path)], check=True, capture_output=True, text=True).stdout
    assert "group:everyone allow" in listing


def _replace_with_link(config: Path) -> None:
    config.rename(config.with_name("target"))
    config.symlink_to("target")


# What is wrong with the files that a join names. A plan that returns text or a number names it as the config file.
UNSAFE_FILES = [
    pytest.param(lambda config, state: _allow(config), "CONFIG_FILE_UNSAFE", id="config-that-a-list-opens"),
    pytest.param(lambda config, state: config.chmod(0o640), "CONFIG_FILE_UNSAFE", id="config-mode-0640"),
    pytest.param(lambda config, state: os.link(config, config.with_name("second")), "CONFIG_FILE_UNSAFE",
                 id="config-hard-link"),
    pytest.param(lambda config, state: _replace_with_link(config), "CONFIG_FILE_UNSAFE", id="config-link"),
    pytest.param(lambda config, state: config.unlink(), "CONFIG_FILE_UNSAFE", id="config-missing"),
    pytest.param(lambda config, state: "chat.json", "CONFIG_FILE_UNSAFE", id="config-relative"),
    pytest.param(lambda config, state: "", "CONFIG_FILE_UNSAFE", id="config-not-named"),
    pytest.param(lambda config, state: 7, "CONFIG_FILE_UNSAFE", id="config-not-text"),
    pytest.param(lambda config, state: _allow(state), "BINDING_FILE_UNSAFE", id="directory-that-a-list-opens"),
] if MACOS else [
    pytest.param(lambda config, state: None, "INVALID_REQUEST", id="config-where-no-worker-checks-it"),
]


@pytest.mark.parametrize(("plant", "code"), UNSAFE_FILES)
def test_a_join_checks_the_files_that_it_names_before_it_sends_anything(
    tmp_path: Path, plant: Callable[[Path, Path], Any], code: str
) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([])
    config = _config_file(directory)
    named = plant(config, directory)
    frame = _join_frame(server.origin, directory, config_file=str(config) if named is None else named)
    if named == "":
        del frame["config_file"]
    process = _start(directory)
    try:
        assert _ask(process, frame) == {"id": 0} | _error(code)
        assert process.communicate(timeout=30) == ("", "") and process.returncode == 1
        assert server.seen == [] and list(directory.iterdir()) == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def test_a_retry_of_a_boot_takes_the_secret_of_its_record_and_refreshes_it(tmp_path: Path) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([(200, WHO)])
    record = directory / RECORD
    _record(record, server.origin, age=1500)
    before = _files(directory)[RECORD]
    process = _start(directory)
    try:
        reply = _ask(process, _join_frame(server.origin, directory))
        assert reply["result"]["instance_file"] == str(record)
        after = _files(directory)
        assert list(after) == [RECORD] and after[RECORD][3] == before[3]
        assert after[RECORD][2] > before[2]
        assert _finish(process, directory) == 0
        assert server.seen == _requests(OLD_TOKEN)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def _sibling(name: str, age: int = 7200, **record: Any) -> Callable[[Path, str], None]:
    return lambda directory, origin: _record(directory / name, origin, age=age, **record)


def _old(name: str, create: Callable[[Path], object]) -> Callable[[Path, str], None]:
    def plant(directory: Path, _origin: str) -> None:
        create(directory / name)
        _age(directory / name, 7200)

    return plant


def _old_hard_link(directory: Path, origin: str) -> None:
    _record(directory / f"{OTHER}.json", origin, age=7200)
    os.link(directory / f"{OTHER}.json", directory / "second-name")


@pytest.mark.parametrize(
    ("plant", "removed"),
    [
        pytest.param(_sibling(f"{OTHER}.json"), [f"{OTHER}.json"], id="dead-process"),
        # A record says that its process lives by its age alone.
        pytest.param(_sibling(f"{OTHER}.json", age=3000), [], id="live-process"),
        pytest.param(_sibling(f"{OTHER}.json", mode=0o644), [f"{OTHER}.json"], id="stale-wrong-mode"),
        pytest.param(_sibling(f"{OTHER}.json", pad=8192), [f"{OTHER}.json"], id="stale-oversized"),
        pytest.param(_old(f"{OTHER}.json", lambda path: path.write_text("{", encoding="utf-8")), [f"{OTHER}.json"],
                     id="stale-malformed"),
        pytest.param(_old_hard_link, [f"{OTHER}.json"], id="stale-hard-link"),
        pytest.param(_old(f"{OTHER}.json", lambda path: path.symlink_to("nothing")), [], id="symlink"),
        pytest.param(_old(f"{OTHER}.json", lambda path: path.mkdir(mode=0o700)), [], id="directory"),
        pytest.param(_old(f"{OTHER}.json", lambda path: os.mkfifo(path, 0o600)), [], id="fifo"),
        pytest.param(_sibling("notes.txt"), [], id="unrelated-name"),
        pytest.param(_sibling(OTHER), [], id="no-suffix"),
        pytest.param(_sibling(f"{OTHER}.json.tmp"), [], id="second-suffix"),
        pytest.param(_sibling(f"{OTHER.upper()}.json"), [], id="upper-case"),
        pytest.param(_sibling(f"{OTHER.replace('-', '')}.json"), [], id="no-hyphens"),
    ],
)
def test_a_join_sweeps_only_stale_records_of_other_boots(
    tmp_path: Path, plant: Callable[[Path, str], None], removed: list[str]
) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([(200, WHO)])
    plant(directory, server.origin)
    before = _files(directory)
    process = _start(directory)
    try:
        assert "result" in _ask(process, _join_frame(server.origin, directory))
        # The sweep follows the join answer and ends before the next request is read.
        assert _ask(process, {"id": 1, "op": "status"}) == {"id": 1, "result": WHO}
        after = _files(directory)
        assert RECORD in after
        del after[RECORD]
        assert sorted(before.keys() - after.keys()) == removed and after.keys() <= before.keys()
        # A link count falls when the other name of a hard link goes, so it is left out.
        assert all((mode, mtime, content) == (before[name][0], before[name][2], before[name][3])
                   for name, (mode, _, mtime, content) in after.items())
        assert process.communicate(timeout=30) == ("", "") and process.returncode == 0
        assert _files(directory).keys() == after.keys()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()
