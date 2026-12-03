"""Sender receipts (migration 007): non-waking, at most one per message, recipient and state, policy by kind."""

import json
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from psycopg.errors import LockNotAvailable

from agent_chat import auth, deliveries, receipts, sessions, state
from agent_chat.auth import authenticate_producer
from agent_chat.models import (
    COORDINATION_KINDS,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
    Heartbeat,
    Publication,
    ReceiptDelivery,
    StateUpsert,
)
from agent_chat.publication import publish, request_digest
from agent_chat.retention import prune
from agent_chat.storage import connect

EXCLUDED_KINDS = ("status", *COORDINATION_KINDS)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def delivery_enabled():
    return True


def ledger(db, message=None):
    """Every receipt row as (sender, state, recipient), optionally for one message."""
    rows = db.execute(
        """SELECT message_id, sender_session_id, state, recipient_session_id FROM agent_chat.sender_receipts
        ORDER BY created_at, id"""
    ).fetchall()
    return [
        (row["sender_session_id"], row["state"], row["recipient_session_id"])
        for row in rows
        if message is None or row["message_id"] == message
    ]


def wake_ledger(db):
    """Everything a wake or a delivery admission writes, per session."""
    return {
        "attempts": db.execute(
            "SELECT session_id, count(*) AS n FROM agent_chat.delivery_attempts GROUP BY session_id ORDER BY 1"
        ).fetchall(),
        "batches": db.execute("SELECT count(*) AS n FROM agent_chat.delivery_batches").fetchone()["n"],
    }


def clock(db):
    return db.execute("SELECT position FROM agent_chat.event_clock").fetchone()["position"]


def ready(db, actor):
    sessions.heartbeat(db, actor, Heartbeat(native_state="idle", stopped=False, plan_mode=False))


def send(db, actor, room, kind, recipients=(), **fields):
    return publish(
        db, actor, room, uuid4(), Publication(kind=kind, body=f"synthetic {kind}", recipients=recipients, **fields)
    )


def hand(db, actor, message):
    """Claim and settle `handed`, the adapter's report that native output succeeded."""
    grant = deliveries.claim(db, actor, uuid4(), DeliveryClaim(messages=(message,)))
    assert grant["dispatch"] is True
    return deliveries.result(db, actor, grant["attempt"]["id"], DeliveryResult(outcome="handed"))


@pytest.mark.parametrize(
    ("kind", "requested", "expected"),
    [
        ("question", False, True),
        ("question", True, True),
        ("consultation", False, True),
        ("message", False, False),
        ("message", True, True),
        ("reply", False, False),
        ("reply", True, True),
        *((kind, requested, False) for kind in EXCLUDED_KINDS for requested in (False, True)),
    ],
)
def test_the_policy_by_kind(kind, requested, expected):
    assert receipts.eligible(kind, requested, uuid4()) is expected
    # An operator or browser publication has no sending session to notify.
    assert receipts.eligible(kind, requested, None) is False


def test_a_question_gets_one_handed_and_one_acked_receipt_and_nothing_wakes(db, actors):
    room, sender, target, _ = actors
    ready(db, sender)
    ready(db, target)
    question = send(db, sender, room, "question", (target.session_id,))["id"]
    assert ledger(db) == []
    hand(db, target, question)
    assert ledger(db) == [(sender.session_id, "handed", target.session_id)]
    # The receipt neither admits nor offers anything to the sender, and charges no wake budget.
    before = wake_ledger(db)
    assert [row["session_id"] for row in before["attempts"]] == [target.session_id]
    assert deliveries.budget(db, sender.session_id)["used"] == 0
    assert deliveries.pending(db, sender)["messages"] == []
    position = clock(db)
    receipts.acknowledge(db, target, question)
    assert clock(db) == position + 1  # the existing receipt event only; the ledger writes no replay event
    assert ledger(db) == [
        (sender.session_id, "handed", target.session_id),
        (sender.session_id, "acked", target.session_id),
    ]
    receipts.acknowledge(db, target, question)
    assert len(ledger(db)) == 2
    assert clock(db) == position + 1
    assert wake_ledger(db) == before
    assert deliveries.budget(db, sender.session_id)["used"] == 0
    assert deliveries.pending(db, sender)["messages"] == []


def test_a_settlement_other_than_handed_creates_no_receipt(db, actors):
    room, sender, target, _ = actors
    ready(db, target)
    question = send(db, sender, room, "question", (target.session_id,))["id"]
    grant = deliveries.claim(db, target, uuid4(), DeliveryClaim(messages=(question,)))
    assert ledger(db) == []  # a claim is a reservation, not a handoff
    deliveries.result(db, target, grant["attempt"]["id"], DeliveryResult(outcome="deferred", reason="busy"))
    assert ledger(db) == []


def test_a_plain_message_carries_receipts_only_with_the_opt_in(db, actors):
    room, sender, target, _ = actors
    plain = send(db, sender, room, "message", (target.session_id,))["id"]
    receipts.acknowledge(db, target, plain)
    assert ledger(db, plain) == []
    opted = send(db, sender, room, "message", (target.session_id,), receipts=True)["id"]
    receipts.acknowledge(db, target, opted)
    receipts.acknowledge(db, target, opted)
    assert ledger(db, opted) == [(sender.session_id, "acked", target.session_id)]


@pytest.mark.parametrize("kind", EXCLUDED_KINDS)
def test_an_excluded_kind_carries_no_receipt_even_when_opted_in(db, actors, kind):
    room, sender, target, _ = actors
    message = send(db, sender, room, kind, (target.session_id,), receipts=True)["id"]
    # The opt-in is stored as given; the policy ignores it for this kind.
    stored = db.execute("SELECT receipts_requested FROM agent_chat.messages WHERE id = %s", (message,)).fetchone()
    assert stored["receipts_requested"] is True
    receipts.acknowledge(db, target, message)
    assert ledger(db) == []


def test_each_recipient_gets_its_own_receipt(db, actors, actor_factory):
    room, sender, target, _ = actors
    other = actor_factory(room)
    question = send(db, sender, room, "question", (target.session_id, other.session_id))["id"]
    receipts.acknowledge(db, target, question)
    receipts.acknowledge(db, other, question)
    assert sorted(ledger(db, question), key=str) == sorted(
        [(sender.session_id, "acked", target.session_id), (sender.session_id, "acked", other.session_id)], key=str
    )


def test_a_reply_is_the_replied_receipt_and_its_own_opt_in_covers_only_itself(db, actors):
    room, sender, target, _ = actors
    question = send(db, sender, room, "question", (target.session_id,))["id"]
    reply = send(db, target, room, "reply", reply_to=question, receipts=True)
    # The reply itself is the `replied` receipt: no ledger row records it.
    assert ledger(db) == []
    assert reply["recipients"] == [sender.session_id]
    receipts.acknowledge(db, sender, reply["id"])
    assert ledger(db, reply["id"]) == [(target.session_id, "acked", sender.session_id)]
    assert ledger(db, question) == []


def test_an_operator_question_has_no_sender_to_notify(db, actors):
    room, _sender, target, operator = actors
    question = send(db, operator, room, "question", (target.session_id,))["id"]
    receipts.acknowledge(db, target, question)
    assert ledger(db) == []


def test_a_room_state_record_creates_no_receipt(db, actors, make_producer):
    room, _sender, _target, _ = actors
    producer = authenticate_producer(db, make_producer().token)
    entry = {"state_key": "validation-lease:node-a:leaf", "value": {"held": True}, "ttl_seconds": 60}
    state.upsert(db, producer, room, StateUpsert.model_validate({"entries": [entry]}))
    assert ledger(db) == []


def test_the_opt_in_is_part_of_the_digest_only_when_set():
    room = UUID(int=7)
    plain = request_digest(room, Publication(kind="message", body="same request"))
    explicit = request_digest(room, Publication(kind="message", body="same request", receipts=False))
    opted = request_digest(room, Publication(kind="message", body="same request", receipts=True))
    assert plain == explicit != opted
    # A request stored before migration 007 was hashed without the field; without the opt-in it still matches.
    legacy = {"kind": "message", "body": "same request", "recipients": [], "thread_id": None, "reply_to": None}
    encoded = json.dumps(
        {"room_id": str(room), "request": legacy}, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    legacy_digest = sha256(encoded.encode("utf-8")).hexdigest()
    # The digest the pre-007 code (8c36e42cc) computes for this request.
    assert legacy_digest == "dea1909c95fb58529eac7931140ddd0a37ce83e77c888eaa11f827c19d19542d"
    assert plain == legacy_digest
    assert explicit == legacy_digest
    assert opted != legacy_digest


def test_the_feed_hides_a_redacted_message_and_retention_collects_its_receipts(db, actors):
    room, sender, target, _ = actors
    question = send(db, sender, room, "question", (target.session_id,))["id"]
    receipts.acknowledge(db, target, question)
    (row,) = receipts.sender_feed(db, sender)["receipts"]
    assert row["message_id"] == question and row["state"] == "acked"
    db.execute(
        "UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 hour' WHERE id = %s", (question,)
    )
    assert receipts.sender_feed(db, sender)["receipts"] == []
    db.execute(
        "UPDATE agent_chat.events SET created_at = clock_timestamp() - interval '721 hours' WHERE message_id = %s",
        (question,),
    )
    assert prune(db)["deleted"] == 1
    assert db.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s", (question,)).fetchone() is None
    assert ledger(db) == []


def test_the_feed_shows_only_rooms_the_session_may_still_read(db, actors):
    room, sender, target, _ = actors
    question = send(db, sender, room, "question", (target.session_id,))["id"]
    receipts.acknowledge(db, target, question)
    assert len(receipts.sender_feed(db, sender)["receipts"]) == 1
    db.execute("DELETE FROM agent_chat.memberships WHERE session_id = %s", (sender.session_id,))
    assert receipts.sender_feed(db, sender)["receipts"] == []
    assert len(ledger(db)) == 1  # hidden, not deleted


def test_the_feed_is_oldest_first_and_bounded(db, actors):
    room, sender, target, _ = actors
    for _ in range(receipts.RECEIPT_FEED_LIMIT + 1):
        receipts.acknowledge(db, target, send(db, sender, room, "question", (target.session_id,))["id"])
    rows = receipts.sender_feed(db, sender)["receipts"]
    assert len(rows) == receipts.RECEIPT_FEED_LIMIT
    assert [row["created_at"] for row in rows] == sorted(row["created_at"] for row in rows)
    receipts.mark_delivered(db, sender, ReceiptDelivery(receipts=tuple(row["id"] for row in rows)))
    assert len(receipts.sender_feed(db, sender)["receipts"]) == 1


def test_feed_and_delivered_marks_are_owner_scoped_and_idempotent_over_http(process_api, credentials, register, db):
    http_api = process_api.request
    sender_token, sender = register(process_api, credentials, "sender")
    target_token, target = register(process_api, credentials, "target")
    status, question = http_api(
        "POST",
        f"/v1/rooms/{credentials.room}/messages",
        {"kind": "question", "body": "synthetic", "recipients": [target["session_id"]]},
        sender_token,
        {"Idempotency-Key": str(uuid4())},
    )
    assert status == 200
    assert http_api("POST", f"/v1/messages/{question['id']}/ack", {}, target_token)[0] == 200
    status, feed = http_api("GET", "/v1/instance/receipts", token=sender_token)
    assert status == 200 and feed["session_id"] == sender["session_id"]
    assert feed["instance_id"] == sender["instance_id"]
    (row,) = feed["receipts"]
    assert set(row) == {
        "id", "message_id", "state", "recipient_session_id", "recipient_harness", "recipient_host", "created_at"
    }
    assert (row["message_id"], row["state"], row["recipient_session_id"]) == (
        question["id"], "acked", target["session_id"]
    )
    assert (row["recipient_harness"], row["recipient_host"]) == ("pi", "synthetic-host")
    # The recipient sees none of the sender's receipts and cannot mark them.
    assert http_api("GET", "/v1/instance/receipts", token=target_token)[1]["receipts"] == []
    marked = http_api("POST", "/v1/instance/receipts/delivered", {"receipts": [row["id"]]}, target_token)
    assert marked == (200, {"session_id": target["session_id"], "instance_id": target["instance_id"], "delivered": []})
    assert http_api("GET", "/v1/instance/receipts", token=sender_token)[1]["receipts"] == [row]
    # The owner marks it; a foreign or unknown ID beside it is ignored, and a repeat is the same answer.
    payload = {"receipts": [row["id"], str(uuid4())]}
    first = http_api("POST", "/v1/instance/receipts/delivered", payload, sender_token)
    assert first == (200, {"session_id": sender["session_id"], "instance_id": sender["instance_id"],
                           "delivered": [row["id"]]})
    delivered_at = db.execute("SELECT delivered_at FROM agent_chat.sender_receipts").fetchone()["delivered_at"]
    assert delivered_at is not None
    assert http_api("POST", "/v1/instance/receipts/delivered", payload, sender_token) == first
    assert db.execute("SELECT delivered_at FROM agent_chat.sender_receipts").fetchone()["delivered_at"] == delivered_at
    assert http_api("GET", "/v1/instance/receipts", token=sender_token)[1]["receipts"] == []


def test_the_feed_route_reports_the_muted_flag_of_its_own_session_over_http(process_api, credentials, register):
    """A receipt waits while its session is muted, so the feed route carries the flag: a reader needs no `status`."""
    http_api = process_api.request
    sender_token, sender = register(process_api, credentials, "sender")
    target_token, target = register(process_api, credentials, "target")

    def flags():
        feeds = [
            http_api("GET", "/v1/instance/receipts/feed", token=token)[1] for token in (sender_token, target_token)
        ]
        assert all(set(feed) == {"instance_id", "session_id", "receipts", "muted"} for feed in feeds)
        return [feed["muted"] for feed in feeds]

    assert flags() == [False, False]
    assert http_api("POST", f"/v1/sessions/{sender['session_id']}/mute", {"muted": True}, sender_token)[0] == 200
    assert flags() == [True, False]  # the flag is the reader's own, not another session's
    assert http_api("POST", f"/v1/sessions/{target['session_id']}/mute", {"muted": True}, target_token)[0] == 200
    assert http_api("POST", f"/v1/sessions/{sender['session_id']}/mute", {"muted": False}, sender_token)[0] == 200
    assert flags() == [False, True]


def test_the_released_receipts_route_keeps_its_answer_and_the_feed_route_adds_only_the_flag_over_http(
    process_api, credentials, register
):
    """Workers of earlier releases read `GET /v1/instance/receipts`: its answer has exactly the keys it always had."""
    http_api = process_api.request
    sender_token, sender = register(process_api, credentials, "sender")
    target_token, target = register(process_api, credentials, "target")
    status, question = http_api(
        "POST",
        f"/v1/rooms/{credentials.room}/messages",
        {"kind": "question", "body": "synthetic", "recipients": [target["session_id"]]},
        sender_token,
        {"Idempotency-Key": str(uuid4())},
    )
    assert status == 200
    assert http_api("POST", f"/v1/messages/{question['id']}/ack", {}, target_token)[0] == 200
    identity = {"instance_id": sender["instance_id"], "session_id": sender["session_id"]}
    for muted in (False, True):
        assert http_api("POST", f"/v1/sessions/{sender['session_id']}/mute", {"muted": muted}, sender_token)[0] == 200
        status, released = http_api("GET", "/v1/instance/receipts", token=sender_token)
        assert status == 200 and set(released) == {"instance_id", "session_id", "receipts"}  # no flag, muted or not
        status, feed = http_api("GET", "/v1/instance/receipts/feed", token=sender_token)
        assert status == 200 and feed == {**released, "muted": muted}  # the same ledger, and the flag besides
        assert {key: released[key] for key in identity} == identity and len(released["receipts"]) == 1


def test_the_mark_route_of_the_feed_marks_over_http_and_the_released_mark_route_keeps_its_answer(
    process_api, credentials, register
):
    """The mark that goes with the feed has its own name, which a server of an earlier release lacks.

    A mark kept across a rollback of the server then answers NOT_FOUND from the router and takes no clock. The released
    route marks as before for a worker of an earlier release: the two are one mark under two names.
    """
    http_api = process_api.request
    sender_token, sender = register(process_api, credentials, "sender")
    target_token, target = register(process_api, credentials, "target")
    for _ in range(2):
        status, question = http_api(
            "POST",
            f"/v1/rooms/{credentials.room}/messages",
            {"kind": "question", "body": "synthetic", "recipients": [target["session_id"]]},
            sender_token,
            {"Idempotency-Key": str(uuid4())},
        )
        assert status == 200
        assert http_api("POST", f"/v1/messages/{question['id']}/ack", {}, target_token)[0] == 200
    feed_route, mark_route = "/v1/instance/receipts/feed", "/v1/instance/receipts/feed/delivered"
    status, feed = http_api("GET", feed_route, token=sender_token)
    assert status == 200
    first, second = (row["id"] for row in feed["receipts"])
    sender_answer = {"instance_id": sender["instance_id"], "session_id": sender["session_id"]}
    target_answer = {"instance_id": target["instance_id"], "session_id": target["session_id"]}
    # The recipient marks nothing of the sender's.
    foreign = http_api("POST", mark_route, {"receipts": [first]}, target_token)
    assert foreign == (200, {**target_answer, "delivered": []})
    assert len(http_api("GET", feed_route, token=sender_token)[1]["receipts"]) == 2
    # The owner marks its own; an unknown ID beside it is ignored, and a repeat is the same answer.
    payload = {"receipts": [first, str(uuid4())]}
    marked = http_api("POST", mark_route, payload, sender_token)
    assert marked == (200, {**sender_answer, "delivered": [first]})
    assert http_api("POST", mark_route, payload, sender_token) == marked
    assert [row["id"] for row in http_api("GET", feed_route, token=sender_token)[1]["receipts"]] == [second]
    # The released route is still there, with the answer it always had, and marks the other.
    released = http_api("POST", "/v1/instance/receipts/delivered", {"receipts": [second]}, sender_token)
    assert released == (200, {**sender_answer, "delivered": [second]})
    assert http_api("GET", feed_route, token=sender_token)[1]["receipts"] == []
    # The same strict shape as the released mark.
    for invalid in ({}, {"receipts": []}, {"receipts": ["x"]}, {"receipts": [first], "extra": True}):
        status, body = http_api("POST", mark_route, invalid, sender_token)
        assert (status, body["error"]["code"]) == (422, "INVALID_REQUEST")


@pytest.mark.parametrize(
    "payload", [{}, {"receipts": []}, {"receipts": ["x"]}, {"receipts": [str(uuid4())] * 51}, {"receipts": 1},
                {"receipts": [str(uuid4())], "extra": True}],
)
def test_a_delivered_mark_is_strictly_shaped(process_api, credentials, register, payload):
    token, _ = register(process_api, credentials, "sender")
    status, body = process_api.request("POST", "/v1/instance/receipts/delivered", payload, token)
    assert (status, body["error"]["code"]) == (422, "INVALID_REQUEST")


def test_only_a_live_instance_reads_or_marks_receipts(http_api, credentials):
    for method, path, payload in (
        ("GET", "/v1/instance/receipts", None),
        ("GET", "/v1/instance/receipts/feed", None),
        ("POST", "/v1/instance/receipts/delivered", {"receipts": [str(uuid4())]}),
        ("POST", "/v1/instance/receipts/feed/delivered", {"receipts": [str(uuid4())]}),
    ):
        status, body = http_api(method, path, payload, credentials.operator)
        assert (status, body["error"]["code"]) == (403, "SESSION_FORBIDDEN")
        status, body = http_api(method, path, payload, credentials.agent)
        assert (status, body["error"]["code"]) == (401, "UNAUTHENTICATED")


def test_an_ended_instance_cannot_read_its_receipts(db, actors):
    room, sender, target, _ = actors
    receipts.acknowledge(db, target, send(db, sender, room, "question", (target.session_id,))["id"])
    db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %s", (sender.instance_id,))
    for call in (
        lambda: receipts.sender_feed(db, sender),
        lambda: receipts.mark_delivered(db, sender, ReceiptDelivery(receipts=(uuid4(),))),
    ):
        with pytest.raises(ChatError, match="^STALE_INSTANCE$"):
            call()


def test_a_receipts_read_that_stalls_holds_the_instance_row_for_a_concurrent_pending(
    http_api, credentials, register, lock_wait, monkeypatch
):
    """The server serializes one instance's requests on its row, receipts included, whoever still waits for them.

    A receipts read that stops after `lock_actor` keeps the row until its transaction ends, also when its client
    has gone: the worker abandons a read at its 2 s deadline, and the server does not know. A `pending` of the same
    instance parks behind it, answers once it ends, and ends with a coded outage only after the service's 3 s lock
    limit. This is a residual of every client-side design; it is measured here, not removed.
    """
    port = http_api.args[0]
    token, _ = register(SimpleNamespace(request=http_api), credentials, "row-lock")
    real = receipts.visible
    stall = SimpleNamespace(entered=Event(), release=Event())

    def stalled(db, actor, **kwargs):
        stall.entered.set()
        stall.release.wait(10)
        return real(db, actor, **kwargs)

    monkeypatch.setattr(receipts, "visible", stalled)

    def abandon_a_read():
        """Send the read and walk away, as the worker does at its deadline."""
        stall.entered, stall.release = Event(), Event()
        client = HTTPConnection("127.0.0.1", port, timeout=5)
        client.request("GET", "/v1/instance/receipts", headers={"Authorization": "Bearer " + token})
        assert stall.entered.wait(5), "the read never reached its stall"
        client.close()

    def ask(answers):
        started = monotonic()
        answer = http_api("GET", "/v1/instance/deliveries/pending", token=token)
        answers.append((answer, started, monotonic()))

    # The holder ends after 1 s: the pending parked behind an abandoned read answers, and only after it ended.
    abandon_a_read()
    answers = []
    waiter = Thread(target=ask, args=(answers,))
    waiter.start()
    lock_wait("agent_chat.instances")
    sleep(1)
    released = monotonic()
    stall.release.set()
    waiter.join(8)
    assert len(answers) == 1
    (status, body), started, ended = answers[0]
    assert (status, body["messages"]) == (200, [])
    assert ended >= released and ended - started < 3

    # The holder outlasts the lock limit: the pending ends with the database outage code, after about 3 s.
    abandon_a_read()
    answers = []
    waiter = Thread(target=ask, args=(answers,))
    waiter.start()
    waiter.join(8)
    assert len(answers) == 1
    (status, body), started, ended = answers[0]
    assert (status, body["error"]["code"]) == (503, "DATABASE_UNAVAILABLE")
    assert 2.9 <= ended - started < 5
    stall.release.set()

    # The abandoned read ends too, and the row is free again: the next pending answers.
    answers = []
    ask(answers)
    assert answers[0][0][0] == 200


def test_a_real_worker_ends_a_held_receipts_read_on_the_cancel_signal_and_serves_the_next_pending(
    http_api, credentials, tmp_path, monkeypatch
):
    """The cancel signal and the server's row lock together, through the real worker process and a real SIGUSR1.

    Cancelling ends the client's wait, not the server's transaction. The worker answers at once and keeps serving;
    the next `pending` of the same instance waits for the row, and ends as the brief outage the receivers already
    tolerate if the transaction outlasts the client's 3 s socket timeout.
    """
    directory = tmp_path / "binding"
    directory.mkdir(mode=0o700)
    join = {
        "id": 0, "op": "join", "enabled": True, "directory": str(directory), "native_session_id": "cancel-native",
        "boot_id": str(uuid4()), "server_origin": f"http://127.0.0.1:{http_api.args[0]}",
        "host_token": credentials.agent, "harness": "pi",
    }
    stall = SimpleNamespace(armed=False, entered=Event(), release=Event())
    real = receipts.visible

    def held(db, actor, **kwargs):
        if stall.armed:
            stall.entered.set()
            stall.release.wait(10)
        return real(db, actor, **kwargs)

    monkeypatch.setattr(receipts, "visible", held)

    def ask(process, request):
        process.stdin.write(json.dumps(request) + "\n")
        process.stdin.flush()
        return json.loads(process.stdout.readline())

    with subprocess.Popen(
        [sys.executable, "-m", "agent_chat.instance_worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=ROOT, env={},
    ) as process:
        try:
            joined = ask(process, join)["result"]
            assert joined["capabilities"] == ["receipts-cancel"]
            # A signal while the worker is idle is for the request that follows, and no other. Whether the worker reads
            # it before or after that request begins, the answer is the same, and the next request is served.
            process.send_signal(signal.SIGUSR1)
            assert ask(process, {"id": 1, "op": "receipts"}) == {"id": 1, "result": {"refused": "CLI_INTERRUPTED"}}
            # A status read, not a pending: an empty pending is answered from the worker's own backoff for two seconds.
            served = ask(process, {"id": 2, "op": "status"})["result"]
            assert served["instance_id"] == joined["instance_id"] and "refused" not in served
            # A read that the server holds, and a signal sent once it is in the server's hands.
            stall.armed = True
            process.stdin.write(json.dumps({"id": 3, "op": "receipts"}) + "\n")
            process.stdin.flush()
            assert stall.entered.wait(10)
            started = monotonic()
            process.send_signal(signal.SIGUSR1)
            assert json.loads(process.stdout.readline()) == {"id": 3, "result": {"refused": "CLI_INTERRUPTED"}}
            assert monotonic() - started < 1.5  # the worker's own deadline is 2 s: the signal ended it
            # The abandoned read still holds the instance row on the server, so a pending now waits for it. It ends as
            # an outage that the worker tolerates and the receivers read as brief: no rejoin, and chat stays on.
            asked = monotonic()
            answer = ask(process, {"id": 4, "op": "pending"})
            assert answer["result"]["refused"] in {"SERVICE_UNAVAILABLE", "TRANSPORT_UNAVAILABLE"}
            assert 2.5 < monotonic() - asked < 7
            assert process.poll() is None
            # The server's transaction ends, and the same worker serves the next pending.
            stall.release.set()
            assert ask(process, {"id": 5, "op": "pending"}) == {"id": 5, "result": {"messages": []}}
            assert process.stdin is not None
            process.stdin.close()
            process.wait(timeout=30)
            assert process.returncode == 0 and process.stderr is not None and process.stderr.read() == ""
        finally:
            stall.release.set()
            if process.poll() is None:
                process.kill()


# Receipts take no event clock (#176). What a stalled receipts transaction may still hold is the rows below.

#: Seconds the settle of another instance may take while a receipts transaction stalls. The service ends a lock wait
#: after 3 s (`agent_chat.storage.LOCK_TIMEOUT_MS`), so a settle queued behind the event clock cannot meet this bound.
SETTLE_BOUND = 2

#: What the receipts transaction of the sender locks for authorization, and the statement that revokes it.
#: Each entry is the revoking statement and the fragment its lock wait shows in `pg_stat_activity`.
REVOCATIONS = {
    "grant": (
        "DELETE FROM agent_chat.principal_rooms WHERE principal_id = %(principal)s AND room_id = %(room)s",
        "DELETE FROM agent_chat.principal_rooms",
    ),
    "membership": (
        "DELETE FROM agent_chat.memberships WHERE session_id = %(session)s",
        "DELETE FROM agent_chat.memberships",
    ),
    "principal": (
        "UPDATE agent_chat.principals SET revoked = true WHERE id = %(principal)s",
        "UPDATE agent_chat.principals",
    ),
    "instance": (
        "UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %(instance)s",
        "UPDATE agent_chat.instances",
    ),
}

#: The row a revocation deletes, locked by another transaction, and the fragment a feed that waits on it shows.
HELD_ACCESS = {
    "grant": (
        "SELECT 1 FROM agent_chat.principal_rooms "
        "WHERE principal_id = %(principal)s AND room_id = %(room)s FOR UPDATE",
        "agent_chat.principal_rooms",
    ),
    "membership": (
        "SELECT 1 FROM agent_chat.memberships WHERE session_id = %(session)s FOR UPDATE",
        "agent_chat.memberships",
    ),
}


def access(room, actor):
    return {
        "principal": actor.principal_id, "room": room, "session": actor.session_id, "instance": actor.instance_id
    }


def other_instance_attempt(db, room, operator, actor_factory):
    """A second ready instance with a granted, unsettled attempt on an operator question: it shares no row with
    the sender, so only the event clock can make its settle wait on a receipts transaction."""
    other = actor_factory(room)
    ready(db, other)
    question = send(db, operator, room, "question", (other.session_id,))["id"]
    grant = deliveries.claim(db, other, uuid4(), DeliveryClaim(messages=(question,)))
    assert grant["dispatch"] is True
    return other, grant["attempt"]["id"]


def settle_in_thread(pool, database, other, attempt):
    def settle():
        with connect(database) as connection:
            return deliveries.result(connection, other, attempt, DeliveryResult(outcome="handed"))

    return pool.submit(settle)


def assert_settled_within_bound(db, settling, attempt):
    done, _ = wait({settling}, timeout=SETTLE_BOUND)
    assert done, "the settle of another instance waited for a stalled receipts transaction"
    assert settling.result()["outcome"] == "handed"
    # Recorded and committed while the receipts transaction is still open.
    recorded = db.execute("SELECT outcome FROM agent_chat.delivery_attempts WHERE id = %s", (attempt,)).fetchone()
    assert recorded == {"outcome": "handed"}


def test_a_stalled_feed_read_does_not_delay_the_settle_of_another_instance(
    db, database, actors, actor_factory, lock_wait
):
    """The feed used to hold the event clock shared for its whole transaction, and a settle takes it exclusively."""
    room, sender, target, operator = actors
    receipts.acknowledge(db, target, send(db, sender, room, "question", (target.session_id,))["id"])
    other, attempt = other_instance_attempt(db, room, operator, actor_factory)

    def read():
        with connect(database) as reader:
            return receipts.sender_feed(reader, sender)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            # Another transaction holds the sender's membership row, so the feed waits inside `visible`.
            db.execute("SELECT 1 FROM agent_chat.memberships WHERE session_id = %s FOR UPDATE", (sender.session_id,))
            reading = pool.submit(read)
            lock_wait("agent_chat.memberships", timeout=5)
            assert_settled_within_bound(db, settle_in_thread(pool, database, other, attempt), attempt)
            assert not reading.done()
        (row,) = reading.result(timeout=5)["receipts"]
    assert row["state"] == "acked"


def test_a_stalled_delivered_mark_does_not_delay_the_settle_of_another_instance(
    db, database, actors, actor_factory, lock_wait
):
    """The mark used to hold the event clock shared while its UPDATE waited on a receipt row."""
    room, sender, target, operator = actors
    receipts.acknowledge(db, target, send(db, sender, room, "question", (target.session_id,))["id"])
    (receipt,) = receipts.sender_feed(db, sender)["receipts"]
    other, attempt = other_instance_attempt(db, room, operator, actor_factory)

    def mark():
        with connect(database) as writer:
            return receipts.mark_delivered(writer, sender, ReceiptDelivery(receipts=(receipt["id"],)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.sender_receipts WHERE id = %s FOR UPDATE", (receipt["id"],))
            marking = pool.submit(mark)
            lock_wait("SET delivered_at", timeout=5)
            assert_settled_within_bound(db, settle_in_thread(pool, database, other, attempt), attempt)
            assert not marking.done()
        assert marking.result(timeout=5)["delivered"] == [receipt["id"]]


@pytest.mark.parametrize(
    ("call", "change"),
    [
        ("feed", "grant"),
        ("feed", "membership"),
        ("feed", "principal"),
        ("feed", "instance"),
        ("mark", "principal"),
        ("mark", "instance"),
    ],
)
def test_an_open_receipts_transaction_holds_the_sender_access_until_it_commits(
    db, database, actors, lock_wait, call, change
):
    """Without the clock, the row locks of `lock_agent` and `visible` are the whole authorization of a receipts
    call, so a revocation must still wait for the transaction that read under it."""
    room, sender, _target, _operator = actors
    statement, fragment = REVOCATIONS[change]
    params = access(room, sender)

    def revoke():
        with connect(database) as other:
            return other.execute(statement, params).rowcount

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            if call == "feed":
                receipts.sender_feed(db, sender)
            else:
                receipts.mark_delivered(db, sender, ReceiptDelivery(receipts=(uuid4(),)))
            pending = pool.submit(revoke)
            lock_wait(fragment, timeout=5)
            assert not pending.done(), "a revocation overtook the receipts transaction that was reading under it"
        assert pending.result(timeout=5) == 1


@pytest.mark.parametrize("revoked", ["grant", "membership"])
def test_a_feed_that_waited_behind_a_revocation_shows_no_receipt_of_the_room(db, database, actors, lock_wait, revoked):
    room, sender, target, _operator = actors
    receipts.acknowledge(db, target, send(db, sender, room, "question", (target.session_id,))["id"])
    assert len(receipts.sender_feed(db, sender)["receipts"]) == 1  # The same reader sees it before the revocation.
    params = access(room, sender)
    hold, held_fragment = HELD_ACCESS[revoked]
    revoke, _ = REVOCATIONS[revoked]

    def read():
        with connect(database) as reader:
            return receipts.sender_feed(reader, sender)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute(hold, params)
            reading = pool.submit(read)
            lock_wait(held_fragment, timeout=5)
            assert not reading.done()
            assert db.execute(revoke, params).rowcount == 1
        feed = reading.result(timeout=5)
    assert feed["receipts"] == []
    assert len(ledger(db)) == 1  # Hidden, not deleted.


def test_a_delivered_mark_locks_its_messages_in_retention_order_before_any_receipt_row(
    db, database, actors, lock_wait
):
    """Prune deletes a tombstoned message and, by cascade, its receipts, locking messages by `expires_at, id`.
    Without the clock, a mark that locked receipt rows first could deadlock with that cascade. So it locks the
    messages in prune's order first, and while it waits for one it holds no receipt row.

    A literal deadlock cannot be forced here: the order of the cascade and the order in which an UPDATE locks
    rows are the planner's. The order of the mark's own locks can be observed, and it is what removes the cycle.
    """
    room, sender, target, _operator = actors
    # The later-expiring message has the smaller id and the older receipt, so that neither the id order nor
    # the order of creation is the retention order.
    late, early = sorted((send(db, sender, room, "question", (target.session_id,))["id"] for _ in range(2)), key=str)
    for message in (late, early):
        receipts.acknowledge(db, target, message)
    for message, hours in ((late, 2), (early, 1)):
        db.execute(
            "UPDATE agent_chat.messages SET expires_at = clock_timestamp() + make_interval(hours => %s) WHERE id = %s",
            (hours, message),
        )
    delivered = sorted(row["id"] for row in receipts.sender_feed(db, sender)["receipts"])
    assert len(delivered) == 2

    def mark():
        with connect(database) as writer:
            return receipts.mark_delivered(writer, sender, ReceiptDelivery(receipts=tuple(delivered)))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            # A stand-in for prune, which holds the later message while it works through its batch.
            db.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s FOR UPDATE", (late,))
            marking = pool.submit(mark)
            lock_wait("agent_chat.messages", timeout=5)
            with connect(database) as probe:
                # The mark holds the earlier message, so a prune that wanted it would wait: no crossed order.
                with pytest.raises(LockNotAvailable):
                    probe.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s FOR UPDATE NOWAIT", (early,))
                # It holds no receipt row yet, so the cascade of a prune cannot wait on it either.
                locked = probe.execute(
                    "SELECT id FROM agent_chat.sender_receipts WHERE sender_session_id = %s FOR UPDATE NOWAIT",
                    (sender.session_id,),
                ).fetchall()
                assert sorted(row["id"] for row in locked) == delivered
            assert not marking.done()
        assert marking.result(timeout=5)["delivered"] == delivered


def wait_until_finished_or_waiting(lock_wait, future, fragment, timeout=5):
    """Return once `future` has finished, or waits on a row lock inside a statement containing `fragment`."""
    deadline = time.monotonic() + timeout
    while not future.done():
        try:
            return lock_wait(fragment, timeout=0)
        except AssertionError:  # `lock_wait` reports "not waiting yet" as a failed assertion.
            assert time.monotonic() < deadline, "the call neither finished nor waited on a row lock: " + fragment
            wait({future}, timeout=0.01)


def test_prune_skips_a_message_a_stalled_mark_holds_and_never_waits_for_it(
    db, database, actors, actor_factory, lock_wait
):
    """Prune holds the event clock for its whole transaction, so a wait inside it delays every event writer.
    A mark holds its messages `FOR KEY SHARE` while its UPDATE waits for a receipt row, here one that another
    transaction holds. Prune must redact the expired message that the mark holds, which `FOR NO KEY UPDATE` allows,
    and skip the leaf that the mark holds, which a leaf delete would wait for. The settle of another instance,
    started once prune has finished or waits, must complete. After the release the mark completes and a second
    prune collects the leaf.
    """
    room, sender, target, operator = actors
    leaf = send(db, sender, room, "question", (target.session_id,))["id"]
    receipts.acknowledge(db, target, leaf)
    redacted = send(db, sender, room, "question", (target.session_id,))["id"]
    receipts.acknowledge(db, target, redacted)
    receipt_of = {row["message_id"]: row["id"] for row in receipts.sender_feed(db, sender)["receipts"]}
    both = sorted(receipt_of.values())
    assert len(both) == 2
    # An earlier prune tombstones the leaf, which expires first, but its events keep it. They age out in the prune
    # under test, and that makes the leaf collectable. The other message expires later and keeps its body and its
    # events, so the prune under test redacts it and does not collect it.
    db.execute(
        "UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '2 hours' WHERE id = %s", (leaf,)
    )
    earlier = prune(db)
    assert (earlier["redacted"], earlier["deleted"]) == (1, 0)
    db.execute(
        "UPDATE agent_chat.events SET created_at = clock_timestamp() - interval '721 hours' WHERE message_id = %s",
        (leaf,),
    )
    db.execute(
        "UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 hour' WHERE id = %s", (redacted,)
    )
    other, attempt = other_instance_attempt(db, room, operator, actor_factory)

    def run_prune():
        with connect(database) as pruner:
            return prune(pruner)

    def mark():
        with connect(database) as writer:
            return receipts.mark_delivered(writer, sender, ReceiptDelivery(receipts=tuple(both)))

    with ThreadPoolExecutor(max_workers=3) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.sender_receipts WHERE id = %s FOR UPDATE", (receipt_of[redacted],))
            marking = pool.submit(mark)
            lock_wait("SET delivered_at", timeout=5)  # The mark holds both messages and waits for the receipt row.
            pruning = pool.submit(run_prune)
            wait_until_finished_or_waiting(lock_wait, pruning, "agent_chat.messages")
            assert_settled_within_bound(db, settle_in_thread(pool, database, other, attempt), attempt)
            assert pruning.done(), "prune waited for a message that a stalled mark holds"
            assert not marking.done()
            first = pruning.result()
            assert (first["redacted"], first["deleted"]) == (1, 0)
            assert db.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s", (leaf,)).fetchone() is not None
        assert marking.result(timeout=5)["delivered"] == both
    second = prune(db)
    assert (second["redacted"], second["deleted"]) == (0, 1)
    assert db.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s", (leaf,)).fetchone() is None
    (kept,) = db.execute("SELECT id, delivered_at IS NOT NULL AS delivered FROM agent_chat.sender_receipts").fetchall()
    assert (kept["id"], kept["delivered"]) == (receipt_of[redacted], True)


def test_prune_skips_a_lapsed_instance_a_receipts_call_holds_and_never_waits_for_it(
    db, database, actors, actor_factory, lock_wait, monkeypatch
):
    """`lock_actor` locks the instance row `FOR UPDATE` and checks the lease in a second statement, so a receipts call
    on a lapsed instance holds that row, without the event clock, between the two. Prune holds the clock for its whole
    transaction and ends an instance that lapsed a day ago, so a wait for that row would delay every event writer. It
    must skip the instance and leave it to a later pass. The feed here is held between its lock and its check. The
    settle of another instance, started once prune has finished or waits, must complete. After the release the feed
    fails with the lease error, and a second prune ends the instance.
    """
    room, sender, _target, operator = actors
    other, attempt = other_instance_attempt(db, room, operator, actor_factory)
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '25 hours' WHERE id = %s",
        (sender.instance_id,),
    )
    checking, release = Event(), Event()
    lease_check = auth.require_live

    def held_check(connection, actor):
        if actor.instance_id == sender.instance_id:
            checking.set()
            assert release.wait(timeout=10), "the test never released the lease check"
        return lease_check(connection, actor)

    monkeypatch.setattr(auth, "require_live", held_check)

    def read():
        with connect(database) as reader:
            return receipts.sender_feed(reader, sender)

    def run_prune():
        with connect(database) as pruner:
            return prune(pruner)

    def ended():
        row = db.execute("SELECT ended_at FROM agent_chat.instances WHERE id = %s", (sender.instance_id,)).fetchone()
        return row["ended_at"] is not None

    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            reading = pool.submit(read)
            assert checking.wait(timeout=5), "the feed never reached its lease check"
            pruning = pool.submit(run_prune)
            wait_until_finished_or_waiting(lock_wait, pruning, "agent_chat.instances")
            assert_settled_within_bound(db, settle_in_thread(pool, database, other, attempt), attempt)
            assert pruning.done(), "prune waited for a lapsed instance that a receipts call holds"
            assert not reading.done()
            assert pruning.result()["ended_instances"] == 0
            assert not ended()
        finally:
            release.set()
        with pytest.raises(ChatError, match="^STALE_INSTANCE$"):
            reading.result(timeout=5)
    assert prune(db)["ended_instances"] == 1
    assert ended()


def test_a_delivered_mark_breaks_an_expiry_tie_by_message_id(db, database, actors, lock_wait):
    """Prune orders messages by `expires_at, id`. Of two that expire at the same instant the mark takes the lower id
    first, so while it waits for the higher one it holds the lower one and no receipt row.

    Without that tie-break a tie keeps the order of the plan: the heap order of the receipts for the bitmap scan the
    planner picks, their id order for an index scan. So the higher message gets the receipt that is created first and
    has the lower id, and it comes first in either.
    """
    room, sender, target, _operator = actors
    low, high = sorted((send(db, sender, room, "question", (target.session_id,))["id"] for _ in range(2)), key=str)
    for message, number in ((high, 1), (low, 2)):
        receipts.acknowledge(db, target, message)
        db.execute("UPDATE agent_chat.sender_receipts SET id = %s WHERE message_id = %s", (UUID(int=number), message))
    db.execute(
        "UPDATE agent_chat.messages SET expires_at = now() + interval '1 hour' WHERE id = ANY(%s)", ([low, high],)
    )
    delivered = sorted(row["id"] for row in receipts.sender_feed(db, sender)["receipts"])
    assert len(delivered) == 2

    def mark():
        with connect(database) as writer:
            return receipts.mark_delivered(writer, sender, ReceiptDelivery(receipts=tuple(delivered)))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            # A stand-in for prune, which holds the higher message while it works through its batch.
            db.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s FOR UPDATE", (high,))
            marking = pool.submit(mark)
            lock_wait("agent_chat.messages", timeout=5)
            with connect(database) as probe:
                # The mark holds the lower message, so a prune that wanted it would wait: no crossed order.
                with pytest.raises(LockNotAvailable):
                    probe.execute("SELECT 1 FROM agent_chat.messages WHERE id = %s FOR UPDATE NOWAIT", (low,))
                # It holds no receipt row yet, so the cascade of a prune cannot wait on it either.
                locked = probe.execute(
                    "SELECT id FROM agent_chat.sender_receipts WHERE sender_session_id = %s FOR UPDATE NOWAIT",
                    (sender.session_id,),
                ).fetchall()
                assert sorted(row["id"] for row in locked) == delivered
            assert not marking.done()
        assert marking.result(timeout=5)["delivered"] == delivered


DELIVERED_ROUTES = ("/v1/instance/receipts/delivered", "/v1/instance/receipts/feed/delivered")


def test_both_delivered_routes_are_one_handler():
    from agent_chat.api import create_app

    app = create_app("postgresql://unused", enabled=True)
    endpoints = [
        getattr(route, "endpoint")
        for path in DELIVERED_ROUTES
        for route in app.routes
        if getattr(route, "path", None) == path and "POST" in getattr(route, "methods", ())
    ]
    assert len(endpoints) == 2 and endpoints[0] is endpoints[1]


def test_both_delivered_routes_answer_alike_byte_for_byte_and_mark_the_same_owned_ids(
    process_api, credentials, register, db
):
    """Each caller gets the same status and the same body bytes from either name, and a mark through one is
    repeated, unchanged and with the same answer, through the other."""
    http_api = process_api.request
    port = int(process_api.origin.rsplit(":", 1)[1])
    sender_token, _ = register(process_api, credentials, "sender")
    target_token, target = register(process_api, credentials, "target")
    for _ in range(2):
        status, question = http_api(
            "POST",
            f"/v1/rooms/{credentials.room}/messages",
            {"kind": "question", "body": "synthetic", "recipients": [target["session_id"]]},
            sender_token,
            {"Idempotency-Key": str(uuid4())},
        )
        assert status == 200
        assert http_api("POST", f"/v1/messages/{question['id']}/ack", {}, target_token)[0] == 200
    first, second = (row["id"] for row in http_api("GET", "/v1/instance/receipts", token=sender_token)[1]["receipts"])

    def raw(path, token, receipts_ids):
        with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as connection:
            connection.request(
                "POST",
                path,
                body=json.dumps({"receipts": receipts_ids}).encode(),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
            )
            response = connection.getresponse()
            return response.status, response.read()

    def delivered_at():
        rows = db.execute("SELECT id, delivered_at FROM agent_chat.sender_receipts ORDER BY id").fetchall()
        return {str(row["id"]): row["delivered_at"] for row in rows}

    unknown = str(uuid4())
    # Refused or foreign callers: the operator, the host token, a token nobody holds, and the recipient.
    for token in (credentials.operator, credentials.agent, "f" * 64, target_token):
        answers = [raw(path, token, [first, unknown]) for path in DELIVERED_ROUTES]
        assert answers[0] == answers[1], token
    assert all(value is None for value in delivered_at().values())
    # The owner: a mark through either name, repeated through the other, answers the same bytes and changes nothing.
    for ids, order in (([first, unknown], DELIVERED_ROUTES), ([second], DELIVERED_ROUTES[::-1])):
        answer = raw(order[0], sender_token, ids)
        assert answer[0] == 200 and json.loads(answer[1])["delivered"] == ids[:1]
        marked = delivered_at()
        assert raw(order[1], sender_token, ids) == answer
        assert delivered_at() == marked
    assert all(value is not None for value in delivered_at().values())
