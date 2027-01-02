"""HTTP/PostgreSQL reservation evidence; no native harness is invoked by this suite."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime
from http.client import HTTPConnection
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from psycopg.errors import CheckViolation, QueryCanceled
from psycopg.pq import TransactionStatus

from agent_chat import auth, deliveries, events, models, receipts, sessions, storage
from agent_chat.deliveries import expire_undelivered
from agent_chat.models import DELIVERY_MAX_AGE_SECONDS, DIRECT_REPLY_LIMIT, LEASE_SECONDS
from agent_chat.retention import prune
from agent_chat.storage import connect
from tests.agent_chat.conftest import seed_actor


@pytest.fixture
def delivery_enabled(request):
    return getattr(request, "param", True)


def ready(service, token, **changes):
    status, _ = service.request(
        "POST",
        "/v1/instance/heartbeat",
        {"native_state": "idle", "stopped": False, "plan_mode": False, **changes},
        token,
    )
    assert status == 200


@pytest.fixture
def target(process_api, credentials, register):
    token, binding = register(process_api, credentials, "recipient")
    ready(process_api, token)
    return token, binding


def claim(service, token, messages, key=None):
    return service.request(
        "POST",
        "/v1/instance/deliveries/claim",
        {"messages": messages},
        token,
        {"Idempotency-Key": str(key or uuid4())},
    )


def result(service, token, attempt, outcome="handed", reason=None):
    return service.request(
        "POST", f"/v1/instance/deliveries/{attempt['id']}/result", {"outcome": outcome, "reason": reason}, token
    )


@contextmanager
def backoff_held_open(db, attempt_id):
    """Keep a delivery backoff window open for one block, whatever the runner load.

    The window runs on the PostgreSQL clock from completed_at, so a stalled test process can outlast
    its 1 s or 5 s between two requests. Moving completed_at ahead holds it open; it is put back on exit.
    """
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET completed_at = completed_at + interval '1 hour' WHERE id = %s",
        (attempt_id,),
    )
    try:
        yield
    finally:
        db.execute(
            "UPDATE agent_chat.delivery_attempts SET completed_at = completed_at - interval '1 hour' WHERE id = %s",
            (attempt_id,),
        )


def backdate(db, seconds):
    """Make the last attempt of the one batch under test end exactly `seconds` ago, by the PostgreSQL clock."""
    db.execute(
        """UPDATE agent_chat.delivery_attempts SET completed_at = clock_timestamp() - make_interval(secs => %s)
        WHERE ordinal = (SELECT max(ordinal) FROM agent_chat.delivery_attempts)""",
        (seconds,),
    )


def attempts(service, token, db, messages, outcomes):
    """Claim and settle one batch once per (outcome, reason); every delay is over, the last one too."""
    for outcome, reason in outcomes:
        status, admitted = claim(service, token, messages)
        assert status == 200, admitted
        assert result(service, token, admitted["attempt"], outcome, reason)[0] == 200
        backdate(db, 3600)


def offered(service, token):
    status, body = service.request("GET", "/v1/instance/deliveries/pending", token=token)
    assert status == 200
    return body["messages"]


def gauge(service, name="agent_chat_delivery_pending"):
    """One gauge as an integer; the default counts pending messages."""
    with closing(HTTPConnection("127.0.0.1", int(service.origin.rsplit(":", 1)[1]), timeout=8)) as connection:
        connection.request("GET", "/metrics")
        body = connection.getresponse().read().decode()
    return int(float(next(
        line.split()[1] for line in body.splitlines() if line.startswith(name + " ")
    )))


def question(service, credentials, send, binding, **changes):
    return send(
        service, credentials, "synthetic coordination", kind="question", recipients=[binding["session_id"]], **changes
    )


def test_oldest_pending_age_covers_a_retry_delay_but_not_an_absent_or_muted_session(
    process_api, credentials, target, send, db
):
    token, binding = target

    def age():
        return gauge(process_api, "agent_chat_delivery_oldest_pending_seconds")

    assert age() == 0
    old = question(process_api, credentials, send, binding)
    question(process_api, credentials, send, binding)
    db.execute(
        "UPDATE agent_chat.recipients SET stored_at = stored_at - interval '2 hours' WHERE message_id = %s",
        (old["id"],),
    )
    assert 7200 <= age() < 7260
    admitted = claim(process_api, token, [old["id"]])[1]
    assert result(process_api, token, admitted["attempt"], "deferred", "busy")[0] == 200
    with backoff_held_open(db, admitted["attempt"]["id"]):
        assert gauge(process_api) == 1
        assert 7200 <= age() < 7260
        db.execute("UPDATE agent_chat.sessions SET muted = true")
        assert age() == 0
        db.execute("UPDATE agent_chat.sessions SET muted = false")
        # A claim refuses a message in a closed thread, so neither gauge counts it.
        db.execute("UPDATE agent_chat.threads SET agent_replies = %s", (DIRECT_REPLY_LIMIT,))
        assert (gauge(process_api), age()) == (0, 0)
        db.execute("UPDATE agent_chat.threads SET agent_replies = 0")
        assert 7200 <= age() < 7260
        db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '91 seconds'")
        assert age() == 0
        assert gauge(process_api) == 1


def refusal(response, status, code):
    assert response[0] == status, response
    assert response[1]["error"]["code"] == code


def test_batch_handoff_is_not_ack_and_replay_is_not_dispatch(process_api, credentials, target, send, db, event):
    token, binding = target
    first = question(process_api, credentials, send, binding)
    second = question(process_api, credentials, send, binding)
    key = uuid4()
    before = db.execute(
        "SELECT heartbeat_at FROM agent_chat.instances WHERE id = %s", (binding["instance_id"],)
    ).fetchone()
    status, admitted = claim(process_api, token, [second["id"], first["id"]], key)
    assert status == 200 and admitted["dispatch"] is True
    assert [row["id"] for row in admitted["messages"]] == [first["id"], second["id"]]
    attempt = admitted["attempt"]
    assert attempt["ordinal"] == 1 and attempt["outcome"] is None
    duration = datetime.fromisoformat(attempt["expires_at"]) - datetime.fromisoformat(attempt["admitted_at"])
    assert 0 < duration.total_seconds() <= 30.01
    assert (
        db.execute("SELECT heartbeat_at FROM agent_chat.instances WHERE id = %s", (binding["instance_id"],)).fetchone()
        == before
    )
    replay = claim(process_api, token, [first["id"], second["id"], first["id"]], key)
    assert replay == (200, {"dispatch": False, "attempt": attempt, "messages": []})
    refusal(claim(process_api, token, [first["id"]], key), 409, "IDEMPOTENCY_CONFLICT")
    cursor = db.execute("SELECT position FROM agent_chat.event_clock").fetchone()["position"]
    with process_api.stream(f"/v1/events?after={cursor}", token=token) as response:
        completed = result(process_api, token, attempt)
        assert completed[0] == 200 and completed[1]["outcome"] == "handed"
        frame = event(response)
        receipt = frame["data"]["receipt"]
        assert frame["event"] == "receipt" and receipt["handed_at"]
        assert receipt["acknowledged_at"] is receipt["replying_message_id"] is None
        assert receipt["delivery"] == {"attempt": 1, "outcome": "handed", "reason": None}
    event_count = db.execute("SELECT position FROM agent_chat.event_clock").fetchone()
    assert result(process_api, token, attempt) == completed
    assert db.execute("SELECT position FROM agent_chat.event_clock").fetchone() == event_count
    refusal(result(process_api, token, attempt, "failed", "native_unavailable"), 409, "DELIVERY_CLOSED")
    refusal(claim(process_api, token, [first["id"], second["id"]]), 409, "DELIVERY_CLOSED")
    process_api.restart()
    assert claim(process_api, token, [first["id"], second["id"]], key)[1]["dispatch"] is False
    status = process_api.request("GET", "/v1/instance/status", token=token)[1]
    assert status["wake_budget"]["used"] == 1 and status["pending"] == 0
    acknowledged = process_api.request("POST", f"/v1/messages/{first['id']}/ack", {}, token)
    assert acknowledged[0] == 200 and acknowledged[1]["handed_at"] and acknowledged[1]["acknowledged_at"]


@pytest.mark.parametrize("state", ["unknown", "muted", "stopped", "plan", "offline"])
def test_native_state_and_mute_fail_closed(process_api, credentials, target, send, db, state):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    expected = "DELIVERY_BLOCKED"
    if state == "unknown":
        ready(process_api, token, native_state="unknown")
    elif state == "muted":
        process_api.request("POST", f"/v1/sessions/{binding['session_id']}/mute", {"muted": True}, token)
    elif state == "stopped":
        ready(process_api, token, stopped=True)
    elif state == "plan":
        ready(process_api, token, plan_mode=True)
    else:
        db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '91 seconds'")
        expected = "STALE_INSTANCE"
    refusal(claim(process_api, token, [message["id"]]), 409, expected)
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


@pytest.mark.parametrize("condition", ["message", "status", "unaddressed", "ack", "reply", "scope", "expired"])
def test_only_retained_addressed_unprocessed_wake_kinds_are_admitted(
    process_api, credentials, target, send, db, condition
):
    token, binding = target
    kind = condition if condition in ("message", "status") else "question"
    message = send(
        process_api,
        credentials,
        "synthetic",
        kind=kind,
        recipients=[] if condition == "unaddressed" else [binding["session_id"]],
    )
    code, status = "DELIVERY_INELIGIBLE", 409
    if condition == "unaddressed":
        code, status = "NOT_FOUND", 404
    elif condition == "ack":
        assert process_api.request("POST", f"/v1/messages/{message['id']}/ack", {}, token)[0] == 200
    elif condition == "reply":
        send(process_api, credentials, "answer", token, kind="reply", reply_to=message["id"])
    elif condition == "scope":
        db.execute("DELETE FROM agent_chat.memberships WHERE session_id = %s", (binding["session_id"],))
        code, status = "NOT_FOUND", 404
    elif condition == "expired":
        db.execute("UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 second'")
        code, status = "MESSAGE_EXPIRED", 410
    refusal(claim(process_api, token, [message["id"]]), status, code)
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


@pytest.mark.parametrize("caller", ["host", "operator", "other", "revoked"])
def test_claim_and_result_bind_to_instance_not_payload(process_api, credentials, target, register, send, db, caller):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    admitted = claim(process_api, token, [message["id"]])[1]
    status, code = 401, "UNAUTHENTICATED"
    if caller == "host":
        token = credentials.agent
    elif caller == "operator":
        token, status, code = credentials.operator, 403, "SESSION_FORBIDDEN"
    elif caller == "other":
        token, _ = register(process_api, credentials, "other")
        ready(process_api, token)
        status, code = 404, "NOT_FOUND"
    else:
        db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (credentials.principal,))
    refusal(result(process_api, token, admitted["attempt"]), status, code)
    refusal(claim(process_api, token, [message["id"]]), status, code)
    assert db.execute("SELECT outcome FROM agent_chat.delivery_attempts").fetchone()["outcome"] is None


@pytest.mark.parametrize("outcome,reason", [("failed", "native_unavailable"), ("deferred", "offline")])
def test_exact_batch_has_three_attempts_with_one_and_five_second_backoff(
    process_api, credentials, target, send, db, outcome, reason
):
    token, binding = target
    messages = [question(process_api, credentials, send, binding)["id"] for _ in range(2)]
    unrelated = question(process_api, credentials, send, binding)["id"]
    for ordinal in range(1, 4):
        status, response = claim(process_api, token, list(reversed(messages)))
        assert status == 200 and response["attempt"]["ordinal"] == ordinal
        assert result(process_api, token, response["attempt"], outcome, reason)[0] == 200
        refusal(claim(process_api, token, [messages[0]]), 409, "DELIVERY_BATCH_CONFLICT")
        refusal(claim(process_api, token, [*messages, unrelated]), 409, "DELIVERY_BATCH_CONFLICT")
        if ordinal == 3:
            refusal(claim(process_api, token, messages), 409, "DELIVERY_EXHAUSTED")
        else:
            # The requests above can outlast the 1 s window on a loaded runner, so hold it open.
            with backoff_held_open(db, response["attempt"]["id"]):
                refusal(claim(process_api, token, messages), 409, "DELIVERY_BACKOFF")
            # PostgreSQL remains the clock. Wait through the actual contract delay,
            # not a mock timestamp or a configurable shorter production interval.
            seconds = 1 if ordinal == 1 else 5
            row = db.execute(
                "SELECT completed_at + %s * interval '1 second' AS due "
                "FROM agent_chat.delivery_attempts WHERE id = %s",
                (seconds, response["attempt"]["id"]),
            ).fetchone()
            deadline = time.monotonic() + seconds + 1
            while not db.execute("SELECT clock_timestamp() >= %s AS due", (row["due"],)).fetchone()["due"]:
                assert time.monotonic() < deadline
                time.sleep(0.02)
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 3
    history = process_api.request("GET", f"/v1/rooms/{credentials.room}/history", token=token)[1]
    assert history["messages"][0]["receipts"][0]["delivery"] == {"attempt": 3, "outcome": outcome, "reason": reason}


@pytest.mark.parametrize("lost", ["explicit", "expiry", "ended"])
def test_uncertainty_is_terminal_across_process_restart_and_resume(
    process_api, credentials, target, register, send, db, lost
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    _, response = claim(process_api, token, [message["id"]])
    attempt = response["attempt"]
    if lost == "explicit":
        assert result(process_api, token, attempt, "uncertain", "transport_ambiguous")[0] == 200
    elif lost == "expiry":
        db.execute(
            "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '31 seconds', "
            "expires_at = clock_timestamp() - interval '1 second'"
        )
    else:
        assert process_api.request("POST", "/v1/instance/end", {}, token)[0] == 200
        old = token
        token, resumed = register(process_api, credentials, "recipient")
        assert resumed["session_id"] == binding["session_id"] and resumed["instance_id"] != binding["instance_id"]
        ready(process_api, token)
        refusal(result(process_api, old, attempt), 409, "STALE_INSTANCE")
        refusal(result(process_api, token, attempt), 404, "NOT_FOUND")
    process_api.restart()
    refusal(claim(process_api, token, [message["id"]]), 409, "DELIVERY_CLOSED")
    row = db.execute("SELECT * FROM agent_chat.delivery_attempts").fetchone()
    assert row["outcome"] == "uncertain"
    receipt = db.execute("SELECT * FROM agent_chat.recipients").fetchone()
    assert receipt["handed_at"] is receipt["acknowledged_at"] is None
    assert receipt["uncertainty_reason"] == ("transport_ambiguous" if lost == "explicit" else "claim_expired")
    assert process_api.request("GET", "/v1/instance/status", token=token)[1]["uncertain"] == 1
    assert process_api.request("POST", f"/v1/messages/{message['id']}/ack", {}, token)[0] == 200
    state = process_api.request("GET", "/v1/instance/status", token=token)[1]
    assert state["uncertain"] == 0 and state["wake_budget"]["used"] == 1
    assert db.execute("SELECT uncertainty_reason FROM agent_chat.recipients").fetchone()["uncertainty_reason"]


@pytest.mark.parametrize("lapse", ["expiry", "ended"])
def test_lapsed_claim_is_projected_uncertain_before_any_reconcile(process_api, credentials, target, send, db, lapse):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    assert claim(process_api, token, [message["id"]])[0] == 200
    path = f"/v1/rooms/{credentials.room}/history"

    def delivery():
        status, history = process_api.request("GET", path, token=credentials.operator)
        assert status == 200
        return history["messages"][0]["receipts"][0]["delivery"]

    assert delivery() == {"attempt": 1, "outcome": "claimed", "reason": None}
    if lapse == "expiry":
        db.execute(
            "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '31 seconds', "
            "expires_at = clock_timestamp() - interval '1 second'"
        )
    else:
        db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp()")
    assert delivery() == {"attempt": 1, "outcome": "uncertain", "reason": "claim_expired"}
    # The read only projects. The persistent writer remains reconcile.
    assert db.execute("SELECT outcome FROM agent_chat.delivery_attempts").fetchone()["outcome"] is None
    assert db.execute("SELECT uncertainty_reason FROM agent_chat.recipients").fetchone()["uncertainty_reason"] is None


def test_same_key_race_returns_one_dispatch_and_different_keys_cannot_overlap(
    process_api, credentials, target, send, db
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    key = uuid4()
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda _: claim(process_api, token, [message["id"]], key), range(2)))
    assert all(row[0] == 200 for row in rows)
    assert sorted(row[1]["dispatch"] for row in rows) == [False, True]
    other = question(process_api, credentials, send, binding)
    refusal(claim(process_api, token, [other["id"]]), 409, "DELIVERY_IN_FLIGHT")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 1


BUSY = ("deferred", "busy")
FAILED = ("failed", "native_unavailable")


def test_the_retry_numbers_and_reasons_are_the_decided_ones():
    assert models.BACKOFF_SECONDS == (1, 5, 30, 120, 300, 900)
    assert models.COUNTED_ATTEMPT_LIMIT == 3
    assert {"busy", "plan", "stopped", "muted"} == models.UNCOUNTED_DEFERRALS
    assert models.UNCOUNTED_DEFERRALS < models.DELIVERY_REASONS["deferred"]


@pytest.mark.parametrize(
    "counted",
    [FAILED, ("deferred", "offline"), ("deferred", "unknown"), ("deferred", "stale_binding")],
    ids=lambda pair: pair[1],
)
def test_three_attempts_that_count_exhaust_a_batch_whatever_the_delay(
    process_api, credentials, target, send, db, counted
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    attempts(process_api, token, db, [message], [counted] * 2)
    assert (offered(process_api, token), gauge(process_api)) == ([message], 1)
    attempts(process_api, token, db, [message], [counted])
    assert (offered(process_api, token), gauge(process_api)) == ([], 0)
    refusal(claim(process_api, token, [message]), 409, "DELIVERY_EXHAUSTED")


@pytest.mark.parametrize("reason", ["busy", "plan", "stopped", "muted"])
def test_a_batch_deferred_while_the_session_was_not_ready_is_offered_again_and_handed_once(
    process_api, credentials, target, send, db, reason
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    attempts(process_api, token, db, [message], [("deferred", reason)] * 3)
    assert (offered(process_api, token), gauge(process_api)) == ([message], 1)
    status, admitted = claim(process_api, token, [message])
    assert status == 200 and admitted["dispatch"] is True and admitted["attempt"]["ordinal"] == 4
    assert result(process_api, token, admitted["attempt"])[0] == 200
    assert (offered(process_api, token), gauge(process_api)) == ([], 0)
    refusal(claim(process_api, token, [message]), 409, "DELIVERY_CLOSED")
    history = process_api.request("GET", f"/v1/rooms/{credentials.room}/history", token=token)[1]
    receipt = history["messages"][0]["receipts"][0]
    assert receipt["delivery"] == {"attempt": 4, "outcome": "handed", "reason": None} and receipt["handed_at"]


def test_uncounted_deferrals_between_failures_neither_count_nor_reset_the_count(
    process_api, credentials, target, send, db
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    attempts(process_api, token, db, [message], [FAILED, BUSY, FAILED, BUSY])
    assert (offered(process_api, token), gauge(process_api)) == ([message], 1)
    attempts(process_api, token, db, [message], [FAILED])
    assert (offered(process_api, token), gauge(process_api)) == ([], 0)
    refusal(claim(process_api, token, [message]), 409, "DELIVERY_EXHAUSTED")
    # A failure stays counted: the batch was not exhausted by its last attempt alone.
    ordinals = db.execute("SELECT count(*) AS n, max(ordinal) AS last FROM agent_chat.delivery_attempts").fetchone()
    assert ordinals == {"n": 5, "last": 5}


@pytest.mark.parametrize("ordinal,delay", [(1, 1), (2, 5), (3, 30), (4, 120), (5, 300), (6, 900), (7, 900)])
def test_the_delay_after_each_attempt_holds_in_pending_claim_and_gauge(
    process_api, credentials, target, send, db, ordinal, delay
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    attempts(process_api, token, db, [message], [BUSY] * ordinal)
    ready(process_api, token)

    def probe():
        """A claim that cannot be admitted: past its delay it meets the closed thread, a later refusal."""
        db.execute("UPDATE agent_chat.threads SET agent_replies = 6")
        try:
            return claim(process_api, token, [message])[1]["error"]["code"]
        finally:
            db.execute("UPDATE agent_chat.threads SET agent_replies = 0")

    def within(read):
        """`read` with at most a second of the delay left, and repeated when a slow runner outlasted that second."""
        for _ in range(20):
            backdate(db, delay - 1)
            answer = read()
            row = db.execute(
                """SELECT clock_timestamp() < completed_at + make_interval(secs => %s) AS held
                FROM agent_chat.delivery_attempts ORDER BY ordinal DESC LIMIT 1""",
                (delay,),
            ).fetchone()
            if row["held"]:
                return answer
        pytest.fail("the runner outlasted every delay")

    assert within(lambda: offered(process_api, token)) == []
    assert within(lambda: gauge(process_api)) == 0
    assert within(probe) == "DELIVERY_BACKOFF"
    backdate(db, delay)
    assert offered(process_api, token) == [message]
    assert gauge(process_api) == 1
    assert probe() == "CONSULTATION_LIMIT"
    status, admitted = claim(process_api, token, [message])
    assert status == 200 and admitted["attempt"]["ordinal"] == ordinal + 1


def test_two_batches_that_are_always_deferred_leave_wake_budget():
    claims = elapsed = 0
    while elapsed < models.WAKE_WINDOW_SECONDS:
        elapsed += models.BACKOFF_SECONDS[min(claims, len(models.BACKOFF_SECONDS) - 1)]
        claims += 1
    assert claims == 9 and 2 * claims < models.WAKE_LIMIT


def test_a_batch_that_is_always_deferred_leaves_wake_budget_for_a_new_message(
    process_api, credentials, target, send, db
):
    """The hour is simulated: the real rule gives each delay, and every stored time then moves back by it."""
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]

    def due(seconds):
        backdate(db, seconds)
        return offered(process_api, token) == [message]

    elapsed = admissions = 0
    while True:
        status, admitted = claim(process_api, token, [message])
        assert status == 200, (admissions, admitted)
        assert result(process_api, token, admitted["attempt"], *BUSY)[0] == 200
        ready(process_api, token)
        admissions += 1
        # The first whole second at which the batch is offered again.
        low, high = 0, 2 * models.BACKOFF_SECONDS[-1]
        assert due(high), admissions
        while low < high:
            middle = (low + high) // 2
            low, high = (low, middle) if due(middle) else (middle + 1, high)
        if elapsed + low >= models.WAKE_WINDOW_SECONDS:
            break
        elapsed += low
        db.execute(
            """UPDATE agent_chat.delivery_attempts SET admitted_at = admitted_at - %(by)s * interval '1 second',
                expires_at = expires_at - %(by)s * interval '1 second'""",
            {"by": low},
        )
        backdate(db, low)
    assert admissions == 9
    budget = process_api.request("GET", "/v1/instance/status", token=token)[1]["wake_budget"]
    assert (budget["used"], budget["remaining"]) == (9, models.WAKE_LIMIT - 9)
    backdate(db, 0)
    fresh = question(process_api, credentials, send, binding)["id"]
    assert offered(process_api, token) == [fresh]
    assert claim(process_api, token, [fresh])[0] == 200


@pytest.mark.parametrize(
    "outcomes,last,refused",
    [
        ([], None, None),
        ([BUSY], 3600, None),
        ([BUSY], -60, "DELIVERY_BACKOFF"),
        ([BUSY] * 6, 3600, None),
        ([BUSY] * 6, 800, "DELIVERY_BACKOFF"),
        ([FAILED] * 2, 3600, None),
        ([FAILED] * 2 + [BUSY] * 2, 3600, None),
        ([FAILED] * 3, 3600, "DELIVERY_EXHAUSTED"),
        # Exhausted comes before the delay, and a settled end before both.
        ([FAILED] * 3, -60, "DELIVERY_EXHAUSTED"),
        ([FAILED] * 2 + [("handed", None)], -60, "DELIVERY_CLOSED"),
        ([BUSY] * 4 + [("uncertain", "transport_ambiguous")], 3600, "DELIVERY_CLOSED"),
        ("lost", None, "DELIVERY_CLOSED"),
    ],
)
def test_pending_claim_and_gauge_give_one_verdict(
    process_api, credentials, target, send, db, outcomes, last, refused
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    if outcomes == "lost":  # a batch with no attempt left has nothing to continue
        attempts(process_api, token, db, [message], [BUSY])
        db.execute("DELETE FROM agent_chat.delivery_attempts")
    else:
        attempts(process_api, token, db, [message], outcomes)
        # The batch's own verdict is under test, so the entry itself stays undelivered.
        db.execute("UPDATE agent_chat.recipients SET handed_at = NULL, uncertainty_reason = NULL")
        if last is not None:
            backdate(db, last)
    assert offered(process_api, token) == ([message] if refused is None else [])
    assert gauge(process_api) == (1 if refused is None else 0)
    answer = claim(process_api, token, [message])
    if refused is None:
        assert answer[0] == 200 and answer[1]["dispatch"] is True
    else:
        refusal(answer, 409, refused)


def test_013_upgrades_a_database_at_012_and_offers_a_batch_that_three_busy_deferrals_exhausted(database, monkeypatch):
    with connect(database) as client:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:12])
            storage.migrate(client)
        room = client.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
        sender, recipient = seed_actor(client, room), seed_actor(client, room)
        client.execute(
            "UPDATE agent_chat.instances SET native_state = 'idle', stopped = false, plan_mode = false WHERE id = %s",
            (recipient.instance_id,),
        )
        message, batch = uuid4(), uuid4()
        with client.transaction():
            thread = uuid4()
            client.execute(
                "INSERT INTO agent_chat.threads(id, room_id, root_message_id) VALUES (%s, %s, %s)",
                (thread, room, message),
            )
            client.execute(
                """INSERT INTO agent_chat.messages(id, room_id, thread_id, sender_principal_id, sender_session_id,
                       kind, body) VALUES (%s, %s, %s, %s, %s, 'question', 'written before 013')""",
                (message, room, thread, sender.principal_id, sender.session_id),
            )
            events.lock(client)
            events.append(client, room, "message", message)
            client.execute(
                "INSERT INTO agent_chat.delivery_batches VALUES (%s, %s, %s)", (batch, recipient.session_id, [message])
            )
            client.execute(
                "INSERT INTO agent_chat.recipients(message_id, session_id, delivery_batch_id) VALUES (%s, %s, %s)",
                (message, recipient.session_id, batch),
            )
            for ordinal in (1, 2, 3):
                client.execute(
                    """INSERT INTO agent_chat.delivery_attempts(id, batch_id, session_id, instance_id, request_key,
                           ordinal, admitted_at, expires_at, outcome, reason, completed_at)
                    SELECT %s, %s, %s, %s, %s, %s, at, at + interval '30 seconds', 'deferred', 'busy', at
                    FROM (SELECT clock_timestamp() - interval '1 hour' AS at) AS past""",
                    (uuid4(), batch, recipient.session_id, recipient.instance_id, uuid4(), ordinal),
                )
        storage.migrate(client)
        storage.migrate(client)
        ledger = client.execute("SELECT max(version) AS v FROM agent_chat.schema_migrations").fetchone()
        assert ledger == {"v": len(storage.MIGRATIONS)}
        assert deliveries.pending(client, recipient)["messages"] == [message]
        admitted = deliveries.claim(client, recipient, uuid4(), models.DeliveryClaim(messages=(message,)))
        assert admitted["dispatch"] is True and admitted["attempt"]["ordinal"] == 4
        constraint = client.execute(
            """SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint
            WHERE conrelid = 'agent_chat.delivery_attempts'::regclass AND contype = 'c'
              AND pg_get_constraintdef(oid) LIKE '%ordinal%'"""
        ).fetchall()
        assert constraint == [{"conname": "delivery_ordinal", "definition": "CHECK ((ordinal >= 1))"}]


def test_twenty_attempts_persist_across_resume_but_not_other_sessions(
    process_api, credentials, target, register, send, db
):
    token, binding = target
    for _ in range(20):
        message = question(process_api, credentials, send, binding)
        status, claimed = claim(process_api, token, [message["id"]])
        assert status == 200
        assert result(process_api, token, claimed["attempt"])[0] == 200
    another = question(process_api, credentials, send, binding)
    assert process_api.request("GET", "/v1/instance/deliveries/pending", token=token)[1]["messages"] == []
    refusal(claim(process_api, token, [another["id"]]), 429, "WAKE_LIMIT")
    assert process_api.request("POST", "/v1/instance/end", {}, token)[0] == 200
    token, resumed = register(process_api, credentials, "recipient")
    assert resumed["session_id"] == binding["session_id"]
    ready(process_api, token)
    refusal(claim(process_api, token, [another["id"]]), 429, "WAKE_LIMIT")
    second, second_binding = register(process_api, credentials, "independent")
    ready(process_api, second, native_state="busy")
    other = question(process_api, credentials, send, second_binding)
    assert claim(process_api, second, [other["id"]])[0] == 200
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET admitted_at = admitted_at - interval '3601 seconds' "
        "WHERE session_id = %s",
        (binding["session_id"],),
    )
    assert claim(process_api, token, [another["id"]])[0] == 200


def test_consultation_six_reply_limit_rechecked_at_claim_and_operator_resets(process_api, credentials, target, send):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    # Replies to this sibling count in the same thread but do not confirm the target question.
    sibling = send(process_api, credentials, "sibling", thread_id=message["thread_id"])
    for _ in range(6):
        send(process_api, credentials, "agent continuation", token, kind="reply", reply_to=sibling["id"])
    refusal(claim(process_api, token, [message["id"]]), 409, "CONSULTATION_LIMIT")
    send(process_api, credentials, "agent status does not reset", token, kind="status", thread_id=message["thread_id"])
    refusal(claim(process_api, token, [message["id"]]), 409, "CONSULTATION_LIMIT")
    send(process_api, credentials, "operator participation", thread_id=message["thread_id"])
    assert claim(process_api, token, [message["id"]])[0] == 200


@pytest.mark.parametrize("delivery_enabled", [False], indirect=True)
def test_delivery_admission_defaults_off(process_api, credentials, target, send, db):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    refusal(claim(process_api, token, [message["id"]]), 403, "DELIVERY_DISABLED")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    assert process_api.request("GET", "/v1/instance/status", token=token)[1]["delivery_supported"] is False
    refusal(process_api.request("GET", "/v1/instance/deliveries/pending", token=token), 403, "DELIVERY_DISABLED")


def test_disable_admission_keeps_settlement_and_database_for_rollback(process_api, credentials, target, send, db):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    status, claimed = claim(process_api, token, [message["id"]])
    assert status == 200
    process_api.restart(enable_delivery=False)
    refusal(claim(process_api, token, [message["id"]]), 403, "DELIVERY_DISABLED")
    assert result(process_api, token, claimed["attempt"])[0] == 200
    assert db.execute("SELECT body FROM agent_chat.messages").fetchone()["body"] == "synthetic coordination"
    process_api.restart()
    assert process_api.request("GET", "/v1/instance/status", token=token)[1]["wake_budget"]["used"] == 1


def test_receipt_event_failure_rolls_back_admission_and_completion(process_api, credentials, target, send, db):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    db.execute("ALTER TABLE agent_chat.events ADD CONSTRAINT synthetic_delivery_failure CHECK (kind <> 'receipt')")
    refusal(claim(process_api, token, [message["id"]]), 503, "DATABASE_UNAVAILABLE")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    assert db.execute("SELECT delivery_batch_id FROM agent_chat.recipients").fetchone()["delivery_batch_id"] is None
    db.execute("ALTER TABLE agent_chat.events DROP CONSTRAINT synthetic_delivery_failure")
    claimed = claim(process_api, token, [message["id"]])[1]
    db.execute(
        "ALTER TABLE agent_chat.events ADD CONSTRAINT synthetic_delivery_failure CHECK (kind <> 'receipt') NOT VALID"
    )
    refusal(result(process_api, token, claimed["attempt"]), 503, "DATABASE_UNAVAILABLE")
    assert db.execute("SELECT outcome FROM agent_chat.delivery_attempts").fetchone()["outcome"] is None
    assert db.execute("SELECT handed_at FROM agent_chat.recipients").fetchone()["handed_at"] is None


def test_prune_retains_hourly_admission_after_message_expiry_then_collects_ledger(
    process_api, credentials, target, send, db
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    claimed = claim(process_api, token, [message["id"]])[1]
    assert result(process_api, token, claimed["attempt"])[0] == 200
    db.execute("UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 second'")
    prune(db)
    assert db.execute("SELECT count(*) AS n FROM agent_chat.recipients").fetchone()["n"] == 0
    assert process_api.request("GET", "/v1/instance/status", token=token)[1]["wake_budget"]["used"] == 1
    assert db.execute("SELECT body FROM agent_chat.messages").fetchone()["body"] is None
    db.execute("UPDATE agent_chat.delivery_attempts SET admitted_at = admitted_at - interval '3601 seconds'")
    prune(db)
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_batches").fetchone()["n"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"outcome": "failed", "reason": "transport_ambiguous"},
        {"outcome": "handed", "reason": "busy"},
        {"outcome": "uncertain"},
        {"outcome": "handed", "session_id": "caller-selected"},
    ],
)
def test_result_vocabulary_is_strict(process_api, target, payload):
    token, _ = target
    response = process_api.request("POST", f"/v1/instance/deliveries/{uuid4()}/result", payload, token)
    refusal(response, 422, "INVALID_REQUEST")


@pytest.mark.parametrize(
    "payload", [{"messages": []}, {"messages": [str(uuid4())] * 17}, {"messages": [str(uuid4())], "source": "ci"}]
)
def test_claim_bounds_and_provenance_are_not_caller_overrides(process_api, target, payload):
    token, _ = target
    response = process_api.request(
        "POST", "/v1/instance/deliveries/claim", payload, token, {"Idempotency-Key": str(uuid4())}
    )
    refusal(response, 422, "INVALID_REQUEST")


def wait_until(db, query, *, timeout=2):
    deadline = time.monotonic() + timeout
    while True:
        db.execute("SELECT pg_stat_clear_snapshot()")
        if db.execute(query).fetchone()["ready"]:
            return
        assert time.monotonic() < deadline, "database did not reach the expected boundary"
        time.sleep(0.01)


@pytest.mark.parametrize("boundary", ["result", "message", "instance"])
def test_expiry_is_checked_after_room_lock_wait_and_uncertainty_commits_on_refusal(
    process_api, credentials, target, send, db, expiry_margin, boundary
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    attempt = claim(process_api, token, [message["id"]])[1]["attempt"] if boundary == "result" else None
    if boundary == "result":
        db.execute(
            "UPDATE agent_chat.delivery_attempts SET expires_at = clock_timestamp() + make_interval(secs => %s)",
            (expiry_margin,),
        )
        expired = "SELECT expires_at <= clock_timestamp() AS ready FROM agent_chat.delivery_attempts"
    elif boundary == "message":
        db.execute(
            "UPDATE agent_chat.messages SET expires_at = clock_timestamp() + make_interval(secs => %s)",
            (expiry_margin,),
        )
        expired = "SELECT expires_at <= clock_timestamp() AS ready FROM agent_chat.messages"
    else:
        db.execute(
            "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s)",
            (90 - expiry_margin,),
        )
        expired = "SELECT heartbeat_at <= clock_timestamp() - interval '90 seconds' AS ready FROM agent_chat.instances"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute(
                "SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s FOR UPDATE", (credentials.principal,)
            )
            pending = (
                pool.submit(result, process_api, token, attempt)
                if attempt
                else pool.submit(claim, process_api, token, [message["id"]])
            )
            wait_until(
                db,
                """SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
                AND pid <> pg_backend_pid() AND wait_event_type = 'Lock'
                AND query LIKE '%SELECT 1 FROM agent_chat.principal_rooms%') AS ready""",
                timeout=expiry_margin,
            )
            wait_until(db, expired, timeout=expiry_margin + 1)
        response = pending.result()
    refusal(
        response,
        410 if boundary == "message" else 409,
        {"result": "DELIVERY_CLOSED", "message": "MESSAGE_EXPIRED", "instance": "STALE_INSTANCE"}[boundary],
    )
    if attempt:
        assert db.execute("SELECT outcome FROM agent_chat.delivery_attempts").fetchone()["outcome"] == "uncertain"
        receipt = db.execute("SELECT handed_at, uncertainty_reason FROM agent_chat.recipients").fetchone()
        assert receipt == {"handed_at": None, "uncertainty_reason": "claim_expired"}
    else:
        assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


@pytest.mark.parametrize("boundary", ["lease", "retention", "reservation"])
def test_each_deadline_checked_after_the_sender_receipt_waits_refuses_and_commits_nothing(
    process_api, credentials, target, register, send, db, expiry_margin, boundary
):
    """The handed receipt's insert can block on the sender session row. Lease, message
    retention and reservation are each rechecked after that wait; one crossing per case."""
    token, binding = target
    sender_token, sender = register(process_api, credentials, "sender")
    message = question(process_api, credentials, send, binding, token=sender_token)
    attempt = claim(process_api, token, [message["id"]])[1]["attempt"]
    if boundary == "lease":
        # Only the recipient's lease is shortened, so it is the one that crosses.
        db.execute(
            "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s) "
            "WHERE id = %s",
            (90 - expiry_margin, binding["instance_id"]),
        )
        crossed = (
            "SELECT bool_or(heartbeat_at <= clock_timestamp() - interval '90 seconds') AS ready "
            "FROM agent_chat.instances"
        )
    elif boundary == "retention":
        db.execute(
            "UPDATE agent_chat.messages SET expires_at = clock_timestamp() + make_interval(secs => %s) "
            "WHERE id = %s",
            (expiry_margin, message["id"]),
        )
        crossed = "SELECT bool_or(expires_at <= clock_timestamp()) AS ready FROM agent_chat.messages"
    else:
        db.execute(
            "UPDATE agent_chat.delivery_attempts "
            "SET expires_at = clock_timestamp() + make_interval(secs => %s) WHERE id = %s",
            (expiry_margin, attempt["id"]),
        )
        crossed = "SELECT bool_or(expires_at <= clock_timestamp()) AS ready FROM agent_chat.delivery_attempts"
    events_before = db.execute("SELECT count(*) AS n FROM agent_chat.events").fetchone()["n"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            # The handed receipt's foreign-key check on its sender session waits behind this row lock.
            db.execute("SELECT 1 FROM agent_chat.sessions WHERE id = %s FOR UPDATE", (sender["session_id"],))
            pending = pool.submit(result, process_api, token, attempt)
            wait_until(
                db,
                """SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
                AND pid <> pg_backend_pid() AND wait_event_type = 'Lock'
                AND query LIKE '%INSERT INTO agent_chat.sender_receipts%') AS ready""",
                timeout=expiry_margin,
            )
            wait_until(db, crossed, timeout=expiry_margin + 1)
        response = pending.result()
    refusal(
        response,
        {"lease": 409, "retention": 410, "reservation": 409}[boundary],
        {"lease": "STALE_INSTANCE", "retention": "MESSAGE_EXPIRED", "reservation": "DELIVERY_CLOSED"}[boundary],
    )
    assert db.execute("SELECT count(*) AS n FROM agent_chat.sender_receipts").fetchone()["n"] == 0
    if boundary == "reservation":
        # The refused settlement rolled back; the existing reconciliation then commits the
        # reservation's expiry as uncertainty, which is not a handoff.
        assert db.execute("SELECT outcome, reason FROM agent_chat.delivery_attempts").fetchone() == {
            "outcome": "uncertain", "reason": "claim_expired"}
        assert db.execute("SELECT handed_at, uncertainty_reason FROM agent_chat.recipients").fetchone() == {
            "handed_at": None, "uncertainty_reason": "claim_expired"}
    else:
        assert db.execute("SELECT outcome FROM agent_chat.delivery_attempts").fetchone()["outcome"] is None
        assert db.execute("SELECT handed_at, uncertainty_reason FROM agent_chat.recipients").fetchone() == {
            "handed_at": None, "uncertainty_reason": None}
        assert db.execute("SELECT count(*) AS n FROM agent_chat.events").fetchone()["n"] == events_before


def test_last_hourly_slot_is_serialized_across_concurrent_batches(process_api, credentials, target, send):
    token, binding = target
    for _ in range(19):
        message = question(process_api, credentials, send, binding)
        claimed = claim(process_api, token, [message["id"]])
        assert claimed[0] == 200
        assert result(process_api, token, claimed[1]["attempt"])[0] == 200
    waiting = [question(process_api, credentials, send, binding)["id"] for _ in range(2)]

    def deliver(message):
        response = claim(process_api, token, [message])
        if response[0] == 200:
            assert result(process_api, token, response[1]["attempt"])[0] == 200
        return response

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(deliver, waiting))
    assert sum(row[0] == 200 for row in responses) == 1
    rejected = next(row for row in responses if row[0] != 200)
    assert (rejected[0], rejected[1]["error"]["code"]) in ((429, "WAKE_LIMIT"), (409, "DELIVERY_IN_FLIGHT"))
    state = process_api.request("GET", "/v1/instance/status", token=token)[1]
    assert state["wake_budget"]["used"] == 20 and state["wake_budget"]["remaining"] == 0


def test_result_revocation_and_bounded_expiry_pruning_do_not_lose_unknown_handoffs(
    process_api, credentials, target, register, send, db
):
    first, binding = target
    second, other = register(process_api, credentials, "other")
    ready(process_api, second)
    for token, receiver in [(first, binding), (second, other)]:
        message = question(process_api, credentials, send, receiver)
        claimed = claim(process_api, token, [message["id"]])[1]
        db.execute("DELETE FROM agent_chat.memberships WHERE session_id = %s", (receiver["session_id"],))
        refusal(result(process_api, token, claimed["attempt"]), 404, "NOT_FOUND")
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '31 seconds', "
        "expires_at = clock_timestamp() - interval '1 second'"
    )
    prune(db, limit=1)
    assert (
        db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts WHERE outcome = 'uncertain'").fetchone()[
            "n"
        ]
        == 1
    )
    prune(db, limit=1)
    assert (
        db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts WHERE outcome = 'uncertain'").fetchone()[
            "n"
        ]
        == 2
    )
    assert (
        db.execute("SELECT count(*) AS n FROM agent_chat.recipients WHERE handed_at IS NOT NULL").fetchone()["n"] == 0
    )


@pytest.mark.parametrize("kind", ["consultation", "reply"])
def test_other_addressed_wake_kinds_and_whole_batch_rejection(process_api, credentials, target, send, kind):
    token, binding = target
    parent = send(process_api, credentials, "room context")
    message = send(
        process_api,
        credentials,
        "coordination",
        kind=kind,
        recipients=[binding["session_id"]],
        **({"reply_to": parent["id"]} if kind == "reply" else {}),
    )
    ordinary = send(process_api, credentials, "not a wake", recipients=[binding["session_id"]])
    refusal(claim(process_api, token, [message["id"], ordinary["id"]]), 409, "DELIVERY_INELIGIBLE")
    response = claim(process_api, token, [message["id"]])
    assert response[0] == 200 and response[1]["attempt"]["ordinal"] == 1


def test_ack_projection_expiry_after_recipient_lock_wait_is_not_an_internal_error(
    process_api, credentials, target, send, db, lock_wait, expiry_margin
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    db.execute(
        "UPDATE agent_chat.messages SET expires_at = clock_timestamp() + make_interval(secs => %s)",
        (expiry_margin,),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.recipients FOR UPDATE")
            pending = pool.submit(process_api.request, "POST", f"/v1/messages/{message['id']}/ack", {}, token)
            lock_wait("agent_chat.recipients", timeout=expiry_margin)
            wait_until(
                db,
                "SELECT expires_at <= clock_timestamp() AS ready FROM agent_chat.messages",
                timeout=expiry_margin + 1,
            )
        response = pending.result()
    refusal(response, 410, "MESSAGE_EXPIRED")
    assert db.execute("SELECT acknowledged_at FROM agent_chat.recipients").fetchone()["acknowledged_at"] is None
    assert db.execute("SELECT position FROM agent_chat.event_clock").fetchone()["position"] == 1


def test_ack_lease_expiry_during_recipient_lock_wait_is_stale_instance(
    process_api, credentials, target, send, db, lock_wait, expiry_margin
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    db.execute(
        "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s)",
        (90 - expiry_margin,),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.recipients FOR UPDATE")
            pending = pool.submit(process_api.request, "POST", f"/v1/messages/{message['id']}/ack", {}, token)
            lock_wait("agent_chat.recipients", timeout=expiry_margin)
            wait_until(
                db,
                "SELECT heartbeat_at <= clock_timestamp() - interval '90 seconds' AS ready FROM agent_chat.instances",
                timeout=expiry_margin + 1,
            )
        response = pending.result()
    refusal(response, 409, "STALE_INSTANCE")
    assert db.execute("SELECT acknowledged_at FROM agent_chat.recipients").fetchone()["acknowledged_at"] is None
    assert db.execute("SELECT position FROM agent_chat.event_clock").fetchone()["position"] == 1


def test_pending_is_bounded_read_only_and_returns_whole_retry_batches(process_api, credentials, target, send, db):
    token, binding = target
    messages = [question(process_api, credentials, send, binding)["id"] for _ in range(18)]

    def pending():
        status, body = process_api.request("GET", "/v1/instance/deliveries/pending", token=token)
        assert status == 200 and body["instance_id"] == binding["instance_id"]
        return body["messages"]

    before = db.execute("SELECT position FROM agent_chat.event_clock").fetchone()
    lease = db.execute("SELECT heartbeat_at FROM agent_chat.instances").fetchone()
    assert pending() == messages[:16]
    assert pending() == messages[:16]
    assert db.execute("SELECT position FROM agent_chat.event_clock").fetchone() == before
    assert db.execute("SELECT heartbeat_at FROM agent_chat.instances").fetchone() == lease
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    admitted = claim(process_api, token, messages[:16])[1]
    assert pending() == []  # even other messages wait for the in-flight reservation
    assert result(process_api, token, admitted["attempt"], "deferred", "busy")[0] == 200
    with backoff_held_open(db, admitted["attempt"]["id"]):
        assert pending() == messages[16:]
    time.sleep(1.05)
    assert set(pending()) == set(messages[:16])
    # Processing one member keeps the remaining eligible subset of the retry batch pending.
    assert process_api.request("POST", f"/v1/messages/{messages[0]}/ack", {}, token)[0] == 200
    assert pending() == sorted(messages[1:16])
    for mid in messages[1:16]:
        assert process_api.request("POST", f"/v1/messages/{mid}/ack", {}, token)[0] == 200
    assert pending() == messages[16:]


@pytest.mark.parametrize(
    "condition",
    [
        "message",
        "status",
        "unaddressed",
        "ack",
        "handed",
        "uncertain",
        "expired",
        "scope",
        "limit",
        "exhausted",
        "muted",
        "stopped",
        "plan",
    ],
)
def test_pending_excludes_ineligible_or_terminal_items(process_api, credentials, target, send, db, condition):
    token, binding = target
    message = send(
        process_api,
        credentials,
        "candidate",
        kind=condition if condition in ("message", "status") else "question",
        recipients=[] if condition == "unaddressed" else [binding["session_id"]],
    )
    if condition == "ack":
        assert process_api.request("POST", f"/v1/messages/{message['id']}/ack", {}, token)[0] == 200
    elif condition in ("handed", "uncertain", "exhausted"):
        attempt = claim(process_api, token, [message["id"]])[1]["attempt"]
        outcome, reason = (
            ("failed", "native_unavailable")
            if condition == "exhausted"
            else (condition, "transport_ambiguous" if condition == "uncertain" else None)
        )
        assert result(process_api, token, attempt, outcome, reason)[0] == 200
        if condition == "exhausted":
            # Two more attempts that count, due again: only the count of three refuses the batch.
            backdate(db, 3600)
            for _ in range(2):
                attempt = claim(process_api, token, [message["id"]])[1]["attempt"]
                assert result(process_api, token, attempt, outcome, reason)[0] == 200
                backdate(db, 3600)
    elif condition == "expired":
        db.execute("UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 second'")
    elif condition == "scope":
        db.execute("DELETE FROM agent_chat.memberships WHERE session_id = %s", (binding["session_id"],))
    elif condition == "limit":
        db.execute("UPDATE agent_chat.threads SET agent_replies = 6")
    elif condition == "muted":
        assert (
            process_api.request("POST", f"/v1/sessions/{binding['session_id']}/mute", {"muted": True}, token)[0] == 200
        )
    elif condition in ("stopped", "plan"):
        ready(process_api, token, **{"stopped" if condition == "stopped" else "plan_mode": True})
    assert process_api.request("GET", "/v1/instance/deliveries/pending", token=token)[1]["messages"] == []


@pytest.mark.parametrize("caller", ["operator", "host", "other", "expired"])
def test_pending_authentication_and_concrete_session_scope(
    process_api, credentials, target, register, send, db, caller
):
    token, binding = target
    question(process_api, credentials, send, binding)
    if caller == "operator":
        refusal(
            process_api.request("GET", "/v1/instance/deliveries/pending", token=credentials.operator),
            403,
            "SESSION_FORBIDDEN",
        )
    elif caller == "host":
        refusal(
            process_api.request("GET", "/v1/instance/deliveries/pending", token=credentials.agent),
            401,
            "UNAUTHENTICATED",
        )
    elif caller == "other":
        other, _ = register(process_api, credentials, "other")
        ready(process_api, other)
        assert process_api.request("GET", "/v1/instance/deliveries/pending", token=other)[1]["messages"] == []
    else:
        db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '91 seconds'")
        refusal(process_api.request("GET", "/v1/instance/deliveries/pending", token=token), 409, "STALE_INSTANCE")


def test_end_persists_abandoned_uncertainty_but_cannot_settle_replacement(
    process_api, credentials, target, register, send, db
):
    token, binding = target
    message = question(process_api, credentials, send, binding)
    attempt = claim(process_api, token, [message["id"]])[1]["attempt"]
    assert process_api.request("POST", "/v1/instance/end", {}, token)[0] == 200
    row = db.execute(
        "SELECT outcome, reason FROM agent_chat.delivery_attempts WHERE id = %s", (attempt["id"],)
    ).fetchone()
    assert row == {"outcome": "uncertain", "reason": "claim_expired"}
    replacement, new_binding = register(process_api, credentials, "recipient")
    ready(process_api, replacement)
    next_message = question(process_api, credentials, send, new_binding)
    next_attempt = claim(process_api, replacement, [next_message["id"]])[1]["attempt"]
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '30 seconds', "
        "expires_at = clock_timestamp() - interval '1 second' WHERE id = %s",
        (next_attempt["id"],),
    )
    assert process_api.request("POST", "/v1/instance/end", {}, token)[0] == 200
    assert (
        db.execute("SELECT outcome FROM agent_chat.delivery_attempts WHERE id = %s", (next_attempt["id"],)).fetchone()[
            "outcome"
        ]
        is None
    )


def age_recipient(db, message_id, interval):
    db.execute(
        "UPDATE agent_chat.recipients SET stored_at = clock_timestamp() - %s::interval WHERE message_id = %s",
        (interval, message_id),
    )


def test_pending_offers_only_items_younger_than_the_age_limit(process_api, credentials, target, send, db):
    token, binding = target
    old = question(process_api, credentials, send, binding)["id"]
    young = question(process_api, credentials, send, binding)["id"]
    age_recipient(db, old, "24 hours 1 minute")
    age_recipient(db, young, "23 hours 59 minutes")
    assert process_api.request("GET", "/v1/instance/deliveries/pending", token=token)[1]["messages"] == [young]


def test_deferred_batch_past_the_age_limit_is_not_reoffered_or_claimable(process_api, credentials, target, send, db):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]

    def pending():
        return process_api.request("GET", "/v1/instance/deliveries/pending", token=token)[1]["messages"]

    for _ in range(2):
        attempt = claim(process_api, token, [message])[1]["attempt"]
        assert result(process_api, token, attempt, "deferred", "busy")[0] == 200
        # Move the backoff window into the past instead of sleeping through it.
        db.execute(
            "UPDATE agent_chat.delivery_attempts SET completed_at = completed_at - interval '1 hour' WHERE id = %s",
            (attempt["id"],),
        )
    assert db.execute("SELECT max(ordinal) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 2
    assert pending() == [message]  # the third attempt is otherwise due
    age_recipient(db, message, "24 hours 1 minute")
    assert pending() == []
    refusal(claim(process_api, token, [message]), 409, "DELIVERY_INELIGIBLE")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 2
    # The refusal still committed the settlement of the requesting session's old row.
    row = db.execute("SELECT uncertainty_reason FROM agent_chat.recipients").fetchone()
    assert row["uncertainty_reason"] == "expired_undelivered"


@pytest.mark.parametrize("boundary", ["claim", "pending"])
def test_age_limit_is_judged_after_the_room_lock_wait(
    process_api, credentials, target, send, db, expiry_margin, boundary
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    age_recipient(db, message, f"24 hours - {expiry_margin} seconds")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute(
                "SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s FOR UPDATE", (credentials.principal,)
            )
            waiting = (
                pool.submit(claim, process_api, token, [message])
                if boundary == "claim"
                else pool.submit(process_api.request, "GET", "/v1/instance/deliveries/pending", token=token)
            )
            wait_until(
                db,
                """SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
                AND pid <> pg_backend_pid() AND wait_event_type = 'Lock'
                AND query LIKE '%SELECT 1 FROM agent_chat.principal_rooms%') AS ready""",
                timeout=expiry_margin,
            )
            wait_until(
                db,
                "SELECT stored_at <= clock_timestamp() - interval '24 hours' AS ready FROM agent_chat.recipients",
                timeout=expiry_margin + 1,
            )
        response = waiting.result()
    if boundary == "claim":
        refusal(response, 409, "DELIVERY_INELIGIBLE")
        row = db.execute("SELECT uncertainty_reason FROM agent_chat.recipients").fetchone()
        assert row["uncertainty_reason"] == "expired_undelivered"
    else:
        assert response[0] == 200
        assert response[1]["messages"] == []
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


def test_age_limit_is_judged_after_reconciliation_settles_an_expired_reservation(
    process_api, credentials, target, send, db, expiry_margin
):
    token, binding = target
    stale = question(process_api, credentials, send, binding)["id"]
    assert claim(process_api, token, [stale])[0] == 200
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '2 seconds', "
        "expires_at = clock_timestamp() - interval '1 second'"
    )
    message = question(process_api, credentials, send, binding)["id"]
    age_recipient(db, message, f"24 hours - {expiry_margin} seconds")
    # Settling the unrelated reservation outlasts the margin, so the item crosses the limit inside reconcile().
    db.execute(
        "CREATE FUNCTION agent_chat.slow_settlement() RETURNS trigger LANGUAGE plpgsql AS "
        f"$$ BEGIN PERFORM pg_sleep({expiry_margin + 1}); RETURN NEW; END $$"
    )
    db.execute(
        "CREATE TRIGGER slow_settlement BEFORE UPDATE ON agent_chat.delivery_attempts "
        "FOR EACH ROW EXECUTE FUNCTION agent_chat.slow_settlement()"
    )
    try:
        refusal(claim(process_api, token, [message]), 409, "DELIVERY_INELIGIBLE")
    finally:
        db.execute("DROP TRIGGER slow_settlement ON agent_chat.delivery_attempts")
        db.execute("DROP FUNCTION agent_chat.slow_settlement()")
    rows = db.execute(
        "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE message_id = ANY(%s::uuid[])",
        ([stale, message],),
    ).fetchall()
    assert {str(row["message_id"]): row["uncertainty_reason"] for row in rows} == {
        stale: "claim_expired",
        message: "expired_undelivered",
    }
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 1


def test_expire_undelivered_settles_only_old_unhanded_items_without_an_open_attempt(
    process_api, credentials, target, send, db
):
    token, binding = target
    ids = {
        name: question(process_api, credentials, send, binding)["id"]
        for name in ("old", "young", "handed", "acked", "replied", "open")
    }
    handed = claim(process_api, token, [ids["handed"]])[1]["attempt"]
    assert result(process_api, token, handed)[0] == 200
    assert process_api.request("POST", f"/v1/messages/{ids['acked']}/ack", {}, token)[0] == 200
    db.execute(
        "UPDATE agent_chat.recipients SET replying_message_id = %s WHERE message_id = %s", (ids["old"], ids["replied"])
    )
    open_attempt = claim(process_api, token, [ids["open"]])[1]["attempt"]
    for name, message in ids.items():
        age_recipient(db, message, "1 hour" if name == "young" else "25 hours")

    def reasons():
        rows = db.execute("SELECT message_id, uncertainty_reason FROM agent_chat.recipients").fetchall()
        return {
            name: next(r["uncertainty_reason"] for r in rows if str(r["message_id"]) == message)
            for name, message in ids.items()
        }

    def receipts(message):
        return db.execute(
            "SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt' AND message_id = %s", (message,)
        ).fetchone()["n"]

    def expire(**kwargs):
        with db.transaction():
            events.lock(db)
            return expire_undelivered(db, **kwargs)

    before = receipts(ids["old"])
    assert expire(session=uuid4()) == 0
    assert expire() == 1
    assert reasons() == dict.fromkeys(ids, None) | {"old": "expired_undelivered"}
    assert receipts(ids["old"]) == before + 1
    assert expire() == 0
    assert receipts(ids["old"]) == before + 1
    # The in-flight attempt still settles through its own result.
    assert result(process_api, token, open_attempt)[0] == 200
    assert expire() == 0
    assert reasons()["open"] is None
    assert db.execute("SELECT handed_at FROM agent_chat.recipients WHERE message_id = %s", (ids["open"],)).fetchone()[
        "handed_at"
    ]


def test_pending_reports_body_sizes_and_the_retry_marker(process_api, credentials, target, send, db):
    token, binding = target
    bodies = ["a", "zażółć gęślą jaźń " * 40, "x" * 5000]
    messages = [
        send(
            process_api,
            credentials,
            body,
            kind="question",
            recipients=[binding["session_id"]],
        )["id"]
        for body in bodies
    ]

    def pending():
        status, body = process_api.request("GET", "/v1/instance/deliveries/pending", token=token)
        assert status == 200
        return body

    fresh = pending()
    assert fresh["messages"] == messages
    assert fresh["retry"] is False
    assert fresh["sizes"] == {mid: len(body.encode()) for mid, body in zip(messages, bodies, strict=True)}
    assert all(type(size) is int and size >= 0 for size in fresh["sizes"].values())

    admitted = claim(process_api, token, messages)[1]
    assert result(process_api, token, admitted["attempt"], "deferred", "busy")[0] == 200
    time.sleep(1.05)
    again = pending()
    assert set(again["messages"]) == set(messages)
    assert again["retry"] is True
    assert again["sizes"] == fresh["sizes"]  # every member of the immutable batch, with its size


def test_an_empty_pending_carries_no_sizes(process_api, target):
    token, binding = target
    status, body = process_api.request("GET", "/v1/instance/deliveries/pending", token=token)
    assert status == 200
    assert body == {"session_id": binding["session_id"], "instance_id": binding["instance_id"], "messages": []}


@contextmanager
def recipient_row_held(database, message_id, session_id):
    """Another transaction holds one recipient row until the block ends."""
    with connect(database) as holder:
        holder.execute("BEGIN")
        holder.execute(
            "SELECT 1 FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s FOR UPDATE",
            (message_id, session_id),
        )
        try:
            yield
        finally:
            holder.execute("ROLLBACK")


def due_backlog(process_api, credentials, send, db, binding, count=101):
    """`count` questions past the age limit; the last is the youngest, so a sweep of 100 reaches it last."""
    ids = [question(process_api, credentials, send, binding)["id"] for _ in range(count)]
    db.execute(
        "UPDATE agent_chat.recipients SET stored_at = stored_at - make_interval(secs => %s) WHERE session_id = %s",
        (DELIVERY_MAX_AGE_SECONDS + 120, binding["session_id"]),
    )
    db.execute(
        "UPDATE agent_chat.recipients SET stored_at = clock_timestamp() - make_interval(secs => %s) "
        "WHERE message_id = %s AND session_id = %s",
        (DELIVERY_MAX_AGE_SECONDS + 60, ids[-1], binding["session_id"]),
    )
    return ids


def expired_count(db):
    return db.execute(
        "SELECT count(*) AS n FROM agent_chat.recipients WHERE uncertainty_reason = 'expired_undelivered'"
    ).fetchone()["n"]


def test_a_refused_claim_keeps_a_full_expiry_pass_when_its_refusal_sweep_cannot_lock(
    process_api, credentials, target, send, db, database
):
    """#186: the claim's sweep settles its limit of 100 items before the admission refuses it. The refusal-path
    sweep then waits on the next due item, which another transaction holds; only that sweep rolls back.
    """
    token, binding = target
    backlog = due_backlog(process_api, credentials, send, db, binding)
    fresh = question(process_api, credentials, send, binding)["id"]
    ready(process_api, token, plan_mode=True)
    with recipient_row_held(database, backlog[-1], binding["session_id"]):
        response = claim(process_api, token, [fresh])
    refusal(response, 409, "DELIVERY_BLOCKED")
    assert expired_count(db) == 100
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


def test_a_refused_claim_expires_the_whole_backlog_when_its_refusal_sweep_can_lock(
    process_api, credentials, target, send, db
):
    """#186, unlocked counterpart of the test above: the same 101 due items, no held row. The claim's sweep settles
    100 before the admission refuses it, and the refusal-path sweep then settles the 101st.
    """
    token, binding = target
    due_backlog(process_api, credentials, send, db, binding)
    fresh = question(process_api, credentials, send, binding)["id"]
    ready(process_api, token, plan_mode=True)
    response = claim(process_api, token, [fresh])
    refusal(response, 409, "DELIVERY_BLOCKED")
    assert expired_count(db) == 101
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


def test_a_result_refused_before_its_sweep_keeps_its_refusal_when_the_refusal_sweep_cannot_lock(
    process_api, credentials, target, send, db, database
):
    """#186: a result for an unknown attempt is refused before the normal sweep. When its refusal-path sweep waits
    on a held item, here the oldest due one, the sweep rolls back alone and the caller still learns the refusal, not
    a database failure.
    """
    token, binding = target
    backlog = due_backlog(process_api, credentials, send, db, binding)
    with recipient_row_held(database, backlog[0], binding["session_id"]):
        response = result(process_api, token, {"id": str(uuid4())})
    refusal(response, 404, "NOT_FOUND")
    assert expired_count(db) == 0


class _SweepConnection:
    """A stand-in for the refusal sweep's connection: its savepoint fails, leaving the given transaction status."""

    def __init__(self, status):
        self.info = SimpleNamespace(transaction_status=status)

    @contextmanager
    def transaction(self):
        yield
        raise QueryCanceled("canceling statement due to statement timeout")


@pytest.mark.parametrize(
    "status,absorbed",
    [(TransactionStatus.INTRANS, True), (TransactionStatus.INERROR, False)],
    ids=["rolled_back", "release_failed"],
)
def test_a_refusal_sweep_error_is_absorbed_only_while_the_transaction_can_commit(monkeypatch, status, absorbed):
    """#187 review: a cancel can hit the savepoint's RELEASE and leave the transaction failed. Its COMMIT would then
    roll back the call's earlier sweep without an error, so the sweep error must propagate.
    """
    monkeypatch.setattr(deliveries, "reconcile", lambda db, session: None)
    monkeypatch.setattr(deliveries, "expire_undelivered", lambda db, session: None)
    actor = SimpleNamespace(session_id=uuid4())
    if absorbed:
        deliveries._refusal_sweep(_SweepConnection(status), actor)
    else:
        with pytest.raises(QueryCanceled):
            deliveries._refusal_sweep(_SweepConnection(status), actor)


def test_multi_room_claim_refuses_not_found_without_all_grants_or_memberships_and_guards_non_instance(
    process_api, credentials, target, db
):
    token, binding = target
    r1 = credentials.room
    r2 = str(uuid4())
    operator = db.execute("SELECT id FROM agent_chat.principals WHERE kind = 'operator'").fetchone()["id"]
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, %s, 'Room 2')", (r2, "room-" + r2[:8]))
    for principal in (credentials.principal, operator):
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal, r2))
    db.execute("INSERT INTO agent_chat.memberships VALUES (%s, %s)", (r2, binding["session_id"]))
    m1 = process_api.request(
        "POST",
        f"/v1/rooms/{r1}/messages",
        {"kind": "question", "body": "one", "recipients": [binding["session_id"]]},
        credentials.operator,
        {"Idempotency-Key": str(uuid4())},
    )[1]["id"]
    m2 = process_api.request(
        "POST",
        f"/v1/rooms/{r2}/messages",
        {"kind": "question", "body": "two", "recipients": [binding["session_id"]]},
        credentials.operator,
        {"Idempotency-Key": str(uuid4())},
    )[1]["id"]
    events_before = db.execute("SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt'").fetchone()["n"]

    receipt_count_sql = "SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt'"

    db.execute(
        "DELETE FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s",
        (credentials.principal, r2),
    )
    refusal(claim(process_api, token, [m1, m2]), 404, "NOT_FOUND")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    assert db.execute(receipt_count_sql).fetchone()["n"] == events_before

    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (credentials.principal, r2))
    db.execute(
        "DELETE FROM agent_chat.memberships WHERE room_id = %s AND session_id = %s",
        (r2, binding["session_id"]),
    )
    refusal(claim(process_api, token, [m1, m2]), 404, "NOT_FOUND")
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    assert db.execute(receipt_count_sql).fetchone()["n"] == events_before

    operator_actor = auth.authenticate(db, credentials.operator)
    with pytest.raises(models.ChatError, match="^SESSION_FORBIDDEN$"), db.transaction():
        auth.authorize_message_rooms(db, operator_actor, [uuid4()], agent_locked=True)


def test_a_batch_from_the_default_room_and_a_declared_repository_room_is_handed_and_acknowledged(
    process_api, credentials, target, send, db
):
    token, binding = target
    room = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'widgets', 'widgets')", (room,))
    db.execute("INSERT INTO agent_chat.principal_rooms SELECT id, %s FROM agent_chat.principals", (room,))
    work = {"repositories": {"github": ["acme/widgets"]}}
    assert process_api.request("POST", "/v1/instance/work", work, token)[0] == 200
    second = SimpleNamespace(operator=credentials.operator, room=room)
    messages = [question(process_api, place, send, binding)["id"] for place in (credentials, second)]
    assert offered(process_api, token) == messages
    status, admitted = claim(process_api, token, messages)
    assert status == 200, admitted
    assert result(process_api, token, admitted["attempt"])[0] == 200
    for message in messages:
        assert process_api.request("POST", f"/v1/messages/{message}/ack", {}, token)[0] == 200
    settled = db.execute("SELECT handed_at, acknowledged_at FROM agent_chat.recipients").fetchall()
    assert len(settled) == 2 and all(row["handed_at"] and row["acknowledged_at"] for row in settled)


def _wait_until_true(database, query, params, *, timeout):
    deadline = time.monotonic() + timeout
    with connect(database) as probe:
        while time.monotonic() < deadline:
            row = probe.execute(query, params).fetchone()
            if row is not None and row["ready"]:
                return
            time.sleep(0.01)
    raise AssertionError("timed out waiting for cutoff crossing")


def test_claim_refuses_when_age_limit_or_lease_crosses_after_recipient_refresh(
    process_api, credentials, target, send, db, database, expiry_margin, monkeypatch
):
    token, binding = target
    aged_id = question(process_api, credentials, send, binding)["id"]
    db.execute(
        "UPDATE agent_chat.recipients "
        "SET stored_at = clock_timestamp() - make_interval(secs => %s) "
        "WHERE message_id = %s AND session_id = %s",
        (DELIVERY_MAX_AGE_SECONDS - expiry_margin, aged_id, binding["session_id"]),
    )
    real_consultations = deliveries.consultations
    fired = []

    def cross_age_then_consult(*args, **kwargs):
        _wait_until_true(
            database,
            "SELECT stored_at <= clock_timestamp() - make_interval(secs => %s) AS ready "
            "FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
            (DELIVERY_MAX_AGE_SECONDS, aged_id, binding["session_id"]),
            timeout=expiry_margin + 2.0,
        )
        fired.append(True)
        return real_consultations(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(deliveries, "consultations", cross_age_then_consult)
        with pytest.raises(models.ChatError, match="^DELIVERY_INELIGIBLE$"):
            deliveries.claim(
                db, auth.authenticate(db, token), uuid4(), models.DeliveryClaim(messages=(UUID(aged_id),))
            )
    assert fired
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_batches").fetchone()["n"] == 0
    reason = db.execute(
        "SELECT uncertainty_reason FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
        (aged_id, binding["session_id"]),
    ).fetchone()
    assert reason == {"uncertainty_reason": "expired_undelivered"}

    fresh_id = question(process_api, credentials, send, binding)["id"]
    db.execute(
        "UPDATE agent_chat.instances "
        "SET heartbeat_at = clock_timestamp() - make_interval(secs => %s) WHERE id = %s",
        (LEASE_SECONDS - expiry_margin, binding["instance_id"]),
    )
    fired.clear()

    def cross_lease_then_consult(*args, **kwargs):
        _wait_until_true(
            database,
            "SELECT heartbeat_at <= clock_timestamp() - make_interval(secs => %s) AS ready "
            "FROM agent_chat.instances WHERE id = %s",
            (LEASE_SECONDS, binding["instance_id"]),
            timeout=expiry_margin + 2.0,
        )
        fired.append(True)
        return real_consultations(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(deliveries, "consultations", cross_lease_then_consult)
        with pytest.raises(models.ChatError, match="^STALE_INSTANCE$"):
            deliveries.claim(
                db, auth.authenticate(db, token), uuid4(), models.DeliveryClaim(messages=(UUID(fresh_id),))
            )
    assert fired
    assert db.execute("SELECT count(*) AS n FROM agent_chat.delivery_attempts").fetchone()["n"] == 0


def test_claim_and_result_replays_refuse_when_lease_lapses_mid_call(
    process_api, credentials, target, send, db, database, expiry_margin, monkeypatch
):
    token, binding = target
    msg_id = question(process_api, credentials, send, binding)["id"]
    key = uuid4()
    status, admitted = claim(process_api, token, [msg_id], key)
    assert status == 200
    assert result(process_api, token, admitted["attempt"], "handed")[0] == 200

    actor = auth.authenticate(db, token)
    real_expire = deliveries.expire_undelivered
    fired = []

    def cross_lease_then_expire(*args, **kwargs):
        _wait_until_true(
            database,
            "SELECT heartbeat_at <= clock_timestamp() - make_interval(secs => %s) AS ready "
            "FROM agent_chat.instances WHERE id = %s",
            (LEASE_SECONDS, binding["instance_id"]),
            timeout=expiry_margin + 2.0,
        )
        fired.append(True)
        return real_expire(*args, **kwargs)

    def arm_lease():
        db.execute(
            "UPDATE agent_chat.instances "
            "SET heartbeat_at = clock_timestamp() - make_interval(secs => %s) WHERE id = %s",
            (LEASE_SECONDS - expiry_margin, binding["instance_id"]),
        )

    arm_lease()
    with monkeypatch.context() as patch:
        patch.setattr(deliveries, "expire_undelivered", cross_lease_then_expire)
        with pytest.raises(models.ChatError, match="^STALE_INSTANCE$"):
            deliveries.claim(db, actor, key, models.DeliveryClaim(messages=(UUID(msg_id),)))
    assert fired

    fired.clear()
    arm_lease()
    with monkeypatch.context() as patch:
        patch.setattr(deliveries, "expire_undelivered", cross_lease_then_expire)
        with pytest.raises(models.ChatError, match="^STALE_INSTANCE$"):
            deliveries.result(
                db, actor, UUID(admitted["attempt"]["id"]), models.DeliveryResult(outcome="handed")
            )
    assert fired


@pytest.mark.parametrize("counted", [("deferred", "offline"), ("failed", "native_unavailable")])
def test_exhausted_batch_marks_uncertainty_immediately_and_updates_gauges(
    process_api, credentials, target, send, db, counted
):
    token, binding = target
    message = question(process_api, credentials, send, binding)["id"]
    acked = question(process_api, credentials, send, binding)["id"]
    attempts(process_api, token, db, [message, acked], [counted] * 2)
    status, third = claim(process_api, token, [message, acked])
    assert status == 200 and third["attempt"]["ordinal"] == 3
    # Acking a sibling while attempt 3 is in flight must not stamp delivery_exhausted on that sibling.
    assert process_api.request("POST", f"/v1/messages/{acked}/ack", {}, token)[0] == 200
    events_before = db.execute(
        "SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt' AND message_id = %s",
        (message,),
    ).fetchone()["n"]
    assert result(process_api, token, third["attempt"], *counted)[0] == 200
    events_after = db.execute(
        "SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt' AND message_id = %s",
        (message,),
    ).fetchone()["n"]
    assert events_after - events_before == 1
    assert offered(process_api, token) == []
    assert gauge(process_api, "agent_chat_delivery_pending") == 0
    assert gauge(process_api, "agent_chat_delivery_uncertain") == 1
    rows = {
        str(r["message_id"]): r["uncertainty_reason"]
        for r in db.execute(
            "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE session_id = %s",
            (binding["session_id"],),
        ).fetchall()
    }
    assert rows == {message: "delivery_exhausted", acked: None}
    history_status, history = process_api.request("GET", f"/v1/rooms/{credentials.room}/history", token=token)
    assert history_status == 200
    rec = next(m["receipts"][0] for m in history["messages"] if m["id"] == message)
    assert rec["uncertainty_reason"] == "delivery_exhausted"
    status_code, status_body = process_api.request("GET", "/v1/instance/status", token=token)
    assert status_code == 200 and status_body["pending"] == 0 and status_body["uncertain"] == 1
    refusal(claim(process_api, token, [message, acked]), 409, "DELIVERY_EXHAUSTED")


def test_exhausted_batch_past_24h_leaves_uncertainty_for_expiry_sweep(
    process_api, credentials, target, send, db
):
    token, binding = target
    aged = question(process_api, credentials, send, binding)["id"]
    young = question(process_api, credentials, send, binding)["id"]
    attempts(process_api, token, db, [aged, young], [("failed", "native_unavailable")] * 2)
    status, third = claim(process_api, token, [aged, young])
    assert status == 200 and third["attempt"]["ordinal"] == 3
    # Cross DELIVERY_MAX_AGE_SECONDS while the third counted attempt is open.
    db.execute(
        "UPDATE agent_chat.recipients SET stored_at = clock_timestamp() - interval '25 hours' "
        "WHERE message_id = %s AND session_id = %s",
        (aged, binding["session_id"]),
    )
    assert result(process_api, token, third["attempt"], "failed", "native_unavailable")[0] == 200
    rows = {
        str(r["message_id"]): r["uncertainty_reason"]
        for r in db.execute(
            "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE session_id = %s",
            (binding["session_id"],),
        ).fetchall()
    }
    assert rows == {young: "delivery_exhausted", aged: None}
    with db.transaction():
        events.lock(db)
        assert deliveries.expire_undelivered(db, session=UUID(binding["session_id"])) == 1
    aged_reason = db.execute(
        "SELECT uncertainty_reason FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
        (aged, binding["session_id"]),
    ).fetchone()["uncertainty_reason"]
    assert aged_reason == "expired_undelivered"


def test_017_backfills_attempt_messages_and_settles_exhausted_young_batches(database, monkeypatch):
    with connect(database) as client:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:16])
            storage.migrate(client)
        room = client.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
        sender, recipient = seed_actor(client, room), seed_actor(client, room)
        client.execute(
            "UPDATE agent_chat.instances SET native_state = 'idle', stopped = false, plan_mode = false WHERE id = %s",
            (recipient.instance_id,),
        )

        def seed_batch(message_ids, attempt_specs, *, age="1 hour", acked_ids=()):
            batch_id = uuid4()
            with client.transaction():
                for msg_id in message_ids:
                    thread_id = uuid4()
                    client.execute(
                        "INSERT INTO agent_chat.threads(id, room_id, root_message_id) VALUES (%s, %s, %s)",
                        (thread_id, room, msg_id),
                    )
                    client.execute(
                        """INSERT INTO agent_chat.messages(id, room_id, thread_id, sender_principal_id,
                               sender_session_id, kind, body)
                           VALUES (%s, %s, %s, %s, %s, 'question', 'written before 017')""",
                        (msg_id, room, thread_id, sender.principal_id, sender.session_id),
                    )
                    events.lock(client)
                    events.append(client, room, "message", msg_id)
                client.execute(
                    "INSERT INTO agent_chat.delivery_batches(id, session_id, message_ids) VALUES (%s, %s, %s)",
                    (batch_id, recipient.session_id, list(message_ids)),
                )
                for msg_id in message_ids:
                    client.execute(
                        """INSERT INTO agent_chat.recipients(
                               message_id, session_id, delivery_batch_id, stored_at, acknowledged_at
                           )
                           VALUES (
                               %s, %s, %s, clock_timestamp() - %s::interval,
                               CASE WHEN %s THEN clock_timestamp() END
                           )""",
                        (msg_id, recipient.session_id, batch_id, age, msg_id in acked_ids),
                    )
                for ordinal, (outcome, reason) in enumerate(attempt_specs, 1):
                    client.execute(
                        """INSERT INTO agent_chat.delivery_attempts(
                               id, batch_id, session_id, instance_id, request_key,
                               ordinal, admitted_at, expires_at, outcome, reason, completed_at
                           )
                           SELECT %s, %s, %s, %s, %s, %s, at, at + interval '30 seconds', %s, %s, at
                           FROM (SELECT clock_timestamp() - interval '1 hour' AS at) AS past""",
                        (
                            uuid4(), batch_id, recipient.session_id, recipient.instance_id,
                            uuid4(), ordinal, outcome, reason,
                        ),
                    )

        young, acked, old, live = uuid4(), uuid4(), uuid4(), uuid4()
        seed_batch(
            [young, acked],
            [("deferred", "offline"), ("failed", "native_unavailable"), ("deferred", "offline")],
            acked_ids=(acked,),
        )
        seed_batch([old], [("failed", "native_unavailable")] * 3, age="25 hours")
        seed_batch(
            [live],
            [("failed", "native_unavailable"), ("deferred", "busy"), ("failed", "native_unavailable"),
             ("deferred", "busy")],
        )
        before_pos = client.execute("SELECT position FROM agent_chat.event_clock").fetchone()["position"]

        storage.migrate(client)
        storage.migrate(client)
        ledger = client.execute("SELECT max(version) AS v FROM agent_chat.schema_migrations").fetchone()
        assert ledger == {"v": len(storage.MIGRATIONS)}

        mismatched = client.execute(
            """SELECT count(*) AS n FROM agent_chat.delivery_attempts a
               JOIN agent_chat.delivery_batches b ON b.id = a.batch_id
               WHERE a.message_ids IS DISTINCT FROM b.message_ids"""
        ).fetchone()["n"]
        assert mismatched == 0

        reasons = {
            row["message_id"]: row["uncertainty_reason"]
            for row in client.execute(
                "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE session_id = %s",
                (recipient.session_id,),
            ).fetchall()
        }
        assert reasons == {young: "delivery_exhausted", acked: None, old: None, live: None}

        after_pos = client.execute("SELECT position FROM agent_chat.event_clock").fetchone()["position"]
        assert after_pos == before_pos + 1
        new_events = client.execute(
            "SELECT kind, message_id, session_id FROM agent_chat.events WHERE position > %s",
            (before_pos,),
        ).fetchall()
        assert new_events == [{"kind": "receipt", "message_id": young, "session_id": recipient.session_id}]

        snaps = receipts.snapshots(client, [young, acked])
        for msg_id in (young, acked):
            assert snaps[msg_id][0]["delivery"] == {
                "attempt": 3,
                "outcome": "deferred",
                "reason": "offline",
            }

        with client.transaction():
            events.lock(client)
            assert deliveries.expire_undelivered(client, session=recipient.session_id) == 1
        old_reason = client.execute(
            "SELECT uncertainty_reason FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
            (old, recipient.session_id),
        ).fetchone()["uncertainty_reason"]
        assert old_reason == "expired_undelivered"

        with pytest.raises(CheckViolation), client.transaction():
            client.execute(
                "UPDATE agent_chat.delivery_attempts SET message_ids = '{}'::uuid[] "
                "WHERE id = (SELECT id FROM agent_chat.delivery_attempts LIMIT 1)"
            )


def test_subset_retry_after_acknowledged_sibling_preserves_history_and_replays(
    process_api, credentials, target, send, db
):
    token, binding = target
    m1 = question(process_api, credentials, send, binding)["id"]
    m2 = question(process_api, credentials, send, binding)["id"]
    key1, key2 = uuid4(), uuid4()
    status, first = claim(process_api, token, [m1, m2], key1)
    assert status == 200 and first["attempt"]["ordinal"] == 1
    assert result(process_api, token, first["attempt"], "deferred", "busy")[0] == 200
    backdate(db, 3600)
    assert (offered(process_api, token), gauge(process_api)) == (sorted([m1, m2]), 2)

    assert process_api.request("POST", f"/v1/messages/{m1}/ack", {}, token)[0] == 200
    pend_status, pend_body = process_api.request("GET", "/v1/instance/deliveries/pending", token=token)
    assert pend_status == 200 and pend_body["messages"] == [m2] and pend_body["retry"] is True
    assert list(pend_body["sizes"]) == [m2]
    assert gauge(process_api) == 1
    refusal(claim(process_api, token, [m1, m2]), 409, "DELIVERY_INELIGIBLE")

    status, second = claim(process_api, token, [m2], key2)
    assert status == 200 and second["attempt"]["ordinal"] == 2
    assert result(process_api, token, second["attempt"], "handed")[0] == 200

    rows = {
        str(r["message_id"]): (r["handed_at"], r["delivery_batch_id"])
        for r in db.execute(
            "SELECT message_id, handed_at, delivery_batch_id FROM agent_chat.recipients WHERE session_id = %s",
            (binding["session_id"],),
        ).fetchall()
    }
    assert rows[m1][0] is None and rows[m2][0] is not None
    batches = db.execute("SELECT id, message_ids FROM agent_chat.delivery_batches").fetchall()
    assert len(batches) == 1
    batch = batches[0]
    assert [str(mid) for mid in batch["message_ids"]] == sorted([m1, m2])
    assert rows[m1][1] == rows[m2][1] == batch["id"]

    hist_status, history = process_api.request("GET", f"/v1/rooms/{credentials.room}/history", token=token)
    assert hist_status == 200
    by_id = {m["id"]: m["receipts"][0] for m in history["messages"]}
    assert by_id[m1]["delivery"] == {"attempt": 1, "outcome": "deferred", "reason": "busy"}
    assert by_id[m2]["delivery"] == {"attempt": 2, "outcome": "handed", "reason": None}

    replay1_status, replay1 = claim(process_api, token, [m1, m2], key1)
    assert replay1_status == 200 and replay1["dispatch"] is False and replay1["attempt"]["ordinal"] == 1
    replay2_status, replay2 = claim(process_api, token, [m2], key2)
    assert replay2_status == 200 and replay2["dispatch"] is False and replay2["attempt"]["ordinal"] == 2
    refusal(claim(process_api, token, [m2]), 409, "DELIVERY_CLOSED")


def test_subset_retry_after_consultation_limit_on_sibling_thread(process_api, credentials, target, send, db):
    token, binding = target
    m1 = question(process_api, credentials, send, binding)
    m2 = question(process_api, credentials, send, binding)
    attempts(process_api, token, db, [m1["id"], m2["id"]], [("deferred", "busy")])
    assert (offered(process_api, token), gauge(process_api)) == (sorted([m1["id"], m2["id"]]), 2)

    sibling = send(process_api, credentials, "sibling", thread_id=m1["thread_id"])
    for _ in range(6):
        send(process_api, credentials, "agent continuation", token, kind="reply", reply_to=sibling["id"])

    assert (offered(process_api, token), gauge(process_api)) == ([m2["id"]], 1)
    refusal(claim(process_api, token, [m1["id"], m2["id"]]), 409, "CONSULTATION_LIMIT")
    status, second = claim(process_api, token, [m2["id"]])
    assert status == 200 and second["attempt"]["ordinal"] == 2


def test_subset_retry_rejects_omitting_eligible_sibling(process_api, credentials, target, send, db):
    token, binding = target
    m1, m2, m3 = (question(process_api, credentials, send, binding)["id"] for _ in range(3))
    attempts(process_api, token, db, [m1, m2, m3], [("deferred", "busy")])
    assert process_api.request("POST", f"/v1/messages/{m1}/ack", {}, token)[0] == 200
    assert (offered(process_api, token), gauge(process_api)) == (sorted([m2, m3]), 2)
    refusal(claim(process_api, token, [m2]), 409, "DELIVERY_BATCH_CONFLICT")
    status, second = claim(process_api, token, [m2, m3])
    assert status == 200 and second["attempt"]["ordinal"] == 2
    assert result(process_api, token, second["attempt"], "handed")[0] == 200


def test_subset_retry_allows_partial_age_out_and_settles_expired_sibling(process_api, credentials, target, send, db):
    token, binding = target
    m1, m2 = (question(process_api, credentials, send, binding)["id"] for _ in range(2))
    attempts(process_api, token, db, [m1, m2], [("deferred", "busy")])
    age_recipient(db, m1, "25 hours")
    assert (offered(process_api, token), gauge(process_api)) == ([m2], 1)
    status, aged_retry = claim(process_api, token, [m2])
    assert status == 200 and aged_retry["attempt"]["ordinal"] == 2
    m1_reason = db.execute(
        "SELECT uncertainty_reason FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
        (m1, binding["session_id"]),
    ).fetchone()["uncertainty_reason"]
    assert m1_reason == "expired_undelivered"


def test_subset_retry_enforces_backoff_and_exhaustion(process_api, credentials, target, send, db):
    token, binding = target
    m1 = question(process_api, credentials, send, binding)["id"]
    m2 = question(process_api, credentials, send, binding)["id"]
    status, first = claim(process_api, token, [m1, m2])
    assert status == 200
    assert result(process_api, token, first["attempt"], "deferred", "busy")[0] == 200
    assert process_api.request("POST", f"/v1/messages/{m1}/ack", {}, token)[0] == 200

    with backoff_held_open(db, first["attempt"]["id"]):
        refusal(claim(process_api, token, [m2]), 409, "DELIVERY_BACKOFF")
    backdate(db, 3600)

    for ordinal in range(2, 5):
        status, admitted = claim(process_api, token, [m2])
        assert status == 200 and admitted["attempt"]["ordinal"] == ordinal
        assert result(process_api, token, admitted["attempt"], "failed", "native_unavailable")[0] == 200
        backdate(db, 3600)

    reasons = {
        str(r["message_id"]): r["uncertainty_reason"]
        for r in db.execute(
            "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE session_id = %s",
            (binding["session_id"],),
        ).fetchall()
    }
    assert reasons == {m1: None, m2: "delivery_exhausted"}
    refusal(claim(process_api, token, [m2]), 409, "DELIVERY_EXHAUSTED")


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("handed", None),
        ("uncertain", "transport_ambiguous"),
        ("claim_expired", None),
        ("exhausted", None),
    ],
)
def test_omitted_sibling_resumes_after_narrowed_subset_settles_or_exhausts(
    process_api, credentials, target, send, db, mode, reason
):
    token, binding = target
    m1 = question(process_api, credentials, send, binding)
    m2 = question(process_api, credentials, send, binding)
    key1, key2, key3 = uuid4(), uuid4(), uuid4()

    status, first = claim(process_api, token, [m1["id"], m2["id"]], key1)
    assert status == 200 and first["attempt"]["ordinal"] == 1
    first_batch_id = first["attempt"]["batch_id"]
    first_outcome = ("failed", "native_unavailable") if mode == "exhausted" else ("deferred", "busy")
    assert result(process_api, token, first["attempt"], *first_outcome)[0] == 200
    backdate(db, 3600)

    sibling = send(process_api, credentials, "sibling", thread_id=m1["thread_id"])
    for _ in range(6):
        send(process_api, credentials, "agent continuation", token, kind="reply", reply_to=sibling["id"])

    assert (offered(process_api, token), gauge(process_api)) == ([m2["id"]], 1)
    if mode == "handed":
        status, narrowed = claim(process_api, token, [m2["id"]], key2)
        assert status == 200 and narrowed["attempt"]["ordinal"] == 2
        assert result(process_api, token, narrowed["attempt"], "handed")[0] == 200
        expected_next_ordinal = 3
        m2_terminal_refusal = "DELIVERY_CLOSED"
        expected_uncertain = 0
        expected_m2_delivery = {"attempt": 2, "outcome": "handed", "reason": None}
    elif mode == "uncertain":
        status, narrowed = claim(process_api, token, [m2["id"]], key2)
        assert status == 200 and narrowed["attempt"]["ordinal"] == 2
        assert result(process_api, token, narrowed["attempt"], "uncertain", reason)[0] == 200
        expected_next_ordinal = 3
        m2_terminal_refusal = "DELIVERY_CLOSED"
        expected_uncertain = 1
        expected_m2_delivery = {"attempt": 2, "outcome": "uncertain", "reason": reason}
    elif mode == "claim_expired":
        status, narrowed = claim(process_api, token, [m2["id"]], key2)
        assert status == 200 and narrowed["attempt"]["ordinal"] == 2
        db.execute(
            "UPDATE agent_chat.delivery_attempts "
            "SET admitted_at = clock_timestamp() - interval '31 seconds', "
            "    expires_at = clock_timestamp() - interval '1 second' "
            "WHERE id = %s",
            (narrowed["attempt"]["id"],),
        )
        with db.transaction():
            events.lock(db)
            assert deliveries.reconcile(db, session=UUID(binding["session_id"])) == 1
        expected_next_ordinal = 3
        m2_terminal_refusal = "DELIVERY_CLOSED"
        expected_uncertain = 1
        expected_m2_delivery = {"attempt": 2, "outcome": "uncertain", "reason": "claim_expired"}
    else:
        for ordinal in (2, 3):
            req_key = key2 if ordinal == 2 else uuid4()
            status, narrowed = claim(process_api, token, [m2["id"]], req_key)
            assert status == 200 and narrowed["attempt"]["ordinal"] == ordinal
            assert result(process_api, token, narrowed["attempt"], "failed", "native_unavailable")[0] == 200
            backdate(db, 3600)
        expected_next_ordinal = 4
        m2_terminal_refusal = "DELIVERY_EXHAUSTED"
        expected_uncertain = 1
        expected_m2_delivery = {"attempt": 3, "outcome": "failed", "reason": "native_unavailable"}

    m1_row = db.execute(
        "SELECT handed_at, uncertainty_reason FROM agent_chat.recipients "
        "WHERE message_id = %s AND session_id = %s",
        (m1["id"], binding["session_id"]),
    ).fetchone()
    assert m1_row["handed_at"] is None and m1_row["uncertainty_reason"] is None
    assert (offered(process_api, token), gauge(process_api)) == ([], 0)

    send(process_api, credentials, "operator reset", kind="reply", reply_to=sibling["id"])

    assert (offered(process_api, token), gauge(process_api)) == ([m1["id"]], 1)
    assert gauge(process_api, "agent_chat_delivery_uncertain") == expected_uncertain
    refusal(claim(process_api, token, [m2["id"]]), 409, m2_terminal_refusal)

    status, resumed = claim(process_api, token, [m1["id"]], key3)
    assert status == 200 and resumed["dispatch"] is True
    assert resumed["attempt"]["batch_id"] == first_batch_id
    assert resumed["attempt"]["ordinal"] == expected_next_ordinal
    assert result(process_api, token, resumed["attempt"], "handed")[0] == 200

    hist_status, history = process_api.request("GET", f"/v1/rooms/{credentials.room}/history", token=token)
    assert hist_status == 200
    by_id = {m["id"]: m["receipts"][0] for m in history["messages"] if m["receipts"]}
    assert by_id[m1["id"]]["delivery"] == {
        "attempt": expected_next_ordinal,
        "outcome": "handed",
        "reason": None,
    }
    assert by_id[m2["id"]]["delivery"] == expected_m2_delivery
    if mode == "handed":
        assert by_id[m2["id"]]["handed_at"] is not None
    elif mode == "uncertain":
        assert by_id[m2["id"]]["uncertainty_reason"] == reason
    elif mode == "claim_expired":
        assert by_id[m2["id"]]["uncertainty_reason"] == "claim_expired"
    else:
        assert by_id[m2["id"]]["uncertainty_reason"] == "delivery_exhausted"

    replay1_status, replay1 = claim(process_api, token, [m1["id"], m2["id"]], key1)
    assert replay1_status == 200 and replay1["dispatch"] is False and replay1["attempt"]["ordinal"] == 1
    replay2_status, replay2 = claim(process_api, token, [m2["id"]], key2)
    assert replay2_status == 200 and replay2["dispatch"] is False and replay2["attempt"]["ordinal"] == 2
    replay3_status, replay3 = claim(process_api, token, [m1["id"]], key3)
    assert (
        replay3_status == 200
        and replay3["dispatch"] is False
        and replay3["attempt"]["ordinal"] == expected_next_ordinal
    )
    refusal(claim(process_api, token, [m2["id"]]), 409, m2_terminal_refusal)
    refusal(claim(process_api, token, [m1["id"]]), 409, "DELIVERY_CLOSED")


def test_mixed_attempt_counts_exhaust_only_the_member_at_three_counted_attempts(
    process_api, credentials, target, send, db
):
    token, binding = target
    m1 = question(process_api, credentials, send, binding)
    m2 = question(process_api, credentials, send, binding)

    status, first = claim(process_api, token, [m1["id"], m2["id"]])
    assert status == 200 and first["attempt"]["ordinal"] == 1
    assert result(process_api, token, first["attempt"], "failed", "native_unavailable")[0] == 200
    backdate(db, 3600)

    sibling = send(process_api, credentials, "sibling", thread_id=m1["thread_id"])
    for _ in range(6):
        send(process_api, credentials, "agent continuation", token, kind="reply", reply_to=sibling["id"])

    status, second = claim(process_api, token, [m2["id"]])
    assert status == 200 and second["attempt"]["ordinal"] == 2
    assert result(process_api, token, second["attempt"], "failed", "native_unavailable")[0] == 200
    backdate(db, 3600)

    send(process_api, credentials, "operator reset", kind="reply", reply_to=sibling["id"])
    assert (offered(process_api, token), gauge(process_api)) == (sorted([m1["id"], m2["id"]]), 2)

    status, third = claim(process_api, token, [m1["id"], m2["id"]])
    assert status == 200 and third["attempt"]["ordinal"] == 3
    assert result(process_api, token, third["attempt"], "failed", "native_unavailable")[0] == 200
    reasons = {
        str(r["message_id"]): r["uncertainty_reason"]
        for r in db.execute(
            "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE session_id = %s",
            (binding["session_id"],),
        ).fetchall()
    }
    assert reasons == {m1["id"]: None, m2["id"]: "delivery_exhausted"}

    backdate(db, 3600)
    assert (offered(process_api, token), gauge(process_api)) == ([m1["id"]], 1)
    assert gauge(process_api, "agent_chat_delivery_uncertain") == 1

    status, fourth = claim(process_api, token, [m1["id"]])
    assert status == 200 and fourth["attempt"]["ordinal"] == 4
    assert result(process_api, token, fourth["attempt"], "failed", "native_unavailable")[0] == 200
    reasons = {
        str(r["message_id"]): r["uncertainty_reason"]
        for r in db.execute(
            "SELECT message_id, uncertainty_reason FROM agent_chat.recipients WHERE session_id = %s",
            (binding["session_id"],),
        ).fetchall()
    }
    assert reasons == {m1["id"]: "delivery_exhausted", m2["id"]: "delivery_exhausted"}
    assert (offered(process_api, token), gauge(process_api)) == ([], 0)
    assert gauge(process_api, "agent_chat_delivery_uncertain") == 2


def test_divergent_backoff_offers_and_claims_ready_sibling_while_other_is_in_backoff(
    process_api, credentials, target, send, db
):
    token, binding = target
    m1 = question(process_api, credentials, send, binding)
    m2 = question(process_api, credentials, send, binding)

    status, first = claim(process_api, token, [m1["id"], m2["id"]])
    assert status == 200 and first["attempt"]["ordinal"] == 1
    assert result(process_api, token, first["attempt"], "failed", "native_unavailable")[0] == 200
    backdate(db, 3600)

    sibling = send(process_api, credentials, "sibling", thread_id=m1["thread_id"])
    for _ in range(6):
        send(process_api, credentials, "agent continuation", token, kind="reply", reply_to=sibling["id"])

    status, second = claim(process_api, token, [m2["id"]])
    assert status == 200 and second["attempt"]["ordinal"] == 2
    assert result(process_api, token, second["attempt"], "failed", "native_unavailable")[0] == 200

    with backoff_held_open(db, second["attempt"]["id"]):
        db.execute(
            "UPDATE agent_chat.recipients SET stored_at = clock_timestamp() - interval '2 hours' "
            "WHERE message_id = %s AND session_id = %s",
            (m2["id"], binding["session_id"]),
        )
        send(process_api, credentials, "operator reset", kind="reply", reply_to=sibling["id"])
        assert (offered(process_api, token), gauge(process_api)) == ([m1["id"]], 1)
        assert 7200 <= gauge(process_api, "agent_chat_delivery_oldest_pending_seconds") < 7260
        refusal(claim(process_api, token, [m1["id"], m2["id"]]), 409, "DELIVERY_BACKOFF")
        refusal(claim(process_api, token, [m2["id"]]), 409, "DELIVERY_BATCH_CONFLICT")
        status, third = claim(process_api, token, [m1["id"]])
        assert status == 200 and third["attempt"]["ordinal"] == 3


def test_self_recipient_rows_are_excluded_from_pending_and_claim(process_api, credentials, target, send, db):
    token, binding = target
    answered = question(process_api, credentials, send, binding)
    op_msg = question(process_api, credentials, send, binding)
    self_reply = send(process_api, credentials, "self reply", token, kind="reply", reply_to=answered["id"])
    db.execute(
        """INSERT INTO agent_chat.recipients(message_id, session_id, stored_at)
           VALUES (%s, %s, clock_timestamp() - interval '2 hours')
           ON CONFLICT (message_id, session_id) DO UPDATE
           SET stored_at = clock_timestamp() - interval '2 hours'""",
        (self_reply["id"], binding["session_id"]),
    )
    assert offered(process_api, token) == [op_msg["id"]]
    assert gauge(process_api) == 1
    assert gauge(process_api, "agent_chat_delivery_oldest_pending_seconds") < 7200
    refusal(claim(process_api, token, [self_reply["id"]]), 409, "DELIVERY_INELIGIBLE")


def test_eligible_recipients_and_claim_exclude_self_without_dropping_operator_messages(monkeypatch):
    import inspect

    from agent_chat.api import create_app

    assert "m.sender_session_id IS DISTINCT FROM r.session_id" in deliveries._ELIGIBLE_RECIPIENTS
    assert "m.sender_session_id <> r.session_id" not in deliveries._ELIGIBLE_RECIPIENTS
    metrics_sql = inspect.getsource(create_app)
    assert "AND m.sender_session_id IS DISTINCT FROM r.session_id" in metrics_sql
    assert "m.sender_session_id <> r.session_id" not in metrics_sql
    actor = models.Actor(uuid4(), uuid4(), uuid4())
    fake_db = SimpleNamespace(execute=lambda _sql, _params=None: SimpleNamespace(fetchone=lambda: None))
    monkeypatch.setattr(deliveries, "_blocked", lambda _db, _actor: False)
    base_row = {
        "thread_id": uuid4(),
        "delivery_batch_id": None,
        "kind": "reply",
        "position": 1,
        "too_old": False,
        "handed_at": None,
        "acknowledged_at": None,
        "replying_message_id": None,
        "uncertainty_reason": None,
    }
    self_msg_id = uuid4()
    with pytest.raises(models.ChatError, match="^DELIVERY_INELIGIBLE$"):
        deliveries._claim(
            fake_db,
            actor,
            uuid4(),
            deliveries.DeliveryClaim(messages=(self_msg_id,)),
            [{**base_row, "id": self_msg_id, "sender_session_id": actor.session_id}],
        )
    monkeypatch.setattr(
        deliveries, "consultations", lambda _db, ids: {tid: {"direct": False, "open": False} for tid in ids}
    )
    op_msg_id = uuid4()
    with pytest.raises(models.ChatError, match="^CONSULTATION_LIMIT$"):
        deliveries._claim(
            fake_db,
            actor,
            uuid4(),
            deliveries.DeliveryClaim(messages=(op_msg_id,)),
            [{**base_row, "id": op_msg_id, "sender_session_id": None}],
        )


def test_self_recipient_rows_are_excluded_from_status_expiry_and_retention_deferral(
    process_api, credentials, target, send, db
):
    token, binding = target
    answered = question(process_api, credentials, send, binding)
    op_msg = question(process_api, credentials, send, binding)
    self_reply = send(process_api, credentials, "self reply", token, kind="reply", reply_to=answered["id"])
    db.execute(
        """INSERT INTO agent_chat.recipients(message_id, session_id)
           VALUES (%s, %s) ON CONFLICT (message_id, session_id) DO NOTHING""",
        (self_reply["id"], binding["session_id"]),
    )
    self_q = send(
        process_api, credentials, "self question", token, kind="question", recipients=[binding["session_id"]]
    )
    assert offered(process_api, token) == [op_msg["id"]]
    status_body = process_api.request("GET", "/v1/instance/status", token=token)[1]
    assert status_body["pending"] == 1
    assert status_body["uncertain"] == 0

    for msg_id in (self_reply["id"], self_q["id"]):
        age_recipient(db, msg_id, "25 hours")
    with db.transaction():
        events.lock(db)
        assert expire_undelivered(db) == 0
    for msg_id in (self_reply["id"], self_q["id"]):
        row = db.execute(
            "SELECT uncertainty_reason FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
            (msg_id, binding["session_id"]),
        ).fetchone()
        assert row["uncertainty_reason"] is None
        receipt_count = db.execute(
            "SELECT count(*) AS n FROM agent_chat.events WHERE kind = 'receipt' AND message_id = %s",
            (msg_id,),
        ).fetchone()["n"]
        assert receipt_count == 0
    status_body = process_api.request("GET", "/v1/instance/status", token=token)[1]
    assert status_body["uncertain"] == 0

    # Pre-existing settled self-recipient rows stay excluded from status and gauge, while operator rows still settle.
    db.execute(
        "UPDATE agent_chat.recipients SET uncertainty_reason = 'expired_undelivered' "
        "WHERE message_id = %s AND session_id = %s",
        (self_q["id"], binding["session_id"]),
    )
    assert process_api.request("GET", "/v1/instance/status", token=token)[1]["uncertain"] == 0
    assert gauge(process_api, "agent_chat_delivery_uncertain") == 0
    age_recipient(db, op_msg["id"], "25 hours")
    with db.transaction():
        events.lock(db)
        assert expire_undelivered(db) == 1
    assert process_api.request("GET", "/v1/instance/status", token=token)[1]["uncertain"] == 1
    assert gauge(process_api, "agent_chat_delivery_uncertain") == 1

    # Retention membership deferral ignores undelivered self-recipient rows but keeps operator-addressed rooms.
    self_room, op_room = uuid4(), uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, %s, 'Self')", (self_room, "self-" + self_room.hex[:8]))
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, %s, 'Op')", (op_room, "op-" + op_room.hex[:8]))
    self_actor = seed_actor(db, self_room)
    op_actor = seed_actor(db, op_room)
    op_sender = seed_actor(db, op_room, operator=True)
    for room, actor, sender_principal, sender_session in (
        (self_room, self_actor, self_actor.principal_id, self_actor.session_id),
        (op_room, op_actor, op_sender.principal_id, None),
    ):
        db.execute(
            "UPDATE agent_chat.instances SET ended_at = clock_timestamp() - interval '169 hours', "
            "heartbeat_at = clock_timestamp() - interval '169 hours' WHERE session_id = %s",
            (actor.session_id,),
        )
        msg_id, thread_id = uuid4(), uuid4()
        with db.transaction():
            db.execute("INSERT INTO agent_chat.threads(id, room_id, root_message_id) VALUES (%s, %s, %s)",
                       (thread_id, room, msg_id))
            db.execute(
                "INSERT INTO agent_chat.messages(id, room_id, thread_id, sender_principal_id, sender_session_id, "
                "kind, body) VALUES (%s, %s, %s, %s, %s, 'question', 'deferral check')",
                (msg_id, room, thread_id, sender_principal, sender_session),
            )
            db.execute("INSERT INTO agent_chat.recipients(message_id, session_id) VALUES (%s, %s)",
                       (msg_id, actor.session_id))
    prune(db)
    remaining = {
        (row["room_id"], row["session_id"])
        for row in db.execute(
            "SELECT room_id, session_id FROM agent_chat.memberships WHERE room_id = ANY(%s::uuid[])",
            ([self_room, op_room],),
        ).fetchall()
    }
    assert remaining == {(op_room, op_actor.session_id)}


def test_status_expiry_retention_and_uncertain_gauge_exclude_self_without_dropping_operator():
    import inspect

    from agent_chat.api import create_app

    for fn in (sessions.status, deliveries.expire_undelivered):
        sql = inspect.getsource(fn)
        assert "m.sender_session_id IS DISTINCT FROM r.session_id" in sql
        assert "sender_session_id <>" not in sql
        assert "sender_session_id !=" not in sql
    retention_sql = inspect.getsource(prune)
    assert "msg.sender_session_id IS DISTINCT FROM r.session_id" in retention_sql
    assert "sender_session_id <>" not in retention_sql
    assert "sender_session_id !=" not in retention_sql
    api_sql = inspect.getsource(create_app)
    assert api_sql.count("m.sender_session_id IS DISTINCT FROM r.session_id") >= 2
    assert "sender_session_id <>" not in api_sql
    assert "sender_session_id !=" not in api_sql
