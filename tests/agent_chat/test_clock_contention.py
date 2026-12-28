"""Lock and event_clock contention guards for clockless reads and shared instance locks (#176)."""

from __future__ import annotations

import secrets
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import pytest

from agent_chat import browser, deliveries, feed, receipts, roles, rooms, sessions, state
from agent_chat.auth import authenticate, authenticate_producer
from agent_chat.models import (
    DIRECT_WAKE_LIMIT,
    LEASE_SECONDS,
    WAKE_LIMIT,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
    Heartbeat,
    Publication,
    Registration,
    StateEntry,
    StateUpsert,
)
from agent_chat.publication import publish
from agent_chat.retention import prune
from agent_chat.storage import connect

ROOT = Path(__file__).resolve().parents[2]
SETTLE_BOUND = 2.0


def _ready(db, actor) -> None:
    sessions.heartbeat(db, actor, Heartbeat(native_state="idle", stopped=False, plan_mode=False))


def _send(db, sender, room, kind="question", recipients=()):
    return publish(db, sender, room, uuid4(), Publication(kind=kind, body="synthetic", recipients=recipients))


def _other_instance_attempt(db, room, operator, actor_factory):
    other = actor_factory(room)
    _ready(db, other)
    question = _send(db, operator, room, "question", (other.session_id,))["id"]
    grant = deliveries.claim(db, other, uuid4(), DeliveryClaim(messages=(question,)))
    assert grant["dispatch"] is True
    return other, grant["attempt"]["id"]


def _settle_in_thread(pool, database, other, attempt):
    def settle():
        with connect(database) as connection:
            return deliveries.result(connection, other, attempt, DeliveryResult(outcome="handed"))

    return pool.submit(settle)


def _assert_settled_within_bound(db, settling, attempt):
    done, _ = wait({settling}, timeout=SETTLE_BOUND)
    assert done, "the settle of another instance waited behind a stalled transaction"
    assert settling.result()["outcome"] == "handed"
    recorded = db.execute("SELECT outcome FROM agent_chat.delivery_attempts WHERE id = %s", (attempt,)).fetchone()
    assert recorded == {"outcome": "handed"}


def test_no_transaction_timeout_setting_used():
    """PostgreSQL 16 compatibility guard (#176): core code must not depend on `transaction_timeout`."""
    source_root = ROOT / "agent_chat"
    for path in (*source_root.rglob("*.py"), *source_root.rglob("*.sql")):
        assert "transaction_timeout" not in path.read_text(encoding="utf-8"), str(path)


@pytest.mark.parametrize("operation", ["pending", "status", "history", "events"])
def test_stalled_reads_do_not_delay_other_instance_settle(
    db, database, actors, actor_factory, lock_wait, operation
):
    """None of `pending`, `status`, `history` or `events` holds `event_clock`, so a stall never delays writers."""
    room, sender, _target, operator = actors
    _ready(db, sender)
    if operation == "pending":
        _send(db, operator, room, "question", (sender.session_id,))
    other, attempt = _other_instance_attempt(db, room, operator, actor_factory)

    def run_read():
        with connect(database) as reader:
            if operation == "pending":
                return deliveries.pending(reader, sender)
            if operation == "status":
                return sessions.status(reader, sender, delivery_enabled=True)
            if operation == "history":
                return feed.history(reader, sender, room)
            return feed.events(reader, sender, 0)

    hold_table = "agent_chat.principal_rooms" if operation in ("pending", "history") else "agent_chat.memberships"
    hold_sql = (
        "SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s FOR UPDATE"
        if operation in ("pending", "history")
        else "SELECT 1 FROM agent_chat.memberships WHERE session_id = %s FOR UPDATE"
    )
    hold_params = (sender.principal_id, room) if operation in ("pending", "history") else (sender.session_id,)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            db.execute(hold_sql, hold_params)
            reading = pool.submit(run_read)
            lock_wait(hold_table, timeout=5)
            _assert_settled_within_bound(db, _settle_in_thread(pool, database, other, attempt), attempt)
            assert not reading.done()
        result = reading.result(timeout=5)
    assert isinstance(result, dict)


def test_concurrent_reads_of_same_instance_do_not_block_each_other(
    db, database, actors, lock_wait, monkeypatch
):
    """Read-only instance operations take `instances FOR SHARE`, while writes still wait for open reads."""
    _room, sender, _target, _operator = actors
    _ready(db, sender)
    entered, release = Event(), Event()
    real_visible = sessions.visible

    def paused_visible(connection, actor, **kwargs):
        if actor.instance_id == sender.instance_id:
            entered.set()
            assert release.wait(timeout=10), "test never released paused_visible"
        return real_visible(connection, actor, **kwargs)

    monkeypatch.setattr(sessions, "visible", paused_visible)

    def run_status():
        with connect(database) as reader:
            return sessions.status(reader, sender, delivery_enabled=True)

    def end_instance():
        with connect(database) as writer:
            return writer.execute(
                "UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %s",
                (sender.instance_id,),
            ).rowcount

    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            reading = pool.submit(run_status)
            assert entered.wait(timeout=5), "status never reached visible()"
            started = time.monotonic()
            with connect(database) as probe:
                pending_result = deliveries.pending(probe, sender)
            assert pending_result["messages"] == []
            assert time.monotonic() - started < SETTLE_BOUND

            ending = pool.submit(end_instance)
            lock_wait("UPDATE agent_chat.instances", timeout=5)
            assert not ending.done(), "instance end overtook an open read holding FOR SHARE"
        finally:
            release.set()
        assert reading.result(timeout=5)["instance_id"] == sender.instance_id
        assert ending.result(timeout=5) == 1


def _cookie_actor(db, make_viewer, room):
    return browser.authenticate_cookie(db, browser.login(db, make_viewer(room).token).token)


def test_concurrent_reads_of_one_cookie_do_not_block_each_other(db, database, actors, make_viewer):
    actor = _cookie_actor(db, make_viewer, actors[0])

    def read():
        with connect(database) as reader:
            return rooms.visible(reader, actor, read=True)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            rooms.visible(db, actor, read=True)
            done, _ = wait({reading := pool.submit(read)}, timeout=SETTLE_BOUND)
            assert done, "a read of the same cookie waited behind an open read"
        assert reading.result()


def test_logout_waits_for_an_open_read_and_refuses_the_next(db, database, actors, make_viewer, lock_wait):
    actor = _cookie_actor(db, make_viewer, actors[0])

    def log_out():
        with connect(database) as writer:
            browser.logout(writer, actor)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            rooms.visible(db, actor, read=True)
            leaving = pool.submit(log_out)
            lock_wait("agent_chat.browser_sessions", timeout=5)
            assert not leaving.done()
        leaving.result(timeout=5)
    with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
        rooms.visible(db, actor, read=True)


def test_concurrent_logouts_of_one_cookie_do_not_deadlock(db, database, actors, make_viewer, lock_wait):
    actor = _cookie_actor(db, make_viewer, actors[0])

    def log_out():
        with connect(database) as writer:
            try:
                browser.logout(writer, actor)
            except ChatError as error:
                return error.code
            return "logged_out"

    with ThreadPoolExecutor(max_workers=2) as pool:
        # The open read holds both logouts at the row, so that they always overlap.
        with db.transaction():
            rooms.visible(db, actor, read=True)
            leaving = [pool.submit(log_out) for _ in range(2)]
            lock_wait("agent_chat.browser_sessions", count=2, timeout=5)
        assert sorted(item.result(timeout=5) for item in leaving) == ["UNAUTHENTICATED", "logged_out"]


def test_pending_handles_concurrent_revocation_and_prune_cleanly(
    db, database, actors, actor_factory, lock_wait, monkeypatch
):
    """Without `event_clock`, `pending` drops candidates removed by concurrent revocation or prune cleanly."""
    room, sender, _target, operator = actors
    _ready(db, sender)
    _send(db, operator, room, "question", (sender.session_id,))

    # 1. Room grant revoked while `pending` waits on `principal_rooms`.
    def run_pending(actor):
        with connect(database) as reader:
            return deliveries.pending(reader, actor)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute(
                "SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s FOR UPDATE",
                (sender.principal_id, room),
            )
            polling = pool.submit(run_pending, sender)
            lock_wait("agent_chat.principal_rooms", timeout=5)
            db.execute(
                "DELETE FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s",
                (sender.principal_id, room),
            )
        assert polling.result(timeout=5)["messages"] == []

    # 2. Message expires and `prune()` redacts it (deleting its recipient row) right before `_require_retained`.
    second = actor_factory(room)
    _ready(db, second)
    msg_redacted = _send(db, operator, room, "question", (second.session_id,))["id"]
    real_require_retained = deliveries._require_retained

    def prune_then_check(connection, ids):
        with connect(database) as pruner:
            pruner.execute(
                "UPDATE agent_chat.messages SET expires_at = clock_timestamp() - interval '1 hour' WHERE id = %s",
                (msg_redacted,),
            )
            assert prune(pruner)["redacted"] == 1
        return real_require_retained(connection, ids)

    monkeypatch.setattr(deliveries, "_require_retained", prune_then_check)
    assert deliveries.pending(db, second)["messages"] == []
    monkeypatch.setattr(deliveries, "_require_retained", real_require_retained)

    # 3. Recipient row disappears between `_require_retained` and `_recipient_state` (must not raise KeyError).
    third = actor_factory(room)
    _ready(db, third)
    msg_vanished = _send(db, operator, room, "question", (third.session_id,))["id"]

    def delete_recipient_after_check(connection, ids):
        real_require_retained(connection, ids)
        with connect(database) as remover:
            remover.execute(
                "DELETE FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
                (msg_vanished, third.session_id),
            )

    monkeypatch.setattr(deliveries, "_require_retained", delete_recipient_after_check)
    assert deliveries.pending(db, third)["messages"] == []


def test_prune_skips_locked_membership_and_expired_browser_session_without_blocking_settle(
    db, database, actors, actor_factory
):
    """Prune skips memberships and expired browser sessions momentarily locked by clockless reads."""
    room, sender, _target, operator = actors
    db.execute(
        "UPDATE agent_chat.instances SET ended_at = clock_timestamp() - interval '169 hours', "
        "heartbeat_at = clock_timestamp() - interval '169 hours' WHERE id = %s",
        (sender.instance_id,),
    )
    expired_hash = sha256(secrets.token_bytes(32)).hexdigest()
    db.execute(
        "INSERT INTO agent_chat.browser_sessions(token_hash, principal_id, created_at, expires_at) "
        "VALUES (%s, %s, clock_timestamp() - interval '9 hours', clock_timestamp() - interval '1 hour')",
        (expired_hash, operator.principal_id),
    )
    other, attempt = _other_instance_attempt(db, room, operator, actor_factory)

    def run_prune():
        with connect(database) as pruner:
            return prune(pruner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            db.execute(
                "SELECT 1 FROM agent_chat.memberships WHERE room_id = %s AND session_id = %s FOR SHARE",
                (room, sender.session_id),
            )
            db.execute(
                "SELECT 1 FROM agent_chat.browser_sessions WHERE token_hash = %s FOR UPDATE",
                (expired_hash,),
            )
            pruning = pool.submit(run_prune)
            done, _ = wait({pruning}, timeout=SETTLE_BOUND)
            assert done, "prune waited on a locked membership or expired browser session"
            first = pruning.result()
            assert (first["memberships"], first["browser_sessions"]) == (0, 0)
            _assert_settled_within_bound(db, _settle_in_thread(pool, database, other, attempt), attempt)

    second = prune(db)
    assert (second["memberships"], second["browser_sessions"]) == (1, 1)


def test_heartbeat_title_update_does_not_block_prune_event_insert(db, database, actors, lock_wait):
    """`heartbeat` locks `sessions FOR NO KEY UPDATE`, so `events` FK `KEY SHARE` inserts never wait on it."""
    room, sender, _target, operator = actors
    _ready(db, sender)
    msg = _send(db, operator, room, "question", (sender.session_id,))["id"]
    grant = deliveries.claim(db, sender, uuid4(), DeliveryClaim(messages=(msg,)))
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '2 minutes', "
        "expires_at = clock_timestamp() - interval '1 minute' WHERE id = %s",
        (grant["attempt"]["id"],),
    )

    def run_heartbeat():
        with connect(database) as writer:
            return sessions.heartbeat(
                writer,
                sender,
                Heartbeat(native_state="idle", stopped=False, plan_mode=False, title="updated-title"),
            )

    def run_prune():
        with connect(database) as pruner:
            return prune(pruner)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            db.execute("SELECT id FROM agent_chat.instances WHERE id = %s FOR UPDATE", (sender.instance_id,))
            beating = pool.submit(run_heartbeat)
            # Heartbeat now holds `sessions FOR NO KEY UPDATE` while waiting on `instances`.
            lock_wait("agent_chat.instances", timeout=5)
            pruning = pool.submit(run_prune)
            done, _ = wait({pruning}, timeout=SETTLE_BOUND)
            assert done, "prune event insert blocked on heartbeat's session lock"
            assert pruning.result()["reservations"] == 1
        assert beating.result(timeout=5)["instance_id"] == sender.instance_id


def test_history_and_events_snapshot_handles_empty_clock_and_cursor_bounds(db, actors, make_producer):
    """Single-statement MVCC snapshots preserve control/state events, cursor errors, and SCHEMA_MISMATCH."""
    room, sender, _target, operator = actors
    _ready(db, sender)
    _send(db, operator, room, "message")
    sessions.mute(db, operator, sender.session_id, True)
    producer = make_producer()
    producer_actor = authenticate_producer(db, producer.token)
    state.upsert(
        db,
        producer_actor,
        room,
        StateUpsert(entries=(StateEntry(state_key="validation-lease:node-a:c1", value={"ok": True}, ttl_seconds=60),)),
    )

    history_page = feed.history(db, operator, room)
    assert len(history_page["messages"]) == 1
    assert "clock_position" not in history_page["messages"][0]
    assert "clock_retained_floor" not in history_page["messages"][0]

    stream_page = feed.events(db, operator, 0)
    assert [item["event"] for item in stream_page["events"]] == ["message", "control", "state"]
    for item in stream_page["events"]:
        assert "clock_position" not in item["data"]
        assert "clock_retained_floor" not in item["data"]

    with pytest.raises(ChatError, match="^INVALID_CURSOR$"):
        feed.history(db, operator, room, after=1 << 63)
    with pytest.raises(ChatError, match="^CURSOR_EXPIRED$"):
        feed.history(db, operator, room, after=-(1 << 63) - 1)
    with pytest.raises(ChatError, match="^INVALID_CURSOR$"):
        feed.history(db, operator, room, before=1 << 63)
    with pytest.raises(ChatError, match="^INVALID_CURSOR$"):
        feed.events(db, operator, 1 << 63)
    with pytest.raises(ChatError, match="^CURSOR_EXPIRED$"):
        feed.events(db, operator, -(1 << 63) - 1)

    db.execute("DELETE FROM agent_chat.event_clock")
    with pytest.raises(ChatError, match="^SCHEMA_MISMATCH$"):
        feed.history(db, operator, room)
    with pytest.raises(ChatError, match="^SCHEMA_MISMATCH$"):
        feed.events(db, operator, 0)


def test_history_and_events_fetch_receipts_in_same_statement_snapshot(db, actors, monkeypatch):
    """History and SSE project receipts inside their single-statement MVCC CTE with exact Python types."""
    room, sender, target, _operator = actors
    _ready(db, sender)
    _ready(db, target)
    question = _send(db, sender, room, "question", (target.session_id,))["id"]
    grant = deliveries.claim(db, target, uuid4(), DeliveryClaim(messages=(question,)))
    deliveries.result(db, target, grant["attempt"]["id"], DeliveryResult(outcome="handed"))
    receipts.acknowledge(db, target, question)
    reply = publish(
        db,
        target,
        room,
        uuid4(),
        Publication(kind="reply", body="answered", reply_to=question),
    )["id"]

    expected = receipts.snapshots(db, [question])[question]
    assert len(expected) == 1
    assert expected[0]["replying_message_id"] == reply

    def forbid_second_query(*_args, **_kwargs):
        raise AssertionError("receipts.snapshots must not run as a second query from feed reads")

    monkeypatch.setattr(receipts, "snapshots", forbid_second_query)

    history_page = feed.history(db, sender, room)
    assert [msg["id"] for msg in history_page["messages"]] == [question, reply]
    question_receipts = history_page["messages"][0]["receipts"]
    assert question_receipts == expected
    receipt = question_receipts[0]
    assert isinstance(receipt["message_id"], UUID)
    assert isinstance(receipt["session_id"], UUID)
    assert isinstance(receipt["replying_message_id"], UUID)
    assert isinstance(receipt["stored_at"], datetime)
    assert isinstance(receipt["handed_at"], datetime)
    assert isinstance(receipt["acknowledged_at"], datetime)
    assert "receipt_message_id" not in history_page["messages"][0]

    stream_page = feed.events(db, sender, 0)
    message_event = next(
        item for item in stream_page["events"] if item["event"] == "message" and item["data"]["message_id"] == question
    )
    assert message_event["data"]["message"]["receipts"] == expected
    assert "receipt_message_id" not in message_event["data"]["message"]
    receipt_events = [
        item for item in stream_page["events"] if item["event"] == "receipt" and item["data"]["message_id"] == question
    ]
    assert receipt_events and receipt_events[-1]["data"]["receipt"] == expected[0]


#: Seconds until an armed expiry. A runner that stalls can use up the short one before the call gets past
#: authentication, so the call never reaches the point under test; it is then repeated with the long one.
EXPIRY_SECONDS = (0.2, 3)


def _wait_until(database: str, query: str, params: tuple, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    with connect(database) as probe:
        while time.monotonic() < deadline:
            row = probe.execute(query, params).fetchone()
            if row is not None and row["expired"]:
                return
            time.sleep(0.01)
    raise AssertionError("timed out waiting for credential expiry")


def test_expired_credential_after_auth_cannot_read_newly_published_content(
    db, database, actors, make_viewer, monkeypatch
):
    """Time-based expiry between authorization and payload snapshot discards post-expiry writes."""
    room, sender, _target, operator = actors
    _ready(db, sender)
    viewer = make_viewer(room)
    login_session = browser.login(db, viewer.token)
    viewer_actor = browser.authenticate_cookie(db, login_session.token)
    assert viewer_actor.browser_session_hash is not None

    def arm_cookie_expiry(seconds: float) -> None:
        db.execute(
            "UPDATE agent_chat.browser_sessions SET expires_at = clock_timestamp() + make_interval(secs => %s) "
            "WHERE token_hash = %s",
            (seconds, viewer_actor.browser_session_hash),
        )

    def expire_cookie_and_publish() -> None:
        _wait_until(
            database,
            "SELECT expires_at <= clock_timestamp() AS expired FROM agent_chat.browser_sessions WHERE token_hash = %s",
            (viewer_actor.browser_session_hash,),
        )
        with connect(database) as writer:
            _send(writer, operator, room, "message")

    def assert_fenced(target, attr, call, arm, expire_and_publish, code):
        real = getattr(target, attr)
        fired = []

        def hook(*args, **kwargs):
            result = real(*args, **kwargs)
            fired.append(True)
            expire_and_publish()
            return result

        for seconds in EXPIRY_SECONDS:
            arm(seconds)
            with monkeypatch.context() as patch:
                patch.setattr(target, attr, hook)
                with pytest.raises(ChatError, match=f"^{code}$"):
                    call()
            if fired:
                return
        raise AssertionError(f"{target.__name__}.{attr} was never reached")

    def assert_fenced_after_query(fragment, call, arm, expire_and_publish, code):
        conn_cls = type(db)
        real_execute = conn_cls.execute
        fired = []

        def execute_hook(conn, query, *args, **kwargs):
            result = real_execute(conn, query, *args, **kwargs)
            if not fired and conn is db and isinstance(query, str) and fragment in query:
                fired.append(True)
                expire_and_publish()
            return result

        for seconds in EXPIRY_SECONDS:
            arm(seconds)
            with monkeypatch.context() as patch:
                patch.setattr(conn_cls, "execute", execute_hook)
                with pytest.raises(ChatError, match=f"^{code}$"):
                    call()
            if fired:
                return
        raise AssertionError(f"{fragment!r} was never executed")

    for target_mod, attr, call in (
        (feed, "authorize_room", lambda: feed.history(db, viewer_actor, room)),
        (feed, "authorize_room", lambda: feed.attention(db, viewer_actor, room)),
        (feed, "visible", lambda: feed.events(db, viewer_actor, 0)),
        (roles, "current_all", lambda: rooms.participants(db, viewer_actor, room)),
    ):
        assert_fenced(target_mod, attr, call, arm_cookie_expiry, expire_cookie_and_publish, "UNAUTHENTICATED")
    assert_fenced_after_query(
        "FROM agent_chat.room_state",
        lambda: state.read(db, viewer_actor, room),
        arm_cookie_expiry,
        expire_cookie_and_publish,
        "UNAUTHENTICATED",
    )

    def arm_lease_expiry(seconds: float) -> None:
        db.execute(
            "UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - make_interval(secs => %s) "
            "WHERE id = %s",
            (LEASE_SECONDS - seconds, sender.instance_id),
        )

    def expire_lease_and_publish() -> None:
        _wait_until(
            database,
            "SELECT heartbeat_at <= clock_timestamp() - make_interval(secs => %s) AS expired "
            "FROM agent_chat.instances WHERE id = %s",
            (LEASE_SECONDS, sender.instance_id),
        )
        with connect(database) as writer:
            _send(writer, operator, room, "question", (sender.session_id,))

    # A pending question makes `pending` reach its target check, which precedes its final lease fence.
    _send(db, operator, room, "question", (sender.session_id,))
    for target_mod, attr, call in (
        (feed, "authorize_room", lambda: feed.history(db, sender, room)),
        (feed, "authorize_room", lambda: feed.attention(db, sender, room)),
        (feed, "visible", lambda: feed.events(db, sender, 0)),
        (sessions, "visible", lambda: sessions.status(db, sender, delivery_enabled=True)),
        (deliveries, "_recipient_state", lambda: deliveries.pending(db, sender)),
        (roles, "current_all", lambda: rooms.participants(db, sender, room)),
    ):
        assert_fenced(target_mod, attr, call, arm_lease_expiry, expire_lease_and_publish, "STALE_INSTANCE")
    for fragment, call in (
        ("FROM agent_chat.room_state", lambda: state.read(db, sender, room)),
        ("FROM agent_chat.sender_receipts", lambda: receipts.sender_feed(db, sender, with_muted=False)),
        ("SELECT muted FROM agent_chat.sessions", lambda: receipts.sender_feed(db, sender, with_muted=True)),
    ):
        assert_fenced_after_query(fragment, call, arm_lease_expiry, expire_lease_and_publish, "STALE_INSTANCE")

    # Blocked/out-of-budget `pending` also rechecks the lease before returning empty.
    sessions.mute(db, operator, sender.session_id, True)
    try:
        assert_fenced(
            deliveries, "_blocked", lambda: deliveries.pending(db, sender),
            arm_lease_expiry, expire_lease_and_publish, "STALE_INSTANCE",
        )
    finally:
        sessions.mute(db, operator, sender.session_id, False)

    exhaust_batch = uuid4()
    exhaust_message = uuid4()
    db.execute(
        "INSERT INTO agent_chat.delivery_batches(id, session_id, message_ids) VALUES (%s, %s, ARRAY[%s::uuid])",
        (exhaust_batch, sender.session_id, exhaust_message),
    )
    for ordinal in range(1, WAKE_LIMIT + DIRECT_WAKE_LIMIT + 1):
        allowance = "other" if ordinal <= WAKE_LIMIT else "direct"
        db.execute(
            "INSERT INTO agent_chat.delivery_attempts("
            "id, batch_id, session_id, instance_id, request_key, ordinal, "
            "admitted_at, expires_at, outcome, reason, completed_at, allowance, message_ids) "
            "VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp(), clock_timestamp() + interval '30 seconds', "
            "'deferred', 'busy', clock_timestamp(), %s, ARRAY[%s::uuid])",
            (
                uuid4(), exhaust_batch, sender.session_id, sender.instance_id,
                uuid4(), ordinal, allowance, exhaust_message,
            ),
        )
    spend = deliveries.budget(db, sender.session_id)
    assert spend["remaining"] == 0 and spend["direct"]["remaining"] == 0
    real_blocked = deliveries._blocked
    blocked_values = []

    def unblocked(*args, **kwargs):
        blocked_values.append(real_blocked(*args, **kwargs))
        return blocked_values[-1]

    with monkeypatch.context() as patch:
        patch.setattr(deliveries, "_blocked", unblocked)
        assert_fenced(
            deliveries, "_blocked", lambda: deliveries.pending(db, sender),
            arm_lease_expiry, expire_lease_and_publish, "STALE_INSTANCE",
        )
    assert blocked_values == [False]


def test_sse_batch_reports_consistent_receipt_state_for_same_message(db, actors):
    """One SSE batch reuses a single materialized receipt projection per message against one `instant` cutoff."""
    assert "instant AS MATERIALIZED" in feed._EVENTS
    assert "receipt_map AS MATERIALIZED" in feed._EVENTS
    assert "instant AS MATERIALIZED" in feed._OLDEST_FIRST
    assert "receipt_map AS MATERIALIZED" in feed._OLDEST_FIRST

    room, sender, target, _operator = actors
    _ready(db, sender)
    _ready(db, target)
    question = _send(db, sender, room, "question", (target.session_id,))["id"]
    grant = deliveries.claim(db, target, uuid4(), DeliveryClaim(messages=(question,)))

    def assert_frames_agree(expected_outcome: str, expected_reason: str | None) -> None:
        batch = feed.events(db, sender, 0)["events"]
        msg_frame = next(
            item for item in batch if item["event"] == "message" and item["data"]["message_id"] == question
        )
        rcpt_frame = next(
            item for item in batch if item["event"] == "receipt" and item["data"]["message_id"] == question
        )
        (msg_receipt,) = msg_frame["data"]["message"]["receipts"]
        assert msg_receipt == rcpt_frame["data"]["receipt"]
        assert msg_receipt["delivery"]["outcome"] == expected_outcome
        assert msg_receipt["delivery"]["reason"] == expected_reason

    assert_frames_agree("claimed", None)
    db.execute(
        "UPDATE agent_chat.delivery_attempts SET admitted_at = clock_timestamp() - interval '2 minutes', "
        "expires_at = clock_timestamp() - interval '1 second' WHERE id = %s",
        (grant["attempt"]["id"],),
    )
    assert_frames_agree("uncertain", "claim_expired")


def test_rotated_operator_and_agent_tokens_in_flight_are_refused(db, database, actors, lock_wait):
    """Rotating an operator or agent credential refuses in-flight calls that still carry the old digest."""
    room, _sender, _target, operator = actors
    rotated_op = secrets.token_hex(32)
    rotated_op_hash = sha256(rotated_op.encode()).hexdigest()

    def publish_as_stale_operator():
        with connect(database) as writer:
            return publish(writer, operator, room, uuid4(), Publication(kind="message", body="stale-op"))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.principals WHERE id = %s FOR UPDATE", (operator.principal_id,))
            writing = pool.submit(publish_as_stale_operator)
            lock_wait("agent_chat.principals", timeout=5)
            db.execute(
                "UPDATE agent_chat.principals SET credential_hash = %s WHERE id = %s",
                (rotated_op_hash, operator.principal_id),
            )
        with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
            writing.result(timeout=5)
    assert db.execute("SELECT 1 FROM agent_chat.messages WHERE body = 'stale-op'").fetchone() is None
    assert publish(db, authenticate(db, rotated_op), room, uuid4(), Publication(kind="message", body="fresh-op"))

    agent_principal = uuid4()
    old_agent, rotated_agent = secrets.token_hex(32), secrets.token_hex(32)
    db.execute(
        "INSERT INTO agent_chat.principals(id, kind, credential_hash, host, harness) "
        "VALUES (%s, 'agent', %s, 'synthetic-host', 'pi')",
        (agent_principal, sha256(old_agent.encode()).hexdigest()),
    )
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (agent_principal, room))
    old_reg = authenticate(db, old_agent, registration=True)
    request = Registration(
        native_session_id="rot-agent", boot_id=uuid4(), instance_token_hash=secrets.token_hex(32)
    )

    def register_as_stale_agent():
        with connect(database) as writer:
            return sessions.register(writer, old_reg, request)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM agent_chat.principals WHERE id = %s FOR UPDATE", (agent_principal,))
            registering = pool.submit(register_as_stale_agent)
            lock_wait("agent_chat.principals", timeout=5)
            db.execute(
                "UPDATE agent_chat.principals SET credential_hash = %s WHERE id = %s",
                (sha256(rotated_agent.encode()).hexdigest(), agent_principal),
            )
        with pytest.raises(ChatError, match="^UNAUTHENTICATED$"):
            registering.result(timeout=5)
    assert db.execute("SELECT 1 FROM agent_chat.sessions WHERE native_session_id = 'rot-agent'").fetchone() is None
    assert sessions.register(db, authenticate(db, rotated_agent, registration=True), request)["session_id"]
