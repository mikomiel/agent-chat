"""A claim that gets no answer is sent again (#184), against the real client, a synthetic peer and the real service.

`tests/agent_chat/test_instance_worker.py` scripts the client and the clock. These tests script neither. The synthetic
peer answers the claim route with what a faulty network or service sends, and records the bytes it reads. The service
tests put a boundary in front of the real service that can lose the answer to a claim that committed, refuse a claim
before it commits, and hold a request for as long as a test needs; a real worker process talks to it, and the database
shows what the service recorded.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from agent_chat import instance_client, instance_worker
from agent_chat.instance_file import InstanceSecret
from agent_chat.models import BACKOFF_SECONDS, HTTP_ERROR_STATUS, LEASE_SECONDS, ChatError
from agent_chat.storage import connect

ROOT = Path(__file__).resolve().parents[2]
CLAIM = "/v1/instance/deliveries/claim"
HEARTBEAT_STATE = {"native_state": "idle", "stopped": False, "plan_mode": False}
DEFERRED = {"outcome": "deferred", "reason": "unknown"}


def _body(messages: list[str]) -> bytes:
    """The claim body the client writes: the messages are sorted, and the JSON has the standard library's spacing."""
    return json.dumps({"messages": sorted(messages)}).encode()


# ---------------------------------------------------------------------------------------------------------------
# A synthetic peer. It answers the claim route from a script and echoes a settlement, and records every request.
# ---------------------------------------------------------------------------------------------------------------

Step = Callable[["_Peer", BaseHTTPRequestHandler, SimpleNamespace], None]


def _reply(handler: BaseHTTPRequestHandler, status: int, data: bytes, content_type: str = "application/json") -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _envelope(code: str) -> bytes:
    """The service's error body."""
    return json.dumps({"error": {"code": code, "message": code}}).encode()


def _status(status: int, data: bytes, content_type: str = "application/json") -> Step:
    return lambda _peer, handler, _request: _reply(handler, status, data, content_type)


def _refusal(code: str) -> Step:
    return _status(HTTP_ERROR_STATUS[code], _envelope(code))


def _cut(_peer: _Peer, handler: BaseHTTPRequestHandler, _request: SimpleNamespace) -> None:
    """The connection ends after the request was read, with no reply."""
    handler.connection.shutdown(socket.SHUT_RDWR)
    handler.close_connection = True


def _raw(data: bytes) -> Step:
    """Bytes written as they are, then the connection ends: a reply that the peer cuts short."""

    def step(_peer: _Peer, handler: BaseHTTPRequestHandler, _request: SimpleNamespace) -> None:
        handler.wfile.write(data)
        handler.wfile.flush()
        handler.connection.shutdown(socket.SHUT_WR)
        handler.close_connection = True

    return step


def _hold(peer: _Peer, _handler: BaseHTTPRequestHandler, _request: SimpleNamespace) -> None:
    """The request is read and never answered, until the peer is closed."""
    peer.release.wait(30)


def _granting(*, dispatch: bool) -> Step:
    """A grant the client accepts. With `dispatch` false it is the recorded attempt of a repeat, with no messages."""

    def step(peer: _Peer, handler: BaseHTTPRequestHandler, request: SimpleNamespace) -> None:
        now = datetime.now(UTC)
        rows = [
            {"id": message, "room_id": str(uuid4()), "history_after": "7", "kind": "question"}
            for message in json.loads(request.body)["messages"]
        ]
        reply = {
            "dispatch": dispatch,
            "attempt": {
                "id": str(peer.attempt),
                "instance_id": str(peer.instance_id),
                "admitted_at": now.isoformat(),
                "expires_at": (now + timedelta(seconds=20)).isoformat(),
                "outcome": None,
            },
            "messages": rows if dispatch else [],
        }
        _reply(handler, 200, json.dumps(reply).encode())

    return step


GRANTED_RESERVATION_MS = 20_000  # what `_granting` counts, from its admission of the try that it answers
MIN_RESERVATION_MS = 500  # a parent hands a grant on only with more than this left (the constant of each integration)


class _Peer:
    """A synthetic HTTP peer. `steps` answer the claim POSTs in order, and the last answers every later one.

    With `listening` false the port is bound and nothing listens, so a connection is refused until `listen`. `refuse`
    does the same to a peer that listens: it is the server that goes away between two tries.
    """

    def __init__(self, steps: list[Step], *, listening: bool = True) -> None:
        self.steps = steps
        self.instance_id, self.attempt = uuid4(), uuid4()
        self.requests: list[SimpleNamespace] = []
        self.release = threading.Event()
        self.holder: socket.socket | None = None
        peer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                request = SimpleNamespace(path=self.path, key=self.headers.get("Idempotency-Key"), body=body)
                peer.requests.append(request)
                if self.path.endswith("/result"):  # a settlement: the service answers with the outcome it recorded
                    echo = {"instance_id": str(peer.instance_id), "id": self.path.split("/")[-2], **json.loads(body)}
                    _reply(self, 200, json.dumps(echo).encode())
                else:
                    peer.steps[min(len(peer.claims), len(peer.steps)) - 1](peer, self, request)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False)
        self.server.server_bind()
        self.port = self.server.server_address[1]
        self.thread: threading.Thread | None = None
        if listening:
            self.listen()

    @property
    def claims(self) -> list[SimpleNamespace]:
        return [request for request in self.requests if request.path == CLAIM]

    @property
    def settles(self) -> list[SimpleNamespace]:
        return [request for request in self.requests if request.path.endswith("/result")]

    def listen(self) -> None:
        if self.thread is None:
            self.server.server_activate()
            self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
            self.thread.start()

    def refuse(self) -> None:
        """Stop serving and keep the port bound, so that a connection is refused from now on, and no other listener
        can take the port while a test runs."""
        self.close()
        self.holder = socket.socket()
        self.holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.holder.bind(("127.0.0.1", self.port))

    def close(self) -> None:
        self.release.set()
        if self.thread is not None:
            self.server.shutdown()
            self.thread.join(timeout=3)
        self.server.server_close()
        if self.holder is not None:
            self.holder.close()

    def instance(self) -> instance_client.JoinedInstance:
        """A joined instance the way the worker holds one: its client connects only to the pinned address."""
        pinned = ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", self.port)),)
        return instance_client.JoinedInstance(
            InstanceSecret("synthetic-native", uuid4(), "1" * 64, f"http://127.0.0.1:{self.port}"),
            uuid4(), self.instance_id, uuid4(), "synthetic-host", "pi", addresses=pinned,
        )


@pytest.fixture
def peers() -> Iterator[Callable[..., _Peer]]:
    made: list[_Peer] = []

    def make(*steps: Step, listening: bool = True) -> _Peer:
        peer = _Peer(list(steps), listening=listening)
        made.append(peer)
        return peer

    try:
        yield make
    finally:
        for peer in made:
            peer.close()


def _claim(
    instance: instance_client.JoinedInstance,
    key: Any,
    messages: list[str],
    stopping: Callable[[], bool] = lambda: False,
    **extra: Any,
) -> dict[str, Any]:
    frame = {"id": 1, "op": "claim", "key": str(key), "messages": messages, **extra}
    return instance_worker._delivery(instance, frame, stopping)


UNANSWERED = {
    "503 from the service": _status(503, _envelope("DATABASE_UNAVAILABLE")),
    "502 from a proxy": _status(502, b"Bad Gateway", "text/plain"),
    "connection cut after the request": _cut,
    "status line cut short": _raw(b"HTTP/1.1 20"),
}


@pytest.mark.parametrize("failure", UNANSWERED)
def test_a_claim_that_got_no_answer_is_sent_again_with_the_same_key_and_the_same_bytes(
    peers: Callable[..., _Peer], failure: str
) -> None:
    peer = peers(UNANSWERED[failure], _granting(dispatch=True))
    key, messages = uuid4(), [str(uuid4()), str(uuid4())]
    grant = _claim(peer.instance(), key, messages, bodies=False)
    # The first try committed nothing that the worker knows of: the repeat is an ordinary claim, and its grant goes to
    # the parent as it would have on the first try.
    assert grant["dispatch"] is True and [row["id"] for row in grant["messages"]] == sorted(messages)
    assert [(call.key, call.body) for call in peer.claims] == [(str(key), _body(messages))] * 2
    assert peer.settles == []


def test_a_claim_whose_connection_was_refused_is_sent_again_with_the_same_key_and_the_same_bytes(
    peers: Callable[..., _Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = peers(_granting(dispatch=True), listening=False)
    real_sleep = instance_worker.sleep

    def pause(seconds: float) -> None:
        # The first try was refused, because nothing listened. The peer answers from here on.
        peer.listen()
        real_sleep(seconds)

    monkeypatch.setattr(instance_worker, "sleep", pause)
    key, messages = uuid4(), [str(uuid4())]
    grant = _claim(peer.instance(), key, messages)
    assert grant["dispatch"] is True
    assert [(call.key, call.body) for call in peer.claims] == [(str(key), _body(messages))]


def test_a_grant_on_a_repeat_carries_the_reservation_counted_from_the_receipt_of_the_claim(
    peers: Callable[..., _Peer],
) -> None:
    """The peer counts its reservation from its admission of the third try. A parent counts it from before it sent
    its claim, and would find the reservation shorter by all the time that the first two tries took. The worker adds
    what went by before the granted try was sent: at least the two pauses, and at most the time until the peer got
    that try. The peer answers it 0.3 s later, which a count to the answer would add."""
    granting = _granting(dispatch=True)
    arrived: list[float] = []

    def slowly(peer: _Peer, handler: BaseHTTPRequestHandler, request: SimpleNamespace) -> None:
        arrived.append(time.monotonic())
        time.sleep(0.3)
        granting(peer, handler, request)

    peer = peers(_cut, _status(503, _envelope("DATABASE_UNAVAILABLE")), slowly)
    started = time.monotonic()
    grant = _claim(peer.instance(), uuid4(), [str(uuid4())])
    assert grant["dispatch"] is True and len(peer.claims) == 3 and len(arrived) == 1
    added_ms = grant["reservation_ms"] - GRANTED_RESERVATION_MS
    assert 2 * instance_worker.SETTLE_PAUSE_SECONDS * 1000 <= added_ms <= (arrived[0] - started) * 1000


def test_a_grant_on_the_first_try_keeps_the_reservation_that_the_peer_counted(peers: Callable[..., _Peer]) -> None:
    # The control. Nothing went by before the try that was granted, so nothing is added.
    peer = peers(_granting(dispatch=True))
    grant = _claim(peer.instance(), uuid4(), [str(uuid4())])
    assert (grant["dispatch"], grant["reservation_ms"]) == (True, GRANTED_RESERVATION_MS)
    assert len(peer.claims) == 1


def test_a_replay_that_is_handed_on_keeps_the_reservation_that_the_peer_counted(peers: Callable[..., _Peer]) -> None:
    # The control. A replay holds no permission to start a turn, and the parent that holds the grant counts its own
    # reservation. The worker hands the answer on unchanged, after a try with no answer and a pause.
    peer = peers(_cut, _granting(dispatch=False))
    frame = {"id": 1, "op": "claim", "key": str(uuid4()), "messages": [str(uuid4())]}
    answer = instance_worker._delivery(peer.instance(), frame, lambda: False, handed=str(peer.attempt))
    assert answer == {
        "dispatch": False, "attempt_id": str(peer.attempt), "reservation_ms": GRANTED_RESERVATION_MS, "messages": [],
    }
    assert len(peer.claims) == 2 and peer.settles == []


def test_a_replayed_grant_is_settled_deferred_with_the_same_key_and_never_handed_on(
    peers: Callable[..., _Peer],
) -> None:
    peer = peers(_cut, _granting(dispatch=False))
    key, messages = uuid4(), [str(uuid4())]
    assert _claim(peer.instance(), key, messages) == {"refused": "DELIVERY_BACKOFF"}
    assert [(call.key, call.body) for call in peer.claims] == [(str(key), _body(messages))] * 2
    assert [(call.path, call.body) for call in peer.settles] == [
        (f"/v1/instance/deliveries/{peer.attempt}/result", json.dumps(DEFERRED).encode())
    ]


def test_a_dispatch_false_on_the_first_try_is_handed_on_and_settled_by_nobody(peers: Callable[..., _Peer]) -> None:
    # A parent that reused a key: the recorded attempt, with no messages. No try had gone unanswered.
    peer = peers(_granting(dispatch=False))
    grant = _claim(peer.instance(), uuid4(), [str(uuid4())])
    assert (grant["dispatch"], grant["messages"], grant["attempt_id"]) == (False, [], str(peer.attempt))
    assert len(peer.claims) == 1 and peer.settles == []


NOT_REPEATED = {
    "a redirect": _raw(b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 0\r\n\r\n"),
    "a proxy's HTML 403": _status(403, b"<html><body>Forbidden</body></html>", "text/html"),
    "a 4xx with a code the client does not know": _status(409, _envelope("SYNTHETIC_UNKNOWN")),
    "a status above every 5xx": _status(600, _envelope("DATABASE_UNAVAILABLE")),
    "a 200 whose body is cut short": _raw(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 64\r\n\r\n{"
    ),
    "a 200 that is not a grant": _status(200, b"{}"),
}


@pytest.mark.parametrize("reply", NOT_REPEATED)
def test_a_claim_reply_below_500_is_never_sent_again_even_when_the_client_cannot_accept_it(
    peers: Callable[..., _Peer], reply: str
) -> None:
    # The service sends a status below 500 only once a claim is committed or definitely refused, so each of these is
    # an answer. The client gives it the code of a request that may have been sent, and does not mark it unanswered.
    peer = peers(NOT_REPEATED[reply], _granting(dispatch=True))
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())])
    assert (caught.value.code, caught.value.unanswered) == ("REQUEST_UNCERTAIN", False)
    assert len(peer.claims) == 1


@pytest.mark.parametrize("first", ["answered", "no answer before"])
@pytest.mark.parametrize(
    "code",
    ["DELIVERY_BACKOFF", "DELIVERY_IN_FLIGHT", "WAKE_LIMIT", "STALE_INSTANCE", "IDEMPOTENCY_CONFLICT"],
)
def test_a_definite_refusal_of_a_claim_is_not_sent_again_and_is_request_uncertain_after_a_try_with_no_answer(
    peers: Callable[..., _Peer], code: str, first: str
) -> None:
    """After a cut try, a copy that a proxy holds can be granted once the refusal's cause ends: the worker ends."""
    steps = [_refusal(code)] if first == "answered" else [_cut, _refusal(code)]
    peer = peers(*steps, _granting(dispatch=True))  # a grant that must never be asked for
    if first == "no answer before":
        with pytest.raises(ChatError) as caught:
            _claim(peer.instance(), uuid4(), [str(uuid4())])
        assert (caught.value.code, caught.value.unanswered) == ("REQUEST_UNCERTAIN", False)
    elif code in {"DELIVERY_BACKOFF", "DELIVERY_IN_FLIGHT", "WAKE_LIMIT"}:
        assert _claim(peer.instance(), uuid4(), [str(uuid4())]) == {"refused": code}
    else:
        with pytest.raises(ChatError) as caught:
            _claim(peer.instance(), uuid4(), [str(uuid4())])
        assert caught.value.code == code
    assert len(peer.claims) == len(steps)


def test_the_tries_of_a_claim_stop_before_the_alarm_and_the_last_error_propagates(
    peers: Callable[..., _Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance_worker, "REQUEST_SECONDS", 7)  # the tries end well inside it
    peer = peers(_cut)  # every connection ends without a reply
    key, messages = uuid4(), [str(uuid4())]
    started = time.monotonic()
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), key, messages)
    took = time.monotonic() - started
    assert caught.value.code == "REQUEST_UNCERTAIN"
    assert took < 7 - instance_worker.SETTLE_MARGIN_SECONDS  # the worker is done before its alarm
    assert len(peer.claims) > 2
    assert {(call.key, call.body) for call in peer.claims} == {(str(key), _body(messages))}


def test_a_claim_try_that_crosses_the_deadline_is_cut_there_and_leaves_as_request_uncertain(
    peers: Callable[..., _Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The alarm leaves 5 s, so the tries end 1 s from now: well before the client's own 3 s step would end the try.
    monkeypatch.setattr(instance_worker, "REQUEST_SECONDS", 5)
    peer = peers(_hold)
    started = time.monotonic()
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())])
    took = time.monotonic() - started
    assert caught.value.code == "REQUEST_UNCERTAIN"  # the client's CLI_INTERRUPTED, which the parent does not know
    assert took < 2.0
    assert len(peer.claims) == 1  # and no second try began


def test_a_claim_is_not_sent_again_once_the_worker_is_stopping(peers: Callable[..., _Peer]) -> None:
    stopping = threading.Event()

    def stop_then_cut(peer: _Peer, handler: BaseHTTPRequestHandler, request: SimpleNamespace) -> None:
        stopping.set()  # SIGTERM arrives while the second try is in flight
        _cut(peer, handler, request)

    peer = peers(_cut, stop_then_cut, _granting(dispatch=True))  # the grant must never be asked for
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())], stopping.is_set)
    assert (caught.value.code, caught.value.unanswered) == ("REQUEST_UNCERTAIN", True)
    assert len(peer.claims) == 2  # the first failure was sent again, and the second one, with a stop, was not


# A try that ended `REQUEST_UNCERTAIN` may have committed. When the server is gone at a later try, the refused
# connection fails before anything is sent and reports `TRANSPORT_UNAVAILABLE`, which says that nothing was sent. That
# is no longer known, so the worker reports `REQUEST_UNCERTAIN`, whichever way its tries end.


def test_a_stop_after_a_try_with_no_answer_ends_as_request_uncertain_when_the_last_try_never_connected(
    peers: Callable[..., _Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    peer = peers(_cut)  # the first try is cut after the request was sent, so the claim may have committed
    stopping = threading.Event()

    def pause(_seconds: float) -> None:
        peer.refuse()  # the server is gone, and SIGTERM has come: the second try is refused before it sends
        stopping.set()

    monkeypatch.setattr(instance_worker, "sleep", pause)
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())], stopping.is_set)
    assert (caught.value.code, caught.value.unanswered) == ("REQUEST_UNCERTAIN", True)
    assert len(peer.claims) == 1  # the refused second try never reached the peer


def test_the_deadline_after_a_try_with_no_answer_ends_as_request_uncertain_when_the_last_try_never_connected(
    peers: Callable[..., _Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance_worker, "REQUEST_SECONDS", 5)  # the tries end 1 s from now, well before the alarm
    peer = peers(_cut)
    real_sleep = instance_worker.sleep

    def pause(seconds: float) -> None:
        peer.refuse()  # the server is gone from the second try on
        real_sleep(seconds)

    monkeypatch.setattr(instance_worker, "sleep", pause)
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())])
    # After the pause the second try is refused with less than one more pause left before the deadline: it is the last.
    assert (caught.value.code, caught.value.unanswered) == ("REQUEST_UNCERTAIN", True)
    assert len(peer.claims) == 1


def test_a_pause_that_ends_after_the_deadline_keeps_request_uncertain_when_the_last_try_never_connected(
    peers: Callable[..., _Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance_worker, "REQUEST_SECONDS", 5)  # the tries end 1 s from now, well before the alarm
    monkeypatch.setattr(instance_worker, "SETTLE_PAUSE_SECONDS", 0.05)  # so the refused second try is not the last
    peer = peers(_cut)
    real_sleep = instance_worker.sleep
    pauses: list[float] = []

    def pause(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 1:
            peer.refuse()  # the server is gone from the second try on
        else:
            real_sleep(1.1)  # this pause ends after the deadline, so no third try begins

    monkeypatch.setattr(instance_worker, "sleep", pause)
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())])
    assert (caught.value.code, caught.value.unanswered) == ("REQUEST_UNCERTAIN", True)
    assert len(pauses) == 2 and len(peer.claims) == 1


def test_a_connection_refused_on_the_first_try_still_ends_as_transport_unavailable(
    peers: Callable[..., _Peer],
) -> None:
    # The control. No earlier try sent anything, so nothing can have committed, and the refusal says so.
    peer = peers(listening=False)
    with pytest.raises(ChatError) as caught:
        _claim(peer.instance(), uuid4(), [str(uuid4())], lambda: True)  # the worker is stopping
    assert (caught.value.code, caught.value.unanswered) == ("TRANSPORT_UNAVAILABLE", True)
    assert peer.requests == []


# ---------------------------------------------------------------------------------------------------------------
# The real service behind a fault boundary, and a real worker process.
# ---------------------------------------------------------------------------------------------------------------


@pytest.fixture
def boundary(process_api: Any) -> Iterator[SimpleNamespace]:
    """A fault boundary between a worker and the real service.

    It forwards every request as it came, except a claim that `plan` names, by the claim's place in the order of
    arrival. "forward" is the default. "lose" forwards the claim and then drops the answer, so the claim committed and
    its client never learns it. "fail" answers 503 and forwards nothing, so nothing committed. "hold" waits for
    `release`, then forwards the claim and answers a client that has long gone. `before_commit` runs before each claim
    that is forwarded, and `after_commit` after a claim that "lose" forwarded. `late` is set once a held claim has its
    answer from the service.
    """
    state = SimpleNamespace(
        plan=[], claims=[], settles=[], before_commit=None, after_commit=None, release=threading.Event(),
        late=threading.Event(),
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def answer(self, status: int, data: Any) -> None:
            _reply(self, status, json.dumps(data).encode())

        def exchange(self) -> None:
            token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            raw = self.rfile.read(int(self.headers["Content-Length"])) if self.command == "POST" else None
            headers = {"Idempotency-Key": self.headers["Idempotency-Key"]} if "Idempotency-Key" in self.headers else {}
            if self.command == "POST" and self.path == CLAIM:
                self.claim(token, raw, headers)
                return
            if self.command == "POST" and self.path.endswith("/result"):
                state.settles.append(SimpleNamespace(path=self.path, body=raw))
            self.answer(*process_api.request(self.command, self.path, token=token, headers=headers, raw=raw))

        def claim(self, token: str, raw: bytes | None, headers: dict[str, str]) -> None:
            record = SimpleNamespace(key=headers["Idempotency-Key"], body=raw, forwarded=False, status=None, data=None)
            state.claims.append(record)
            action = state.plan[len(state.claims) - 1] if len(state.claims) <= len(state.plan) else "forward"
            if action == "fail":
                self.answer(503, {"error": {"code": "DATABASE_UNAVAILABLE", "message": "DATABASE_UNAVAILABLE"}})
                return
            if action == "hold":
                assert state.release.wait(30)
            if state.before_commit is not None:
                state.before_commit()
            record.status, record.data = process_api.request("POST", CLAIM, token=token, headers=headers, raw=raw)
            record.forwarded = True
            if action == "lose":
                if state.after_commit is not None:
                    state.after_commit()
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            if action == "hold":
                state.late.set()
            try:
                self.answer(record.status, record.data)
            except OSError:
                pass  # the client of a held claim gave it up long ago

        do_POST = exchange
        do_GET = exchange

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.origin = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield state
    finally:
        state.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class _Parent:
    """The parent end of a worker's pipe. It numbers the frames, as the worker requires."""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process, self.sequence = process, 0

    def ask(self, frame: dict[str, Any]) -> dict[str, Any]:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(json.dumps({"id": self.sequence, **frame}) + "\n")
        self.process.stdin.flush()
        self.sequence += 1
        line = self.process.stdout.readline()
        assert line, "the worker ended without an answer"
        return json.loads(line)


@contextmanager
def _worker(tmp_path: Path, origin: str, credentials: Any) -> Iterator[tuple[_Parent, dict[str, Any]]]:
    """A real worker process, joined through `origin`; it ends cleanly at the end of the block."""
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    join = {
        "op": "join", "enabled": True, "directory": str(directory), "native_session_id": "claim-native",
        "boot_id": str(uuid4()), "server_origin": origin, "host_token": credentials.agent, "harness": "pi",
    }
    with subprocess.Popen(
        [sys.executable, "-m", "agent_chat.instance_worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            parent = _Parent(process)
            yield parent, parent.ask(join)["result"]
            assert process.stdin is not None and process.stderr is not None
            process.stdin.close()
            process.wait(timeout=30)
            assert process.returncode == 0 and process.stderr.read() == ""
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


def _offered(parent: _Parent, joined: dict[str, Any], process_api: Any, credentials: Any, send: Any) -> str:
    """One message for the worker's session, offered by `pending`: its id."""
    assert "result" in parent.ask({"op": "heartbeat", "state": HEARTBEAT_STATE})
    message = send(
        process_api, credentials, "synthetic coordination", kind="question", recipients=[joined["session_id"]]
    )
    assert parent.ask({"op": "pending"})["result"] == {"messages": [message["id"]]}
    return message["id"]


def _attempts(db: Any, session: str) -> list[dict[str, Any]]:
    return db.execute(
        "SELECT request_key::text AS key, ordinal, outcome, reason FROM agent_chat.delivery_attempts "
        "WHERE session_id = %s ORDER BY ordinal",
        (session,),
    ).fetchall()


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_claim_that_committed_with_its_answer_lost_is_deferred_and_the_messages_are_offered_again(
    process_api, boundary, credentials, send, db, tmp_path
) -> None:
    """#184. The claim commits and the service grants it, with the permission to start a native turn. The answer
    is lost on the way. The worker asks again with the same key and gets the recorded attempt back with
    `dispatch` false. It does not hand that on, because nothing would send the messages: it settles the attempt
    deferred and refuses the claim. The messages are offered again once the delay is over, where they used to be
    settled `uncertain`, never to be offered again."""
    boundary.plan = ["lose"]
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        message = _offered(parent, joined, process_api, credentials, send)
        key = str(uuid4())
        answer = parent.ask({"op": "claim", "key": key, "messages": [message]})
        # No grant reached the parent, and above all no permission to start a native turn.
        assert answer["result"] == {"refused": "DELIVERY_BACKOFF"}
        first, repeat = boundary.claims
        assert first.data["dispatch"] is True  # the service did grant the first claim
        # and the repeat got the same attempt back, to be settled and not to be started
        assert repeat.data["dispatch"] is False and repeat.data["messages"] == []
        assert [(call.key, call.body) for call in boundary.claims] == [(key, _body([message]))] * 2
        # One attempt for the key, settled deferred and counted, by the one settlement that the worker sent.
        assert _attempts(db, joined["session_id"]) == [
            {"key": key, "ordinal": 1, "outcome": "deferred", "reason": "unknown"}
        ]
        assert [json.loads(call.body) for call in boundary.settles] == [DEFERRED]
        # The delay after a counted attempt is over: the same messages are offered again and a new key is granted.
        time.sleep(BACKOFF_SECONDS[0] + 0.5)
        assert parent.ask({"op": "pending"})["result"] == {"messages": [message]}
        grant = parent.ask({"op": "claim", "key": str(uuid4()), "messages": [message]})["result"]
        assert grant["dispatch"] is True and [row["id"] for row in grant["messages"]] == [message]
        assert [(row["ordinal"], row["outcome"]) for row in _attempts(db, joined["session_id"])] == [
            (1, "deferred"), (2, None),
        ]


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_claim_refused_with_a_5xx_before_it_committed_is_granted_and_dispatched_on_the_repeat(
    process_api, boundary, credentials, send, db, tmp_path
) -> None:
    boundary.plan = ["fail"]
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        message = _offered(parent, joined, process_api, credentials, send)
        key = str(uuid4())
        grant = parent.ask({"op": "claim", "key": key, "messages": [message]})["result"]
        # An ordinary claim: its grant, with the permission to start a native turn, goes to the parent.
        assert grant["dispatch"] is True and [row["id"] for row in grant["messages"]] == [message]
        assert [(call.key, call.forwarded) for call in boundary.claims] == [(key, False), (key, True)]
        assert _attempts(db, joined["session_id"]) == [{"key": key, "ordinal": 1, "outcome": None, "reason": None}]
        handed = {"outcome": "handed", "reason": None}
        settled = parent.ask({"op": "settle", "attempt": grant["attempt_id"], "result": handed})["result"]
        assert settled == {"attempt_id": grant["attempt_id"], **handed}
        assert _attempts(db, joined["session_id"])[0]["outcome"] == "handed"


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_grant_on_a_repeat_leaves_a_parent_the_reservation_that_the_service_counted_from_its_admission(
    process_api, boundary, credentials, send, db, database, tmp_path
) -> None:
    """#184. The lease of the instance is short, and the first three tries of a claim fail before they commit. The
    service counts the reservation of the fourth from its admission, and the lease ends it 1.8 s later. A parent counts
    from before it sent the claim, which is 1.5 s earlier at least, and hands a grant on only with more than 500 ms
    left. It would settle the attempt `uncertain` without a native call, and the messages would never be offered
    again. The worker adds the time that went by before the granted try, so that the parent has what is left."""
    left_s = 1.8

    def heartbeat(ago_s: float, instance: str) -> None:
        with connect(database) as other:
            other.execute(
                "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s) "
                "WHERE id = %s",
                (ago_s, instance),
            )

    boundary.plan = ["fail", "fail", "fail"]
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        message = _offered(parent, joined, process_api, credentials, send)
        key = str(uuid4())
        # The lease is cut down just before the granted try is admitted, so that the tries before it cannot outlast it.
        boundary.before_commit = lambda: heartbeat(LEASE_SECONDS - left_s, joined["instance_id"])
        started = time.monotonic()
        grant = parent.ask({"op": "claim", "key": key, "messages": [message]})["result"]
        took_ms = (time.monotonic() - started) * 1000
        heartbeat(0, joined["instance_id"])  # a whole lease again, so that the worker can end the instance
        assert grant["dispatch"] is True and [row["id"] for row in grant["messages"]] == [message]
        assert [(call.key, call.forwarded) for call in boundary.claims] == [(key, False)] * 3 + [(key, True)]
        attempt = boundary.claims[-1].data["attempt"]
        counted_ms = (
            datetime.fromisoformat(attempt["expires_at"]) - datetime.fromisoformat(attempt["admitted_at"])
        ).total_seconds() * 1000
        assert counted_ms < left_s * 1000  # the lease ended the reservation, and not the 30 s of a claim
        # Counted from the service's admission alone, a parent is left with too little. With the time added, it is not.
        assert counted_ms - took_ms <= MIN_RESERVATION_MS
        assert grant["reservation_ms"] - took_ms > MIN_RESERVATION_MS
        added_ms = grant["reservation_ms"] - counted_ms
        assert 3 * instance_worker.SETTLE_PAUSE_SECONDS * 1000 <= added_ms <= took_ms
        assert _attempts(db, joined["session_id"]) == [{"key": key, "ordinal": 1, "outcome": None, "reason": None}]


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_first_request_that_a_proxy_delivers_after_the_repeat_cannot_create_a_second_attempt(
    process_api, boundary, credentials, send, db, tmp_path
) -> None:
    """The first try is held until the worker gives it up, and the repeat is granted. The held request is then
    delivered, as a proxy may deliver a request long after its client left. It finds the recorded key: `dispatch` false
    and no messages, and no second attempt."""
    boundary.plan = ["hold"]
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        message = _offered(parent, joined, process_api, credentials, send)
        key = str(uuid4())
        grant = parent.ask({"op": "claim", "key": key, "messages": [message]})["result"]
        assert grant["dispatch"] is True
        held, repeat = boundary.claims
        assert not held.forwarded and repeat.forwarded and (held.key, held.body) == (repeat.key, repeat.body)
        boundary.release.set()
        assert boundary.late.wait(10)
        assert held.status == 200 and held.data["dispatch"] is False and held.data["messages"] == []
        assert held.data["attempt"]["id"] == grant["attempt_id"]  # the attempt that the repeat created
        assert _attempts(db, joined["session_id"]) == [{"key": key, "ordinal": 1, "outcome": None, "reason": None}]
        # The attempt that the repeat created is intact: the parent settles it as usual.
        handed = {"outcome": "handed", "reason": None}
        assert parent.ask({"op": "settle", "attempt": grant["attempt_id"], "result": handed})["result"] == {
            "attempt_id": grant["attempt_id"], **handed
        }


@pytest.mark.parametrize("delivery_enabled", [True])
def test_the_settlement_of_a_replayed_attempt_whose_reservation_lapsed_is_refused_as_closed(
    process_api, boundary, credentials, send, db, database, tmp_path
) -> None:
    """The reservation lapses between the committed claim and the repeat. The service settles it `uncertain` itself, so
    the settlement of the replay is refused DELIVERY_CLOSED. The worker answers `refused` and goes on, and sends the
    settlement once."""

    def lapse() -> None:
        with connect(database) as other:
            other.execute(
                "UPDATE agent_chat.delivery_attempts SET expires_at = admitted_at + interval '1 millisecond' "
                "WHERE request_key = %s",
                (boundary.claims[0].key,),
            )

    boundary.plan = ["lose"]
    boundary.after_commit = lapse
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        message = _offered(parent, joined, process_api, credentials, send)
        key = str(uuid4())
        answer = parent.ask({"op": "claim", "key": key, "messages": [message]})
        assert answer["result"] == {"refused": "DELIVERY_CLOSED"}
        assert [json.loads(call.body) for call in boundary.settles] == [DEFERRED]  # sent once, and refused
        assert _attempts(db, joined["session_id"]) == [
            {"key": key, "ordinal": 1, "outcome": "uncertain", "reason": "claim_expired"}
        ]
        assert parent.ask({"op": "status"})["result"]["instance_id"] == joined["instance_id"]  # the worker serves on


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_reused_key_whose_grant_this_worker_handed_is_answered_as_recorded_and_settled_by_nobody(
    process_api, boundary, credentials, send, db, tmp_path
) -> None:
    """The worker hands a grant to its parent. The parent then sends the same key again, and the answer to the first
    try is lost. The service replays the recorded attempt to the repeat, `dispatch` false and no messages. The parent
    holds that grant and may be running its turn, so the worker hands the replay on and settles nothing. It used to
    settle the attempt `deferred` under the parent."""
    boundary.plan = ["forward", "lose"]
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        message = _offered(parent, joined, process_api, credentials, send)
        key = str(uuid4())
        grant = parent.ask({"op": "claim", "key": key, "messages": [message]})["result"]
        assert grant["dispatch"] is True
        answer = parent.ask({"op": "claim", "key": key, "messages": [message]})["result"]
        # The answer of a first try that reused a key: the recorded attempt, with no messages and no permission.
        assert answer == {**grant, "dispatch": False, "messages": []}
        assert [(call.key, call.forwarded) for call in boundary.claims] == [(key, True)] * 3
        assert [call.data["dispatch"] for call in boundary.claims] == [True, False, False]
        assert boundary.settles == []
        assert _attempts(db, joined["session_id"]) == [{"key": key, "ordinal": 1, "outcome": None, "reason": None}]
        # The grant is intact: the parent settles it as usual.
        handed = {"outcome": "handed", "reason": None}
        settled = parent.ask({"op": "settle", "attempt": grant["attempt_id"], "result": handed})["result"]
        assert settled == {"attempt_id": grant["attempt_id"], **handed}


@pytest.mark.parametrize("delivery_enabled", [True])
def test_a_replayed_attempt_other_than_the_last_one_handed_is_still_settled_deferred(
    process_api, boundary, credentials, send, db, tmp_path
) -> None:
    """The worker remembers the last grant that it handed, not every attempt that it has seen. The first grant is
    handed and settled. The next claim, for another message, commits and loses its answer: the replay names an
    attempt that the worker never handed, so it is settled `deferred` and not handed on."""
    boundary.plan = ["forward", "lose"]
    with _worker(tmp_path, boundary.origin, credentials) as (parent, joined):
        first = _offered(parent, joined, process_api, credentials, send)
        first_key = str(uuid4())
        grant = parent.ask({"op": "claim", "key": first_key, "messages": [first]})["result"]
        handed = {"outcome": "handed", "reason": None}
        assert parent.ask({"op": "settle", "attempt": grant["attempt_id"], "result": handed})["result"]["outcome"] == (
            "handed"
        )
        second = send(
            process_api, credentials, "synthetic coordination", kind="question", recipients=[joined["session_id"]]
        )["id"]
        assert parent.ask({"op": "pending"})["result"] == {"messages": [second]}
        key = str(uuid4())
        assert parent.ask({"op": "claim", "key": key, "messages": [second]})["result"] == {
            "refused": "DELIVERY_BACKOFF"
        }
        _, lost, repeat = boundary.claims
        replayed = lost.data["attempt"]["id"]  # committed by the claim whose answer was lost
        assert replayed != grant["attempt_id"] and repeat.data["attempt"]["id"] == replayed
        assert repeat.data["dispatch"] is False and repeat.data["messages"] == []
        assert [(call.path.split("/")[-2], json.loads(call.body)) for call in boundary.settles] == [
            (grant["attempt_id"], handed),
            (replayed, DEFERRED),
        ]
        assert {row["key"]: (row["outcome"], row["reason"]) for row in _attempts(db, joined["session_id"])} == {
            first_key: ("handed", None),
            key: ("deferred", "unknown"),
        }
