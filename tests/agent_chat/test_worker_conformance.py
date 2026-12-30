"""Language-neutral black-box conformance tests for the instance worker frame protocol.

Defaults to `python -I -m agent_chat.instance_worker`. Set `AGENT_CHAT_WORKER_CMD` to run the same suite against any
compatible worker executable without changing these tests.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
IDS = [f"00000000-0000-4000-8000-{number:012d}" for number in range(10)]
SESSION, INSTANCE, ROOM, ATTEMPT, FIRST, SECOND, KEY, SENDER, THREAD, BOOT = IDS
WHO = {"session_id": SESSION, "instance_id": INSTANCE}
HOST_TOKEN = "a" * 64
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


def _worker_cmd() -> list[str]:
    override = os.environ.get("AGENT_CHAT_WORKER_CMD")
    return shlex.split(override) if override else [sys.executable, "-I", "-m", "agent_chat.instance_worker"]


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


PAIR = (_msg(FIRST, BODY), _msg(SECOND, "ż" * 5000, session_id=None))
# The keys of a join result without names. The header and name keys are literals: they are the wire contract.
JOIN_KEYS = {"session_id", "instance_id", "room_id", "host", "harness", "instance_file", "capabilities"}
NAMES = {
    "room_slug": "synthetic-room", "room_label": "Synthetic room ż",
    "session_label": "claude@synthetic/native", "session_title": "Title ż \"q\" \u2028\n",
}


class _ScriptedServer(ThreadingHTTPServer):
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
                    status, reply = (200, WHO | {"note": srv.bearer.upper()}) if step == "reflect" else step
                srv.seen.append({
                    "method": self.command, "path": self.path, "body": body,
                    "connection_key_digest": self.headers.get("Agent-Chat-Connection-Key-Digest"),
                    "idempotency_key": self.headers.get("Idempotency-Key"),
                    "join_names": self.headers.get("Agent-Chat-Join-Names"),
                })
                data = json.dumps(reply).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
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


def _join_frame(origin: str, target_dir: Path, **overrides: Any) -> dict[str, Any]:
    return {
        "id": 0, "op": "join", "enabled": True, "directory": str(target_dir), "native_session_id": "native",
        "boot_id": BOOT, "server_origin": origin, "host_token": HOST_TOKEN, "harness": "claude",
        "connection_key_hash": CONN_DIGEST,
    } | overrides


def _start(directory: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(
        _worker_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=ROOT, env={},
    )


def _ask(process: subprocess.Popen[str], frame: dict[str, Any] | str) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    raw = frame if isinstance(frame, str) else json.dumps(frame)
    process.stdin.write(raw + "\n")
    process.stdin.flush()
    line = process.stdout.readline()
    assert line.endswith("\n"), f"worker exited before reply for {raw!r}"
    return json.loads(line)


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


def test_join_creates_private_binding_redacts_host_token_and_cleans_up_on_eof(tmp_path: Path) -> None:
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([_grant(_msg(FIRST, f"h-{HOST_TOKEN}"), _msg(SECOND, "ok"))], join_host="synthetic-host")
    process = _start(directory)
    try:
        joined = _ask(process, _join_frame(server.origin, directory))
        assert joined["id"] == 0 and joined["result"]["host"] == "synthetic-host"
        assert HOST_TOKEN not in json.dumps(joined)
        assert {"receipts-cancel", "claim-budget"} <= set(joined["result"]["capabilities"])
        claimed = _ask(process, {"id": 1, **CLAIM, "bodies": True})
        assert HOST_TOKEN not in json.dumps(claimed)
        assert claimed["result"]["messages"][0]["body"] == "h-[REDACTED]"
        record_path = Path(joined["result"]["instance_file"])
        assert record_path.stat().st_mode & 0o777 == 0o600
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["token"] != HOST_TOKEN and len(record["token"]) == 64
        assert "connection_key_hash" not in json.dumps(record) and CONN_DIGEST not in json.dumps(record)
        assert server.seen[0]["path"] == "/v1/sessions"
        assert server.seen[0]["connection_key_digest"] == CONN_DIGEST
        assert "connection_key_hash" not in server.seen[0]["body"]
        assert len(server.seen[0]["body"]["instance_token_hash"]) == 64
        assert process.stdin is not None and process.stderr is not None
        process.stdin.close()
        assert process.wait(timeout=30) == 0 and process.stderr.read() == ""
        assert [item["path"] for item in server.seen] == [
            "/v1/sessions", "/v1/instance/deliveries/claim", "/v1/instance/end",
        ]
        assert list(directory.iterdir()) == []
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


def _join_once(tmp_path: Path, join_extra: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], int, str]:
    """One join and, when it succeeds, EOF. Returns the reply, the requests, the exit code and stderr."""
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    server = _ScriptedServer([], join_extra=join_extra)
    process = _start(directory)
    try:
        reply = _ask(process, _join_frame(server.origin, directory))
        assert process.stdin is not None and process.stderr is not None
        process.stdin.close()
        code = process.wait(timeout=30)
        return reply, server.seen, code, process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        server.close()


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
    ("name", "frames", "script", "expected_kind", "expected_code", "expected_paths"),
    [
        ("heartbeat_ok", [{"op": "heartbeat", "state": STATE}], [BEAT], "result", None, ["/v1/instance/heartbeat"]),
        ("heartbeat_503_soft", [{"op": "heartbeat", "state": STATE}], [(503, {})], "refused", "REQUEST_UNCERTAIN",
         ["/v1/instance/heartbeat"]),
        ("heartbeat_201", [{"op": "heartbeat", "state": STATE}], [(201, WHO)], "error", "INVALID_RESPONSE",
         ["/v1/instance/heartbeat"]),
        ("heartbeat_extra", [{"op": "heartbeat", "state": STATE | {"x": 1}}], [], "error", "INVALID_REQUEST", []),
        ("pending_backoff", [{"op": "pending"}, {"op": "pending"}], [(200, WHO | {"messages": []})], "result", None,
         ["/v1/instance/deliveries/pending"]),
        ("pending_sizes", [{"op": "pending", "bodies": True}],
         [(200, WHO | {"messages": [FIRST], "sizes": {FIRST: 9}, "retry": True})], "result", None,
         ["/v1/instance/deliveries/pending"]),
        ("pending_bad_sizes", [{"op": "pending", "bodies": True}],
         [(200, WHO | {"messages": [FIRST], "sizes": {FIRST: True}, "retry": True})], "error", "INVALID_RESPONSE",
         ["/v1/instance/deliveries/pending"]),
        ("pending_dupes", [{"op": "pending"}], [(200, WHO | {"messages": [FIRST, FIRST]})], "error",
         "INVALID_RESPONSE", ["/v1/instance/deliveries/pending"]),
        ("pending_wrong_binding", [{"op": "pending"}],
         [(200, {"messages": [], "session_id": SESSION, "instance_id": KEY})], "error", "INVALID_RESPONSE",
         ["/v1/instance/deliveries/pending"]),
        ("pending_403_soft", [{"op": "pending"}], [(403, {"error": {"code": "DELIVERY_DISABLED"}})], "refused",
         "DELIVERY_DISABLED", ["/v1/instance/deliveries/pending"]),
        ("pending_400_fatal", [{"op": "pending"}], [(400, {"error": {"code": "DELIVERY_DISABLED"}})], "error",
         "HTTP_REFUSED", ["/v1/instance/deliveries/pending"]),
        ("claim_plain", [CLAIM], [_grant(*PAIR)], "result", None, ["/v1/instance/deliveries/claim"]),
        ("claim_bodies", [CLAIM | {"bodies": True}], [_grant(*PAIR)], "result", None,
         ["/v1/instance/deliveries/claim"]),
        ("claim_short", [CLAIM], [_grant(PAIR[0])], "error", "REQUEST_UNCERTAIN", ["/v1/instance/deliveries/claim"]),
        ("claim_too_long", [CLAIM], [_grant(*PAIR, expires="2026-01-02T03:04:35.000001Z")], "error",
         "REQUEST_UNCERTAIN", ["/v1/instance/deliveries/claim"]),
        ("claim_naive_ts", [CLAIM], [_grant(*PAIR, admitted="2026-01-02T03:04:05")], "error", "REQUEST_UNCERTAIN",
         ["/v1/instance/deliveries/claim"]),
        ("claim_replayed", [CLAIM], [_grant(dispatch=False)], "result", None, ["/v1/instance/deliveries/claim"]),
        ("claim_retry_grant", [CLAIM | {"budget_ms": 8000}], [(502, {}), _grant(*PAIR)], "result", None,
         ["/v1/instance/deliveries/claim"] * 2),
        ("claim_retry_replayed", [CLAIM | {"budget_ms": 8000}],
         [(502, {}), _grant(dispatch=False), (200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "unknown"})],
         "refused", "DELIVERY_BACKOFF",
         ["/v1/instance/deliveries/claim"] * 2 + [f"/v1/instance/deliveries/{ATTEMPT}/result"]),
        ("claim_bad_budget", [CLAIM | {"budget_ms": 1.0}], [], "error", "INVALID_REQUEST", []),
        ("claim_empty_ids", [CLAIM | {"messages": []}], [], "error", "INVALID_REQUEST", []),
        ("settle_ok", [SETTLE], [(200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "busy"})], "result",
         None, [f"/v1/instance/deliveries/{ATTEMPT}/result"]),
        ("settle_retry", [SETTLE], [(503, {}), (200, WHO | {"id": ATTEMPT, "outcome": "deferred", "reason": "busy"})],
         "result", None, [f"/v1/instance/deliveries/{ATTEMPT}/result"] * 2),
        ("settle_bad_pair", [SETTLE | {"result": {"outcome": "handed", "reason": "busy"}}], [], "error",
         "INVALID_REQUEST", []),
        ("settle_closed_soft", [SETTLE], [(409, {"error": {"code": "DELIVERY_CLOSED"}})], "refused",
         "DELIVERY_CLOSED", [f"/v1/instance/deliveries/{ATTEMPT}/result"]),
        ("receipts_ok", [{"op": "receipts"}], [(200, WHO | {"receipts": [RECEIPT], "muted": True})], "result", None,
         ["/v1/instance/receipts/feed"]),
        ("receipts_bad_host", [{"op": "receipts"}],
         [(200, WHO | {"receipts": [RECEIPT | {"recipient_host": "A"}], "muted": True})],
         "refused", "INVALID_RESPONSE", ["/v1/instance/receipts/feed"]),
        ("receipts_marked", [{"op": "receipts_delivered", "receipts": [SECOND, FIRST, FIRST]}],
         [(200, WHO | {"delivered": [FIRST]})], "result", None, ["/v1/instance/receipts/feed/delivered"]),
        ("receipts_unasked", [{"op": "receipts_delivered", "receipts": [FIRST]}], [(200, WHO | {"delivered": [KEY]})],
         "refused", "REQUEST_UNCERTAIN", ["/v1/instance/receipts/feed/delivered"]),
        ("status_500", [{"op": "status"}], [(500, {})], "error", "SERVICE_UNAVAILABLE", ["/v1/instance/status"]),
        ("status_redirect", [{"op": "status"}], [(302, {})], "error", "REDIRECT_REFUSED", ["/v1/instance/status"]),
        ("status_reflects_bearer", [{"op": "status"}], ["reflect"], "result", None, ["/v1/instance/status"]),
        ("end_ok", [{"op": "end"}], [(200, WHO)], "result", None, []),
        ("end_stale", [{"op": "end"}], [(409, {"error": {"code": "STALE_INSTANCE"}})] * 2, "error", "STALE_INSTANCE",
         ["/v1/instance/end"]),
        ("unknown_op", [{"op": "nothing"}], [], "error", "INVALID_REQUEST", []),
        ("wrong_id", [{"id": 9, "op": "status"}], [], "error", "INVALID_REQUEST", []),
        ("not_object", ["[]"], [], "error", "INVALID_REQUEST", []),
        ("invalid_json", ["{"], [], "error", "INVALID_REQUEST", []),
    ],
)
def test_worker_frame_conformance_cases(
    tmp_path: Path, name: str, frames: list[dict[str, Any] | str], script: list[Any],
    expected_kind: str, expected_code: str | None, expected_paths: list[str],
) -> None:
    replies, seen, code, stderr, remaining, bearer = _play(tmp_path, frames, script)
    assert stderr == "" and remaining == []
    last = replies[-1]
    assert last["id"] == len(frames) or (expected_kind == "error" and last["id"] == len(replies) - 1)
    assert [item["path"] for item in seen[1:-1]] == expected_paths, name
    assert seen[0]["path"] == "/v1/sessions" and seen[-1]["path"] == "/v1/instance/end"
    if expected_kind == "error":
        assert code == 1 and last["error"] == {"code": expected_code}
    elif expected_kind == "refused":
        assert code == 0 and last["result"] == {"refused": expected_code}
    else:
        assert code == 0 and "result" in last and "refused" not in last["result"]
    if name == "claim_plain":
        assert all("body" not in row and "extra" not in row for row in last["result"]["messages"])
    if name == "claim_bodies":
        msgs = {row["id"]: row for row in last["result"]["messages"]}
        assert msgs[FIRST]["body"] == BODY and msgs[FIRST]["body_truncated"] is False
        assert msgs[SECOND]["body_truncated"] is True and msgs[SECOND]["sender_session_id"] is None
    if name == "receipts_ok":
        assert "extra" not in last["result"]["receipts"][0] and last["result"]["muted"] is True
    if name == "status_reflects_bearer":
        assert bearer and bearer not in json.dumps(last) and bearer.upper() not in json.dumps(last)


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
