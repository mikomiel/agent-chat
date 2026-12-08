"""Issue #177: a claim says until when its caller waits at least, and the service records nothing after that.

A proxy can hold a valid claim until the client has given it up and forward it while the binding is still live. The
service then accepted it with a fresh budget. Now every response of the application carries `Agent-Chat-Server-Time`,
the client keeps samples of that clock, and a claim sends `Agent-Chat-Expires-At` on it: the moment until which the
client waits for the answer at least, because its own timeouts end the wait no earlier and it can wait longer. The
service takes the earlier of its own budget and that moment.

The unit tests at the top need no database. The others run against a real PostgreSQL, and the last one puts a real
instance worker behind a proxy in front of the real service.
"""

from __future__ import annotations

import json
import math
import random
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from agent_chat import api, deliveries, instance_file, storage
from agent_chat import client as client_module
from agent_chat.auth import authenticate
from agent_chat.client import Client, ClockSample, server_time_at
from agent_chat.models import ChatError, DeliveryClaim
from agent_chat.protocol import EXPIRES_HEADER, MAX_EPOCH_MS, SERVER_TIME_HEADER, epoch_ms
from agent_chat.storage import connect

ROOT = Path(__file__).resolve().parents[2]
CLAIM = "/v1/instance/deliveries/claim"
TOKEN = "e" * 64
HEARTBEAT_STATE = {"native_state": "idle", "stopped": False, "plan_mode": False}


@pytest.fixture(autouse=True)
def no_samples(monkeypatch):
    """Every test starts with no clock sample: the store lives for the whole process."""
    monkeypatch.setattr(client_module, "_clock_samples", {})


def now_ms() -> int:
    return time.time_ns() // 1_000_000


# ---------------------------------------------------------------------------------------------------------------
# The header value.
# ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "7", "1700000000000", "0001700000000000", str(MAX_EPOCH_MS)])
def test_epoch_milliseconds_accept_plain_digits_below_two_to_the_53(value):
    assert epoch_ms(value) == int(value)


@pytest.mark.parametrize(
    "value",
    ["", "-1", "+5", " 5", "5 ", "5\n", "1_0", "1e3", "1.5", "0x10", "12, 13", "١٢", str(2**53),
     "12345678901234567"],
    ids=repr,
)
def test_epoch_milliseconds_refuse_anything_else(value):
    with pytest.raises(ValueError):
        epoch_ms(value)


# ---------------------------------------------------------------------------------------------------------------
# The client's clock samples.
# ---------------------------------------------------------------------------------------------------------------


class _Peer:
    """A synthetic server that records each request's headers and stamps a scripted `Agent-Chat-Server-Time`."""

    def __init__(self) -> None:
        self.stamp: str | None = None
        self.seen: list[tuple[str, str, dict[str, str]]] = []
        peer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib signature
                pass

            def answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                headers = {name.lower(): value for name, value in self.headers.items()}
                peer.seen.append((self.command, self.path, headers))
                data = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                if peer.stamp is not None:
                    self.send_header(SERVER_TIME_HEADER, peer.stamp)
                self.end_headers()
                self.wfile.write(data)

            do_GET = answer
            do_POST = answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def expiry(self, index: int = -1) -> str | None:
        return self.seen[index][2].get(EXPIRES_HEADER.lower())


@pytest.fixture
def peer() -> Iterator[_Peer]:
    made = _Peer()
    try:
        yield made
    finally:
        made.close()


def claim(origin: str, deadline: float | None = None) -> None:
    Client(origin, TOKEN, deadline=deadline).request("POST", CLAIM, {"messages": []}, str(uuid4()))


def test_without_a_sample_a_claim_carries_no_expiry(peer):
    claim(peer.origin)
    assert peer.expiry() is None
    assert client_module._clock_samples == {}


@pytest.mark.parametrize("stamp", [None, "", "-1", "1e3", "1.5", str(2**53), "1700000000000, 1700000000001"])
def test_a_response_without_a_valid_server_time_leaves_the_samples_unchanged(peer, stamp):
    peer.stamp = stamp
    Client(peer.origin, TOKEN).request("GET", "/v1/instance/status")
    claim(peer.origin)
    assert client_module._clock_samples == {}
    assert peer.expiry() is None


def test_a_sample_makes_the_claim_say_when_its_client_may_first_stop_waiting_and_no_other_request_says_it(peer):
    peer.stamp = "1700000000000"
    Client(peer.origin, TOKEN).request("GET", "/v1/instance/status")
    (sample,) = client_module._clock_samples[peer.origin]
    assert sample.server_ms == 1_700_000_000_000 and sample.sent <= sample.received
    peer.stamp = None  # the one sample stays the only one, so each value below is known
    # With a deadline sooner than the 3 s step, the claim says the deadline: the value is exact.
    deadline = time.monotonic() + 1.0
    claim(peer.origin, deadline)
    assert peer.expiry() == str(1_700_000_000_000 + math.floor((deadline - sample.received) * 1000))
    # Without one, it says 3 s after the send.
    before = time.monotonic()
    claim(peer.origin)
    after = time.monotonic()
    value = int(peer.expiry() or "")
    assert 1_700_000_000_000 + math.floor((before + 3 - sample.received) * 1000) <= value
    assert value <= 1_700_000_000_000 + math.floor((after + 3 - sample.received) * 1000)
    # A settle, an end, a heartbeat and a read say nothing: a late one is still wanted.
    client = Client(peer.origin, TOKEN)
    for method, path, payload in (
        ("POST", f"/v1/instance/deliveries/{uuid4()}/result", {"outcome": "handed", "reason": None}),
        ("POST", "/v1/instance/end", {}),
        ("POST", "/v1/instance/heartbeat", HEARTBEAT_STATE),
        ("GET", "/v1/instance/deliveries/pending", None),
        ("GET", CLAIM, None),
    ):
        client.request(method, path, payload)
        assert peer.expiry() is None, path


def test_samples_are_kept_per_server_origin(peer):
    peer.stamp = "1700000000000"
    Client(peer.origin, TOKEN).request("GET", "/v1/instance/status")
    assert server_time_at(peer.origin, time.monotonic()) is not None
    assert server_time_at("http://127.0.0.1:9", time.monotonic()) is None


def fixed_clock(monkeypatch, moment: float) -> None:
    monkeypatch.setattr(client_module, "time", SimpleNamespace(monotonic=lambda: moment))


def test_the_estimate_uses_the_sample_with_the_shortest_round_trip(monkeypatch):
    origin = "http://127.0.0.1:8080"
    client_module._clock_samples[origin] = (
        ClockSample(10_000_000, 100.0, 100.5),  # round trip 0.5 s
        ClockSample(10_000_900, 101.0, 101.1),  # round trip 0.1 s: the one used
        ClockSample(10_002_000, 102.0, 102.4),  # round trip 0.4 s
    )
    fixed_clock(monkeypatch, 103.0)
    assert server_time_at(origin, 104.0) == 10_000_900 + 2900


def test_the_estimate_uses_only_samples_received_in_the_last_300_seconds(monkeypatch):
    origin = "http://127.0.0.1:8080"
    client_module._clock_samples[origin] = (
        ClockSample(10_000_000, 99.9, 100.0),  # the shorter round trip, received at 100
        ClockSample(10_050_000, 149.0, 150.0),
    )
    fixed_clock(monkeypatch, 400.0)  # exactly 300 s after the first: still used
    assert server_time_at(origin, 400.0) == 10_000_000 + 300_000
    fixed_clock(monkeypatch, 400.5)  # past it: the other one
    assert server_time_at(origin, 400.5) == 10_050_000 + 250_500
    fixed_clock(monkeypatch, 450.5)  # past both: none
    assert server_time_at(origin, 450.5) is None


def test_recording_drops_samples_older_than_the_window_and_samples_that_can_no_longer_be_chosen():
    origin = "http://127.0.0.1:8080"
    client_module._record_sample(origin, "5", 0.0, 1.0)
    client_module._record_sample(origin, "6", 300.5, 301.5)  # the first is now past the window
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [6]
    client_module._record_sample(origin, "7", 302.0, 302.1)  # a shorter round trip replaces the longer, older one
    client_module._record_sample(origin, "8", 303.0, 303.5)  # a longer one stays beside it: it outlives it
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [7, 8]


def test_the_shortest_round_trip_survives_many_later_samples(monkeypatch):
    """Two hundred responses in the window, the first with the shortest round trip: the first is still the one used."""
    origin = "http://127.0.0.1:8080"
    client_module._record_sample(origin, "10000000", 100.0, 100.05)
    for index in range(1, 200):
        client_module._record_sample(origin, str(10_000_000 + 1000 * index), 100.0 + index, 100.5 + index)
    assert len(client_module._clock_samples[origin]) == 2
    fixed_clock(monkeypatch, 350.0)
    assert server_time_at(origin, 350.0) == 10_000_000 + 249_950


def test_a_writer_replaces_only_its_own_origins_samples(monkeypatch):
    """Another writer records its origin while this one builds: neither sample is lost, and a tuple never changes."""
    first, second = "http://127.0.0.1:8080", "http://127.0.0.1:8081"
    client_module._record_sample(first, "5", 0.0, 1.0)
    taken = client_module._clock_samples[first]

    def meanwhile(*args: Any) -> ClockSample:
        client_module._clock_samples[second] = (ClockSample(7, 2.0, 3.0),)  # the other writer's sample
        return ClockSample(*args)

    monkeypatch.setattr(client_module, "ClockSample", meanwhile)
    client_module._record_sample(first, "6", 2.0, 3.5)
    store = client_module._clock_samples
    assert {origin: [sample.server_ms for sample in samples] for origin, samples in store.items()} == {
        first: [5, 6],
        second: [7],
    }
    assert [sample.server_ms for sample in taken] == [5]


@pytest.mark.parametrize("known", [False, True], ids=["new origin", "known origin"])
def test_a_write_that_two_published_updates_overtook_stores_nothing_and_erases_neither(monkeypatch, known):
    """Writer A has read the origin's samples when writer B publishes two more: A's older result replaces neither."""
    origin = "http://127.0.0.1:8080"
    if known:
        client_module._record_sample(origin, "5", 0.0, 1.0)
    real = ClockSample

    def paused(*args: Any) -> ClockSample:
        # A has read its samples and builds its new one; B runs now, with the real class, and publishes twice.
        monkeypatch.setattr(client_module, "ClockSample", real)
        client_module._record_sample(origin, "6", 2.0, 3.5)
        client_module._record_sample(origin, "7", 4.0, 6.0)
        return real(*args)

    monkeypatch.setattr(client_module, "ClockSample", paused)
    client_module._record_sample(origin, "8", 7.0, 9.5)  # writer A: older than B's two when it assigns
    published = [5, 6, 7] if known else [6, 7]
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == published
    client_module._record_sample(origin, "9", 10.0, 13.0)  # the next write starts from B's samples and records
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [*published, 9]


def test_an_exception_inside_a_write_leaves_every_entry_whole_and_the_next_write_records(monkeypatch):
    """A signal handler's exception, such as the worker's receipts cancel, can raise inside a write."""
    origin = "http://127.0.0.1:8080"
    client_module._record_sample(origin, "5", 0.0, 1.0)

    def cancelled(*_args: Any) -> ClockSample:
        raise TimeoutError("receipts request cancelled")

    with monkeypatch.context() as patch:
        patch.setattr(client_module, "ClockSample", cancelled)
        with pytest.raises(TimeoutError):
            client_module._record_sample(origin, "6", 2.0, 3.5)
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [5]
    client_module._record_sample(origin, "7", 4.0, 5.5)
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [5, 7]


def test_a_quiet_origins_aged_out_samples_are_not_used(monkeypatch):
    """No write removes another origin's samples; the estimate skips them past the window."""
    quiet, busy = "http://127.0.0.1:8080", "http://127.0.0.1:8081"
    client_module._record_sample(quiet, "5", 99.0, 100.0)
    client_module._record_sample(busy, "9", 400.0, 400.5)
    fixed_clock(monkeypatch, 400.5)
    assert server_time_at(quiet, 400.5) is None
    assert server_time_at(busy, 400.5) == 9


def test_strictly_increasing_round_trips_keep_the_sixteen_newest_samples():
    """Each round trip is longer than the one before, so the round-trip rule drops nothing: only the cap can."""
    origin = "http://127.0.0.1:8080"
    for index in range(40):
        client_module._record_sample(origin, str(1000 + index), float(index), index + 0.1 + index * 0.001)
        assert len(client_module._clock_samples[origin]) <= 16
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == list(range(1024, 1040))


def test_after_sixty_four_origins_a_new_origin_gets_no_sample_and_the_others_keep_theirs(monkeypatch):
    """No write removes another origin's samples, so a 65th origin gets none and its claims carry no expiry."""
    origins = [f"http://127.0.0.1:{9000 + index}" for index in range(65)]
    for index in range(64):
        client_module._record_sample(origins[index], str(index), float(index), index + 0.5)
    client_module._record_sample(origins[64], "64", 64.0, 64.5)
    assert set(client_module._clock_samples) == set(origins[:64])
    client_module._record_sample(origins[0], "100", 65.0, 65.5)  # an origin that has samples still records
    assert [sample.server_ms for sample in client_module._clock_samples[origins[0]]] == [100]
    fixed_clock(monkeypatch, 65.5)
    assert server_time_at(origins[64], 65.5) is None


@pytest.mark.parametrize("newer_first", [False, True], ids=["in order", "out of order"])
def test_a_newer_sample_stays_beside_an_older_one_with_a_shorter_round_trip_in_any_recording_order(newer_first):
    """The older sample is the closer one while it lasts, and the newer one outlives it: neither is dropped."""
    origin = "http://127.0.0.1:8080"
    older, newer = ("5", 100.5, 101.0), ("6", 100.0, 102.0)  # round trips of 0.5 s and 2 s
    for header, sent, received in (newer, older) if newer_first else (older, newer):
        client_module._record_sample(origin, header, sent, received)
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [5, 6]


@pytest.mark.parametrize("older_round_trip", [1.0, 0.5], ids=["longer", "equal"])
@pytest.mark.parametrize("newer_first", [False, True], ids=["in order", "out of order"])
def test_an_older_sample_with_a_round_trip_that_is_not_shorter_is_dropped_in_any_recording_order(
    older_round_trip, newer_first
):
    """It leaves the window first and is no closer, so only the newer sample stays."""
    origin = "http://127.0.0.1:8080"
    older, newer = ("5", 101.0 - older_round_trip, 101.0), ("6", 101.5, 102.0)  # the newer one's round trip is 0.5 s
    for header, sent, received in (newer, older) if newer_first else (older, newer):
        client_module._record_sample(origin, header, sent, received)
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [6]


@pytest.mark.parametrize("longer_first", [False, True], ids=["shorter first", "longer first"])
def test_of_two_samples_received_at_one_instant_the_shorter_round_trip_stays_in_any_recording_order(longer_first):
    """Neither is newer, so the shorter round trip decides, not the order in which they were recorded."""
    origin = "http://127.0.0.1:8080"
    longer, shorter = ("5", 100.0, 101.0), ("6", 100.5, 101.0)  # round trips of 1 s and 0.5 s
    for header, sent, received in (longer, shorter) if longer_first else (shorter, longer):
        client_module._record_sample(origin, header, sent, received)
    assert [sample.server_ms for sample in client_module._clock_samples[origin]] == [6]


def test_the_estimate_is_never_later_than_the_server_clock_in_a_scripted_sequence(monkeypatch):
    """A server whose clock is ahead of the client's by an offset, and requests with random one-way delays.

    The server reads its clock somewhere inside each request, and the estimate at any later moment is at or before
    the server's true clock, and at most the shortest round trip (plus the rounding) before it.
    """
    rng = random.Random(177)
    origin = "http://127.0.0.1:8080"
    offset_ms = 1_700_000_000_000.25

    def server(moment: float) -> float:
        return moment * 1000 + offset_ms

    moment = 1000.0
    for _ in range(200):
        request_delay, response_delay = rng.uniform(0, 0.4), rng.uniform(0, 0.4)
        sent = moment
        stamp = math.floor(server(sent + request_delay))
        received = sent + request_delay + response_delay
        client_module._record_sample(origin, str(stamp), sent, received)
        moment = received + rng.uniform(0, 5)
        for later in (moment, moment + rng.uniform(0, 3)):
            fixed_clock(monkeypatch, moment)
            estimate = server_time_at(origin, later)
            assert estimate is not None
            assert estimate <= server(later)
            fresh = [s for s in client_module._clock_samples[origin] if moment - s.received <= 300]
            shortest = min(s.received - s.sent for s in fresh)
            assert server(later) - estimate <= shortest * 1000 + 2


# ---------------------------------------------------------------------------------------------------------------
# The service: its clock on every response of the application, and the caller's expiry on the claim.
# ---------------------------------------------------------------------------------------------------------------


def stamps(headers: list[tuple[str, str]]) -> list[str]:
    return [value for name, value in headers if name.lower() == SERVER_TIME_HEADER.lower()]


def test_every_response_carries_one_server_time(http_api, credentials, monkeypatch):
    """A success, a routed refusal, an unrouted one, one refused before routing, and an unexpected failure."""

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(api.feed, "history", fail)
    operator = credentials.operator
    before = now_ms()
    answers = [
        http_api("GET", "/healthz", include_headers=True),
        http_api("GET", "/v1/instance/status", token="f" * 64, include_headers=True),
        http_api("GET", "/v1/nowhere", include_headers=True),
        http_api("GET", "/healthz?unknown=1", include_headers=True),
        http_api("GET", f"/v1/rooms/{credentials.room}/history", token=operator, include_headers=True),
    ]
    after = now_ms()
    assert [status for status, _, _ in answers] == [200, 401, 404, 422, 500]
    for _, _, headers in answers:
        (value,) = stamps(headers)
        assert before <= epoch_ms(value) <= after


@pytest.fixture
def delivery_enabled():
    return True


def ready(service, token):
    status, _ = service.request("POST", "/v1/instance/heartbeat", HEARTBEAT_STATE, token)
    assert status == 200


@pytest.fixture
def target(process_api, credentials, register):
    token, binding = register(process_api, credentials, "recipient")
    ready(process_api, token)
    return token, binding


def question(service, credentials, send, binding) -> str:
    return send(service, credentials, "synthetic coordination", kind="question", recipients=[binding["session_id"]])[
        "id"
    ]


def raw_claim(origin: str, token: str, message: str, expiry: list[str]) -> tuple[int, dict[str, Any]]:
    """A claim with each value of `expiry` as its own `Agent-Chat-Expires-At` line."""
    port = int(origin.rsplit(":", 1)[1])
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as connection:
        body = json.dumps({"messages": [message]}).encode()
        connection.putrequest("POST", CLAIM)
        for name, value in (
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Authorization", "Bearer " + token),
            ("Idempotency-Key", str(uuid4())),
        ):
            connection.putheader(name, value)
        for value in expiry:
            connection.putheader(EXPIRES_HEADER, value)
        connection.endheaders(body)
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def recorded(db, session: str) -> dict[str, Any]:
    """What a claim's admission writes for `session`: attempts, batches and their assignment, receipt events, and the
    wake admissions of both allowances."""
    budget = deliveries.budget(db, UUID(session))
    return {
        "attempts": db.execute(
            "SELECT count(*) AS n FROM agent_chat.delivery_attempts WHERE session_id = %s", (session,)
        ).fetchone()["n"],
        "batches": db.execute(
            "SELECT count(*) AS n FROM agent_chat.delivery_batches WHERE session_id = %s", (session,)
        ).fetchone()["n"],
        "assigned": db.execute(
            "SELECT count(*) AS n FROM agent_chat.recipients WHERE session_id = %s AND delivery_batch_id IS NOT NULL",
            (session,),
        ).fetchone()["n"],
        "admission_events": db.execute(
            "SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt' AND session_id = %s", (session,)
        ).fetchone()["n"],
        "wake_admissions": sum(allowance["used"] for allowance in (budget, budget["direct"])),
    }


NOTHING = {"attempts": 0, "batches": 0, "assigned": 0, "admission_events": 0, "wake_admissions": 0}


def offered(service, token) -> tuple[list[str], bool]:
    """The messages the pending view offers, and whether they are a retry of an earlier batch."""
    status, body = service.request("GET", "/v1/instance/deliveries/pending", token=token)
    assert status == 200
    return body["messages"], body.get("retry", False)


@pytest.mark.parametrize(
    "expiry",
    [["-1"], ["abc"], ["1e3"], ["+5"], [""], [str(2**53)], ["1.5"], ["1700000000000", "1700000000000"]],
    ids=repr,
)
def test_a_malformed_expiry_is_refused_before_any_database_work(
    http_api, monkeypatch, expiry
):
    connected: list[bool] = []
    real = api.connect

    def counting(dsn):
        connected.append(True)
        return real(dsn)

    monkeypatch.setattr(api, "connect", counting)
    port = http_api.args[0]
    origin = f"http://127.0.0.1:{port}"
    # Before the credential too: a wrong bearer token is not what the refusal names.
    for token in (TOKEN, "f" * 64):
        assert raw_claim(origin, token, str(uuid4()), expiry) == (
            422, {"error": {"code": "INVALID_REQUEST", "message": "INVALID_REQUEST"}}
        )
    assert connected == []


def test_a_claim_whose_expiry_has_passed_is_refused_and_records_nothing(process_api, credentials, target, send, db):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    status, body = raw_claim(process_api.origin, token, message, [str(now_ms() - 1000)])
    assert (status, body) == (503, {"error": {"code": "DATABASE_UNAVAILABLE", "message": "DATABASE_UNAVAILABLE"}})
    assert recorded(db, binding["session_id"]) == NOTHING
    assert offered(process_api, token) == ([message], False)


def test_a_claim_whose_expiry_is_far_off_keeps_the_service_budget_and_is_granted(
    process_api, credentials, target, send, db
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    status, body = raw_claim(process_api.origin, token, message, [str(now_ms() + 3_600_000)])
    assert status == 200 and body["dispatch"] is True
    assert recorded(db, binding["session_id"])["attempts"] == 1


# ---------------------------------------------------------------------------------------------------------------
# The deadline: the earlier of the service budget and the caller's moment, checked before and after admission.
# ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "caller,budget",
    [(None, 2.25), (10.0, 2.25), (3.0, 2.25), (2.0, 1.25), (1.0, 0.25), (0.5, -0.25)],
    ids=lambda value: repr(value),
)
def test_the_deadline_is_the_earlier_of_the_lock_budget_and_the_caller_less_the_margin(
    database, monkeypatch, caller, budget
):
    now = [1000.0]
    monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with connect(database) as bounded, bounded.request_deadline(now[0], None if caller is None else now[0] + caller):
        now[0] = 1000.0 + budget - 0.001
        assert not storage.deadline_spent(bounded)
        now[0] = 1000.0 + budget
        assert storage.deadline_spent(bounded)


def test_without_a_lock_limit_only_the_caller_bounds_the_request(database, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=lambda: now[0]))
    with connect(database) as bounded:
        bounded.set_limits(0, 0)
        with bounded.request_deadline(now[0]):
            now[0] += 3600
            assert not storage.deadline_spent(bounded)
        now[0] = 1000.0
        with bounded.request_deadline(now[0], now[0] + 1.0):
            now[0] += 0.249
            assert not storage.deadline_spent(bounded)
            now[0] += 0.001
            assert storage.deadline_spent(bounded)


def test_a_claim_whose_deadline_is_spent_before_admission_asks_nothing_of_the_database(
    process_api, credentials, target, send, db, database, monkeypatch
):
    """Before its admission, the claim checks its deadline, which reads only the clock: no lock, no reconciliation."""
    token, binding = target
    message = question(process_api, credentials, send, binding)
    trips: list[bool] = []
    real = psycopg.Connection.wait
    with connect(database) as bounded:
        actor = authenticate(bounded, token)

        def wait(self, gen, *args, **kwargs):
            if self is bounded:
                trips.append(True)
            return real(self, gen, *args, **kwargs)

        monkeypatch.setattr(psycopg.Connection, "wait", wait)
        with bounded.request_deadline(time.monotonic() - 10), pytest.raises(ChatError) as refused:
            deliveries.claim(bounded, actor, uuid4(), DeliveryClaim(messages=(UUID(message),)))
        during = list(trips)  # before the connection closes, which is a round trip of its own
    monkeypatch.undo()
    assert refused.value.code == "DATABASE_UNAVAILABLE"
    assert during == []
    assert recorded(db, binding["session_id"]) == NOTHING


# ---------------------------------------------------------------------------------------------------------------
# The reviewer's case: a proxy holds the claim past the worker's give-up, and the binding stays live.
# ---------------------------------------------------------------------------------------------------------------


@pytest.fixture
def proxy(process_api: Any) -> Iterator[SimpleNamespace]:
    """A proxy in front of the real service that forwards every request with its headers and its answer's.

    It holds every claim and every `/end` until its event is set, so the worker gives the claim up and its clean-up
    cannot end the binding. A held claim is then forwarded as it came, to the live binding, and its answer is kept.
    """
    state = SimpleNamespace(
        claims=[], release_claims=threading.Event(), release_end=threading.Event(), end_arrived=threading.Event(),
        forwarded=threading.Condition(),
    )
    port = int(process_api.origin.rsplit(":", 1)[1])
    passed = ("authorization", "content-type", "accept", "idempotency-key", EXPIRES_HEADER.lower())

    def forward(method: str, path: str, headers: dict[str, str], body: bytes | None):
        with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib signature
            pass

        def exchange(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            headers = {name: value for name, value in self.headers.items() if name.lower() in passed}
            if self.command == "POST" and self.path == CLAIM:
                record = SimpleNamespace(headers=headers, status=None, data=None)
                state.claims.append(record)
                assert state.release_claims.wait(60)
                status, _, raw = forward(self.command, self.path, headers, body)
                with state.forwarded:
                    record.status, record.data = status, json.loads(raw)
                    state.forwarded.notify_all()
                return  # its client gave it up long ago
            if self.command == "POST" and self.path == "/v1/instance/end":
                state.end_arrived.set()
                assert state.release_end.wait(60)
            status, answer_headers, raw = forward(self.command, self.path, headers, body)
            try:
                self.send_response(status)
                for name, value in answer_headers:
                    if name.lower() in ("content-type", SERVER_TIME_HEADER.lower()):
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                pass

        do_POST = exchange
        do_GET = exchange

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.origin = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield state
    finally:
        state.release_claims.set()
        state.release_end.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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


#: The worker with an alarm of `seconds` for each request instead of its 20, so that the alarm ends a claim before
#: the client's own 3-second read timeout does.
SHORT_ALARM_WORKER = (
    "import agent_chat.instance_worker as worker; worker.REQUEST_SECONDS = {seconds}; raise SystemExit(worker.main())"
)


@pytest.mark.parametrize("alarm", [None, 2], ids=["the read timeout ends the wait", "the alarm ends the wait"])
def test_a_claim_a_proxy_forwards_after_the_worker_gave_it_up_records_nothing_and_the_messages_are_offered_again(
    process_api, proxy, credentials, send, db, tmp_path, alarm
):
    command = [sys.executable, "-m", "agent_chat.instance_worker"]
    if alarm is not None:
        command = [sys.executable, "-c", SHORT_ALARM_WORKER.format(seconds=alarm)]
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    join = {
        "op": "join", "enabled": True, "directory": str(directory), "native_session_id": "expiry-native",
        "boot_id": str(uuid4()), "server_origin": proxy.origin, "host_token": credentials.agent, "harness": "pi",
    }
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            parent = _Parent(process)
            joined = parent.ask(join)["result"]
            session = joined["session_id"]
            token = instance_file.read_instance(Path(joined["instance_file"])).token
            assert "result" in parent.ask({"op": "heartbeat", "state": HEARTBEAT_STATE})
            message = question(process_api, credentials, send, joined)
            assert parent.ask({"op": "pending"})["result"] == {"messages": [message]}
            # The proxy holds the claim, the worker gives it up as uncertain and asks to end the binding.
            answer = parent.ask({"op": "claim", "key": str(uuid4()), "messages": [message]})
            gave_up = now_ms()  # the service shares this clock; the worker had stopped waiting before its answer came
            assert answer.get("error") == {"code": "REQUEST_UNCERTAIN"}, answer
            assert proxy.end_arrived.wait(30)
            # The binding is still live when the proxy forwards the claim.
            live = db.execute("SELECT ended_at FROM agent_chat.instances WHERE id = %s", (joined["instance_id"],))
            assert live.fetchone()["ended_at"] is None
            # `all` of an empty list is true: without a held claim the wait and the loop below would prove nothing.
            assert proxy.claims
            with proxy.forwarded:
                proxy.release_claims.set()
                assert proxy.forwarded.wait_for(lambda: all(c.status is not None for c in proxy.claims), 30)
            assert recorded(db, session) == NOTHING
            for held in proxy.claims:
                assert (held.status, held.data["error"]["code"]) == (503, "DATABASE_UNAVAILABLE")
                assert EXPIRES_HEADER.lower() in {name.lower() for name in held.headers}
                (expiry,) = [value for name, value in held.headers.items() if name.lower() == EXPIRES_HEADER.lower()]
                assert epoch_ms(expiry) <= gave_up  # no expiry after the moment the worker stopped waiting (#177)
            assert offered(process_api, token) == ([message], False)
            proxy.release_end.set()
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
