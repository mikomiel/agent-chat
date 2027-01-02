"""Migration 006 and the volume quotas on registration and publication. Refusals are hard and leave no rows."""

import logging
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from agent_chat import models, sessions, storage
from agent_chat.api import create_app
from agent_chat.auth import authenticate
from agent_chat.models import (
    MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    MAX_MESSAGES_PER_SESSION_HOUR,
    MAX_REGISTRATIONS_PER_PRINCIPAL_HOUR,
    Actor,
    ChatError,
    Publication,
    Registration,
)
from agent_chat.publication import publish
from agent_chat.storage import connect, migrate

# The brief's numbers, repeated on purpose: a silent change of a quota must fail here, not pass by following it.
LIVE, HOURLY, MESSAGES = 32, 120, 120


def agent_principal(db) -> Actor:
    room = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
    principal, digest = uuid4(), secrets.token_hex(32)
    db.execute(
        """INSERT INTO agent_chat.principals(id, kind, credential_hash, host, harness)
        VALUES (%s, 'agent', %s, 'h', 'pi')""",
        (principal, digest),
    )
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal, room))
    return Actor(principal, None, None, credential_hash=digest)


def register(db, actor: Actor, native: str | None = None) -> dict:
    return sessions.register(
        db,
        actor,
        Registration(
            native_session_id=native or str(uuid4()), boot_id=uuid4(), instance_token_hash=secrets.token_hex(32)
        ),
    )


def count_instances(db, principal: UUID) -> int:
    return db.execute(
        "SELECT count(*) AS n FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id "
        "WHERE s.principal_id = %s",
        (principal,),
    ).fetchone()["n"]


def test_the_quota_constants_are_the_documented_numbers():
    assert (MAX_LIVE_INSTANCES_PER_PRINCIPAL, MAX_REGISTRATIONS_PER_PRINCIPAL_HOUR, MAX_MESSAGES_PER_SESSION_HOUR) == (
        LIVE,
        HOURLY,
        MESSAGES,
    )


def test_the_api_guide_states_each_limit_with_its_window_and_code():
    guide = (Path(__file__).resolve().parents[2] / "docs" / "api.md").read_text(encoding="utf-8")
    section = guide.split("\n## Limits\n")[1].split("\n## ")[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in section.splitlines() if line[:1] == "|"]
    quota, wake = f"{models.QUOTA_WINDOW_SECONDS} s", f"{models.WAKE_WINDOW_SECONDS} s"
    assert {name: (value, window, code) for name, value, _, window, code, _ in rows[2:]} == {
        "Replies": (str(models.REPLY_LIMIT), "none", "`CONSULTATION_LIMIT`"),
        "Replies, direct thread": (str(models.DIRECT_REPLY_LIMIT), "none", "`CONSULTATION_LIMIT`"),
        "Loop detector, direct thread": (
            str(models.LOOP_REPLIES), f"{models.LOOP_WINDOW_SECONDS} s", "`CONSULTATION_LIMIT`",
        ),
        "Wakes": (str(models.WAKE_LIMIT), wake, "`WAKE_LIMIT`"),
        "Wakes, direct threads": (str(models.DIRECT_WAKE_LIMIT), wake, "`WAKE_LIMIT`"),
        "Wakes of a principal": (str(models.MAX_WAKES_PER_PRINCIPAL_HOUR), wake, "`WAKE_LIMIT`"),
        "Wakes of a principal, direct threads": (
            str(models.MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR), wake, "`WAKE_LIMIT`",
        ),
        "Messages": (str(models.MAX_MESSAGES_PER_SESSION_HOUR), quota, "`PUBLICATION_LIMIT`"),
        "Messages of a principal": (str(models.MAX_MESSAGES_PER_PRINCIPAL_HOUR), quota, "`PUBLICATION_LIMIT`"),
        "Registrations": (str(models.MAX_REGISTRATIONS_PER_PRINCIPAL_HOUR), quota, "`REGISTRATION_LIMIT`"),
        "Live instances": (str(models.MAX_LIVE_INSTANCES_PER_PRINCIPAL), "none", "`INSTANCE_LIMIT`"),
        "Mute and resolve changes": (
            str(models.MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR), quota, "`PUBLICATION_LIMIT`",
        ),
    }
    assert f"more than {models.DELIVERY_MAX_AGE_SECONDS // 3600} hours ago" in " ".join(section.split())


def test_006_upgrades_a_database_at_005_and_indexes_both_count_queries(database, monkeypatch):
    with connect(database) as client:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:5])
            migrate(client)
        actor = agent_principal(client)
        session, instance = uuid4(), uuid4()
        client.execute(
            "INSERT INTO agent_chat.sessions(id, principal_id, native_session_id, label) VALUES (%s, %s, 'n', 'l')",
            (session, actor.principal_id),
        )
        client.execute(
            "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash) VALUES (%s, %s, %s, %s)",
            (instance, session, uuid4(), secrets.token_hex(32)),
        )
        # A principal that already registered the whole hourly cap before the
        # upgrade. 006 stamps these rows with the migration clock, which would
        # count every one against the first rolling hour and refuse the next
        # registration; 009 must move them out of the window.
        client.execute(
            "INSERT INTO agent_chat.sessions(id, principal_id, native_session_id, label) VALUES (%s, %s, 'old', 'l')",
            (uuid4(), actor.principal_id),
        )
        old_row = client.execute(
            "SELECT id FROM agent_chat.sessions WHERE principal_id = %s AND native_session_id = 'old'",
            (actor.principal_id,),
        ).fetchone()
        assert old_row is not None
        old_session = old_row["id"]
        for _ in range(HOURLY):
            client.execute(
                "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, ended_at) "
                "VALUES (%s, %s, %s, %s, clock_timestamp())",
                (uuid4(), old_session, uuid4(), secrets.token_hex(32)),
            )
        migrate(client)
        migrate(client)
        assert client.execute("SELECT created_at IS NOT NULL AS ok FROM agent_chat.instances").fetchone() == {
            "ok": True
        }
        ledger = client.execute("SELECT max(version) AS v FROM agent_chat.schema_migrations").fetchone()
        assert ledger == {"v": len(storage.MIGRATIONS)}
        # The upgrade leaves the principal its hourly headroom instead of
        # refusing it with REGISTRATION_LIMIT for an hour.
        registered = register(client, actor)
        assert registered["instance_id"] is not None
        indexes = {
            row["indexname"]: row["indexdef"]
            for row in client.execute("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'agent_chat'")
        }
        assert "(sender_session_id, created_at)" in indexes["messages_sender_window"]
        assert "(created_at)" in indexes["instances_created"]


def test_010_keeps_genuine_recent_registrations_and_their_quota(database, monkeypatch):
    """the backfill must move only the rows migration 006 stamped.

    A genuine registration made after 006 keeps its real created_at and keeps
    counting against the hourly quota, so exhausting the cap still refuses the
    next registration after the upgrade.
    """
    with connect(database) as client:
        with monkeypatch.context() as patch:
            patch.setattr(storage, "MIGRATIONS", storage.MIGRATIONS[:6])
            migrate(client)
        actor = agent_principal(client)
        session = uuid4()
        client.execute(
            "INSERT INTO agent_chat.sessions(id, principal_id, native_session_id, label) "
            "VALUES (%s, %s, 'n', 'l')",
            (session, actor.principal_id),
        )
        for _ in range(HOURLY):
            client.execute(
                "INSERT INTO agent_chat.instances(id, session_id, boot_id, token_hash, ended_at) "
                "VALUES (%s, %s, %s, %s, clock_timestamp())",
                (uuid4(), session, uuid4(), secrets.token_hex(32)),
            )
        before = {
            row["id"]: row["created_at"]
            for row in client.execute(
                "SELECT id, created_at FROM agent_chat.instances WHERE session_id = %s",
                (session,),
            )
        }
        migrate(client)
        after = {
            row["id"]: row["created_at"]
            for row in client.execute(
                "SELECT id, created_at FROM agent_chat.instances WHERE session_id = %s",
                (session,),
            )
        }
        assert after == before
        with pytest.raises(ChatError, match="^REGISTRATION_LIMIT$"):
            register(client, actor)


def test_live_instance_cap_admits_the_cap_and_refuses_the_next_without_rows(db):
    actor = agent_principal(db)
    other = agent_principal(db)
    for _ in range(LIVE):
        register(db, actor)
    before = count_instances(db, actor.principal_id)
    with pytest.raises(ChatError, match="^INSTANCE_LIMIT$"):
        register(db, actor)
    assert count_instances(db, actor.principal_id) == before == LIVE
    assert (
        db.execute(
            "SELECT count(*) AS n FROM agent_chat.sessions WHERE principal_id = %s", (actor.principal_id,)
        ).fetchone()["n"]
        == LIVE
    )
    register(db, other)  # the cap is per principal


def wait_for_advisory_waiter(db, timeout=2):
    deadline = time.monotonic() + timeout
    while True:
        waiting = db.execute(
            """SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND NOT granted
            AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"""
        ).fetchone()["n"]
        if waiting:
            return
        assert time.monotonic() < deadline, "no registration waited on the per-principal advisory lock"
        time.sleep(0.01)


def test_concurrent_registrations_at_the_cap_admit_exactly_one(database, db, lock_wait):
    actor = agent_principal(db)
    for _ in range(LIVE - 1):
        register(db, actor)

    def contender():
        with connect(database) as client:
            try:
                register(client, actor)
            except ChatError as error:
                return str(error)
            return "registered"

    with ThreadPoolExecutor(max_workers=2) as pool:
        with db.transaction():
            # Registration reads this room grant after it takes the advisory lock, so the first contender holds the
            # lock while it waits here. A second contender can only wait on the advisory lock itself.
            db.execute(
                "SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s FOR UPDATE", (actor.principal_id,)
            )
            first = pool.submit(contender)
            lock_wait("FOR SHARE OF pr")
            second = pool.submit(contender)
            wait_for_advisory_waiter(db)
        outcomes = sorted(call.result(timeout=8) for call in (first, second))
    assert outcomes == ["INSTANCE_LIMIT", "registered"]
    assert count_instances(db, actor.principal_id) == LIVE


def test_live_instance_cap_ignores_ended_and_lapsed_instances(db):
    actor = agent_principal(db)
    for _ in range(LIVE):
        register(db, actor)
    db.execute(
        """UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id IN
        (SELECT i.id FROM agent_chat.instances i ORDER BY i.id LIMIT 1)"""
    )
    register(db, actor)
    with pytest.raises(ChatError, match="^INSTANCE_LIMIT$"):
        register(db, actor)
    # An instance whose heartbeat is older than the lease is not live either.
    db.execute(
        """UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '91 seconds' WHERE id IN
        (SELECT i.id FROM agent_chat.instances i WHERE ended_at IS NULL ORDER BY i.id LIMIT 1)"""
    )
    register(db, actor)


def test_a_replayed_registration_at_the_cap_is_not_refused(db):
    actor = agent_principal(db)
    request = Registration(native_session_id="replayed", boot_id=uuid4(), instance_token_hash=secrets.token_hex(32))
    first = sessions.register(db, actor, request)
    for _ in range(LIVE - 1):
        register(db, actor)
    assert sessions.register(db, actor, request) == first
    with pytest.raises(ChatError, match="^INSTANCE_LIMIT$"):
        register(db, actor)


def test_hourly_registration_cap_counts_ended_instances_and_rolls_over(db):
    actor = agent_principal(db)
    for _ in range(HOURLY):
        register(db, actor)
        db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE ended_at IS NULL")
    with pytest.raises(ChatError, match="^REGISTRATION_LIMIT$"):
        register(db, actor)
    assert count_instances(db, actor.principal_id) == HOURLY
    register(db, agent_principal(db))  # another principal is unaffected
    # One registration ages out of the rolling hour, so exactly one more fits.
    db.execute(
        """UPDATE agent_chat.instances SET created_at = clock_timestamp() - interval '3601 seconds' WHERE id IN
        (SELECT i.id FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
         WHERE s.principal_id = %s ORDER BY i.id LIMIT 1)""",
        (actor.principal_id,),
    )
    register(db, actor)
    db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE ended_at IS NULL")
    with pytest.raises(ChatError, match="^REGISTRATION_LIMIT$"):
        register(db, actor)


def test_registration_refusals_use_429_and_fixed_codes_over_http(http_api, credentials, db):
    actor = authenticate(db, credentials.agent, registration=True)
    for _ in range(LIVE):
        register(db, actor)
    payload = {
        "native_session_id": "over",
        "boot_id": str(uuid4()),
        "instance_token_hash": secrets.token_hex(32),
    }
    status, body = http_api("POST", "/v1/sessions", payload, credentials.agent)
    assert (status, body["error"]["code"]) == (429, "INSTANCE_LIMIT")
    assert "over" not in str(body)
    db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp()")
    for _ in range(HOURLY - LIVE):
        register(db, actor)
        db.execute("UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE ended_at IS NULL")
    status, body = http_api("POST", "/v1/sessions", payload, credentials.agent)
    assert (status, body["error"]["code"]) == (429, "REGISTRATION_LIMIT")


def test_the_configured_live_limit_refuses_and_logs_the_principal(database, credentials, caplog):
    caplog.set_level(logging.WARNING, logger="agent_chat.api")
    app = create_app(database, enabled=True, max_live_instances_per_principal=2)
    with TestClient(app, headers={"Authorization": "Bearer " + credentials.agent}) as client:
        answers = [
            client.post("/v1/sessions", json={
                "native_session_id": f"synthetic-{n}", "boot_id": str(uuid4()),
                "instance_token_hash": secrets.token_hex(32),
            })
            for n in range(3)
        ]
    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert answers[2].json()["error"] == {"code": "INSTANCE_LIMIT", "message": "INSTANCE_LIMIT"}
    assert [record.getMessage() for record in caplog.records if record.name == "agent_chat.api"] == [
        f"code=INSTANCE_LIMIT route=/v1/sessions status=429 exc=ChatError principal={credentials.principal} limit=2"
    ]


def post(db, actor, room, kind="message", key=None):
    return publish(db, actor, room, key or uuid4(), Publication(kind=kind, body=f"synthetic {uuid4()}"))


def messages_of(db, session) -> int:
    return db.execute(
        "SELECT count(*) AS n FROM agent_chat.messages WHERE sender_session_id = %s", (session,)
    ).fetchone()["n"]


def totals(db) -> tuple[int, int]:
    row = db.execute(
        "SELECT (SELECT count(*) FROM agent_chat.messages) AS m, (SELECT count(*) FROM agent_chat.events) AS e"
    ).fetchone()
    return row["m"], row["e"]


def test_publication_cap_admits_the_cap_and_refuses_the_next_without_rows(db, actors):
    room, first, second, operator = actors
    key, request = uuid4(), Publication(kind="message", body="replayed")
    stored = publish(db, first, room, key, request)
    for _ in range(MESSAGES - 1):
        post(db, first, room)
    before = totals(db)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        post(db, first, room)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        post(db, first, room, kind="status")
    assert totals(db) == before
    assert messages_of(db, first.session_id) == MESSAGES
    # An idempotent replay returns the stored message instead of counting or refusing.
    assert publish(db, first, room, key, request)["id"] == stored["id"]
    # The cap is per session and exempts operator publication.
    post(db, second, room)
    for _ in range(MESSAGES + 1):
        post(db, operator, room)


def test_publication_cap_is_a_rolling_hour(db, actors):
    room, first, _, _ = actors
    for _ in range(MESSAGES):
        post(db, first, room)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        post(db, first, room)
    db.execute(
        """UPDATE agent_chat.messages SET created_at = clock_timestamp() - interval '3601 seconds' WHERE id IN
        (SELECT id FROM agent_chat.messages WHERE sender_session_id = %s ORDER BY created_at LIMIT 1)""",
        (first.session_id,),
    )
    post(db, first, room)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        post(db, first, room)


def test_publication_refusal_uses_429_over_http(http_api, credentials, db):
    token = secrets.token_hex(32)
    registration = {
        "native_session_id": "pub",
        "boot_id": str(uuid4()),
        "instance_token_hash": sha256(token.encode()).hexdigest(),
    }
    status, binding = http_api("POST", "/v1/sessions", registration, credentials.agent)
    assert status == 200
    actor = Actor(UUID(credentials.principal), UUID(binding["session_id"]), UUID(binding["instance_id"]))
    for _ in range(MESSAGES):
        post(db, actor, UUID(credentials.room))
    status, body = http_api(
        "POST",
        f"/v1/rooms/{credentials.room}/messages",
        {"kind": "message", "body": "over"},
        token,
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert (status, body["error"]["code"]) == (429, "PUBLICATION_LIMIT")
    assert "over" not in str(body)


class _Cursor:
    def __init__(self, row=None, rows=None):
        self._row, self._rows = row, rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _Tx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class _FakeDB:
    def __init__(self, handler):
        self._handler, self.queries = handler, []

    def transaction(self):
        return _Tx()

    def execute(self, sql, params=None):
        self.queries.append((sql, params))
        return self._handler(sql, params)


def test_migration_020_registers_index_and_toggle_ledger():
    from pathlib import Path

    assert "020_principal_quotas.sql" in storage.MIGRATIONS
    assert storage.MIGRATIONS[-1] == "021_instance_wake_ready.sql"
    sql = (Path(storage.__file__).parent / "020_principal_quotas.sql").read_text(encoding="utf-8")
    assert "messages_principal_created_idx" in sql and "sender_principal_id, created_at" in sql
    assert "CREATE TABLE IF NOT EXISTS agent_chat.principal_toggle_ledger" in sql
    assert "ON DELETE CASCADE" in sql and "principal_toggle_ledger_idx" in sql
    assert "principal_toggle_ledger_occurred_idx" in sql and "(occurred_at, id)" in sql


def test_principal_publication_and_wake_ceilings():
    from unittest.mock import patch

    from agent_chat import deliveries, publication
    from agent_chat.models import (
        MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR,
        MAX_MESSAGES_PER_PRINCIPAL_HOUR,
        MAX_WAKES_PER_PRINCIPAL_HOUR,
    )

    actor = Actor(principal_id=uuid4(), session_id=uuid4(), instance_id=uuid4())
    for sc, pc in ((MAX_MESSAGES_PER_SESSION_HOUR, 1), (1, MAX_MESSAGES_PER_PRINCIPAL_HOUR)):
        db_pub = _FakeDB(
            lambda sql, _p, sc=sc, pc=pc: _Cursor(row={"session_count": sc, "principal_count": pc})
            if "principal_count" in sql
            else _Cursor(row={"id": uuid4()})
            if "FROM agent_chat.rooms" in sql
            else _Cursor()
        )
        with (
            patch.object(publication.events, "lock"),
            patch.object(publication, "authorize_room", return_value=uuid4()),
            patch.object(publication, "require_current"),
            pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"),
        ):
            publish(db_pub, actor, uuid4(), uuid4(), Publication(kind="message", body="hi"))
        assert any("sender_principal_id" in q for q, _ in db_pub.queries)

    budget_db = _FakeDB(
        lambda _s, _p: _Cursor(rows=[{"allowance": "other", "used": 2, "next_release_at": "t", "principal_used": 9}])
    )
    allowances, principal_used = deliveries._budget(budget_db, actor.session_id)
    assert len(budget_db.queries) == 1
    assert allowances["used"] == 2 and allowances["direct"]["used"] == 0 and principal_used == {"other": 9}
    for direct, cap in ((False, MAX_WAKES_PER_PRINCIPAL_HOUR), (True, MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR)):
        key, tid, mid = ("direct" if direct else "other"), uuid4(), uuid4()
        row = {
            "id": mid, "thread_id": tid, "delivery_batch_id": None, "kind": "question", "position": 1,
            "sender_session_id": None, "too_old": False, "handed_at": None, "acknowledged_at": None,
            "replying_message_id": None, "uncertainty_reason": None,
        }
        db_w = _FakeDB(lambda _sql, _p: _Cursor())
        with (
            patch.object(deliveries, "_blocked", return_value=False),
            patch.object(deliveries, "consultations", return_value={tid: {"direct": direct, "open": True}}),
            patch.object(
                deliveries, "_budget",
                return_value=({"remaining": 5, "direct": {"remaining": 5}}, {key: cap}),
            ),
            pytest.raises(ChatError, match="^WAKE_LIMIT$"),
        ):
            deliveries._claim(db_w, actor, uuid4(), deliveries.DeliveryClaim(messages=(mid,)), [row])


def test_pending_and_prune_enforce_principal_ceilings_and_toggle_cleanup():
    from unittest.mock import patch

    from agent_chat import deliveries, retention
    from agent_chat.models import (
        MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR,
        MAX_WAKES_PER_PRINCIPAL_HOUR,
        QUOTA_WINDOW_SECONDS,
    )

    actor = Actor(uuid4(), uuid4(), uuid4())
    captured = []

    def pending_handle(sql, params):
        captured.append((sql, params))
        return _Cursor(rows=[])

    # Only `other` principal ceiling spent: `pending()` keeps `direct` open and filters `other`.
    with (
        patch.object(deliveries, "lock_agent"),
        patch.object(deliveries, "_blocked", return_value=False),
        patch.object(deliveries, "require_live"),
        patch.object(
            deliveries,
            "_budget",
            return_value=(
                {"remaining": 5, "direct": {"remaining": 5}},
                {"other": MAX_WAKES_PER_PRINCIPAL_HOUR, "direct": 0},
            ),
        ),
    ):
        assert deliveries.pending(_FakeDB(pending_handle), actor)["messages"] == []
    assert len(captured) == 1
    assert captured[0][1]["open_other"] is False and captured[0][1]["open_direct"] is True

    # Both principal ceilings spent: `pending()` returns empty early without querying candidates.
    captured.clear()
    with (
        patch.object(deliveries, "lock_agent"),
        patch.object(deliveries, "_blocked", return_value=False),
        patch.object(deliveries, "require_live"),
        patch.object(
            deliveries,
            "_budget",
            return_value=(
                {"remaining": 5, "direct": {"remaining": 5}},
                {"other": MAX_WAKES_PER_PRINCIPAL_HOUR, "direct": MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR},
            ),
        ),
    ):
        assert deliveries.pending(_FakeDB(pending_handle), actor)["messages"] == []
    assert captured == []

    # `retention.prune()` removes expired `principal_toggle_ledger` rows bounded by `limit` and reports its count.
    queries = []

    class _PruneCursor:
        def __init__(self, rowcount=0):
            self.rowcount = rowcount

        def fetchall(self):
            return []

    def prune_handle(sql, params):
        queries.append((sql, params))
        return _PruneCursor(rowcount=2 if "DELETE FROM agent_chat.principal_toggle_ledger" in sql else 0)

    with (
        patch.object(retention.events, "lock", return_value={"retained_floor": 0}),
        patch.object(retention.deliveries, "reconcile", return_value=0),
        patch.object(retention.deliveries, "expire_undelivered", return_value=0),
    ):
        counts = retention.prune(_FakeDB(prune_handle), limit=7)
    assert counts["principal_toggle_ledger"] == 2
    toggle_q = next(
        (sql, params) for sql, params in queries if "DELETE FROM agent_chat.principal_toggle_ledger" in sql
    )
    assert "FOR UPDATE SKIP LOCKED" in toggle_q[0]
    assert "ORDER BY occurred_at, id LIMIT %s" in toggle_q[0]
    assert toggle_q[1] == (QUOTA_WINDOW_SECONDS, 7)


def test_unified_toggle_ledger_shared_across_multi_room_mute_and_resolve():
    from unittest.mock import patch

    from agent_chat import threads
    from agent_chat.models import MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR

    actor, rooms, thread_id = Actor(uuid4(), uuid4(), uuid4()), [uuid4(), uuid4(), uuid4()], uuid4()
    state = {"rows": 0}

    def handle(sql, _p):
        if "SELECT principal_id, muted" in sql:
            return _Cursor(row={"principal_id": actor.principal_id, "muted": False})
        if "FROM agent_chat.memberships" in sql:
            return _Cursor(rows=[{"room_id": r} for r in rooms])
        if "FROM agent_chat.threads t" in sql:
            return _Cursor(row={"room_id": rooms[0], "root_message_id": uuid4(), "live": True})
        if "SELECT ref_key, resolved_at" in sql or "UPDATE agent_chat.threads" in sql:
            return _Cursor(row={"ref_key": "pr:o/r#1", "resolved_at": None, "resolved_by_principal_id": None})
        if "SELECT count(*) AS n FROM agent_chat.principal_toggle_ledger" in sql:
            return _Cursor(row={"n": state["rows"]})
        if "INSERT INTO agent_chat.principal_toggle_ledger" in sql:
            state["rows"] += 1
        return _Cursor()

    db_fake = _FakeDB(handle)
    with (
        patch.object(sessions.events, "lock"), patch.object(sessions, "lock_actor", return_value="agent"),
        patch.object(sessions, "require_current"), patch.object(sessions.events, "append"),
        patch.object(threads.events, "lock"), patch.object(threads, "lock_actor", return_value="agent"),
        patch.object(threads, "authorize_message_room"), patch.object(threads, "require_current"),
        patch.object(threads.events, "append"),
    ):
        sessions.mute(db_fake, actor, actor.session_id, True)
        assert state["rows"] == 1
        sessions.mute(db_fake, actor, actor.session_id, False)
        assert state["rows"] == 1
        threads.resolve(db_fake, actor, thread_id, True)
        assert state["rows"] == 2
        assert any("DELETE FROM agent_chat.principal_toggle_ledger" in q for q, _ in db_fake.queries)
        assert all("FROM agent_chat.events" not in q for q, _ in db_fake.queries)
        state["rows"] = MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR
        with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
            sessions.mute(db_fake, actor, actor.session_id, True)
        with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
            threads.resolve(db_fake, actor, thread_id, True)


def test_two_worker_auto_reply_loop_terminates_at_reply_caps():
    from unittest.mock import patch

    from agent_chat import publication
    from agent_chat.models import DIRECT_REPLY_LIMIT, LOOP_REPLIES, LOOP_WINDOW_SECONDS, REPLY_LIMIT

    workers = (Actor(uuid4(), uuid4(), uuid4()), Actor(uuid4(), uuid4(), uuid4()))
    for direct, step_s, expected in (
        (False, 1, REPLY_LIMIT), (True, 1, LOOP_REPLIES), (True, LOOP_WINDOW_SECONDS + 1, DIRECT_REPLY_LIMIT),
    ):
        thread_id, st = uuid4(), {"replies": 0, "stamps": [], "now": 0}

        def responder(sql, _p, s=st):
            if "SET agent_replies = agent_replies + 1" in sql:
                s["replies"] += 1
                s["stamps"].append(s["now"])
            return _Cursor()

        def fake_consult(_db, ids, _joining=(), d=direct, s=st):
            lim = DIRECT_REPLY_LIMIT if d else REPLY_LIMIT
            recent = [t for t in s["stamps"] if s["now"] - t <= LOOP_WINDOW_SECONDS]
            return {tid: {"direct": d, "open": s["replies"] < lim and len(recent) < LOOP_REPLIES} for tid in ids}

        db_fake = _FakeDB(responder)
        with patch.object(publication.deliveries, "consultations", side_effect=fake_consult):
            for turn in range(expected + 1):
                st["now"] = turn * step_s
                sender, peer = workers[turn % 2], workers[(turn + 1) % 2]
                if turn < expected:
                    publication._count_reply(db_fake, thread_id, sender, False, (peer.session_id,))
                else:
                    with pytest.raises(ChatError, match="^CONSULTATION_LIMIT$"):
                        publication._count_reply(db_fake, thread_id, sender, False, (peer.session_id,))
        assert st["replies"] == expected


def test_principal_publication_ceiling_spans_sessions_and_rooms_and_rolls_over(db, actors):
    from agent_chat.models import MAX_MESSAGES_PER_PRINCIPAL_HOUR

    room1, _, _, _ = actors
    room2 = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'second', 'Second')", (room2,))
    principal = agent_principal(db)
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal.principal_id, room2))
    reg1, reg2 = register(db, principal), register(db, principal)
    s1 = Actor(principal.principal_id, reg1["session_id"], reg1["instance_id"])
    s2 = Actor(principal.principal_id, reg2["session_id"], reg2["instance_id"])
    for session in (s1.session_id, s2.session_id):
        db.execute(
            "INSERT INTO agent_chat.memberships VALUES (%s, %s) ON CONFLICT DO NOTHING", (room2, session)
        )

    bulk_per_session = MAX_MESSAGES_PER_SESSION_HOUR - 1
    bulk_sessions = (MAX_MESSAGES_PER_PRINCIPAL_HOUR - 5) // bulk_per_session
    seeded = 0
    aged_message = None
    with db.transaction():
        for idx in range(bulk_sessions):
            sid = uuid4()
            room = room1 if idx % 2 == 0 else room2
            db.execute(
                "INSERT INTO agent_chat.sessions(id, principal_id, native_session_id, label) VALUES (%s, %s, %s, %s)",
                (sid, principal.principal_id, f"bulk-{idx}", f"bulk-{idx}"),
            )
            for _ in range(bulk_per_session):
                tid, mid = uuid4(), uuid4()
                db.execute(
                    "INSERT INTO agent_chat.threads(id, room_id, root_message_id) VALUES (%s, %s, %s)",
                    (tid, room, mid),
                )
                db.execute(
                    "INSERT INTO agent_chat.messages "
                    "(id, room_id, thread_id, sender_principal_id, sender_session_id, kind, body) "
                    "VALUES (%s, %s, %s, %s, %s, 'message', 'synthetic')",
                    (mid, room, tid, principal.principal_id, sid),
                )
                if aged_message is None:
                    aged_message = mid
                seeded += 1
    assert seeded == MAX_MESSAGES_PER_PRINCIPAL_HOUR - 5

    # Spread the remaining 5 messages across two active sessions and two rooms so neither hits the per-session cap.
    for actor, room in ((s1, room1), (s1, room1), (s2, room2), (s2, room2), (s1, room1)):
        post(db, actor, room)
    assert messages_of(db, s2.session_id) == 2

    before = totals(db)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        post(db, s2, room2)
    assert totals(db) == before

    # Another principal stays unaffected while this principal is at its ceiling.
    other = agent_principal(db)
    other_reg = register(db, other)
    other_actor = Actor(other.principal_id, other_reg["session_id"], other_reg["instance_id"])
    post(db, other_actor, room1)

    db.execute(
        "UPDATE agent_chat.messages SET created_at = clock_timestamp() - interval '3601 seconds' WHERE id = %s",
        (aged_message,),
    )
    post(db, s2, room2)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        post(db, s2, room2)


def test_principal_toggle_ledger_enforces_limit_across_mute_and_resolve_on_postgres(db, actors):
    from agent_chat import threads
    from agent_chat.models import MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR

    room1, _, _, _ = actors
    room2 = uuid4()
    db.execute("INSERT INTO agent_chat.rooms VALUES (%s, 'toggle-room', 'Toggle Room')", (room2,))
    principal = agent_principal(db)
    db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (principal.principal_id, room2))
    reg = register(db, principal)
    actor = Actor(principal.principal_id, reg["session_id"], reg["instance_id"])
    db.execute(
        "INSERT INTO agent_chat.memberships VALUES (%s, %s) ON CONFLICT DO NOTHING", (room2, actor.session_id)
    )
    thread_id = post(db, actor, room2)["thread_id"]

    for _ in range(MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR - 2):
        db.execute(
            "INSERT INTO agent_chat.principal_toggle_ledger (principal_id, occurred_at) "
            "VALUES (%s, clock_timestamp())",
            (actor.principal_id,),
        )
    for _ in range(2):
        db.execute(
            "INSERT INTO agent_chat.principal_toggle_ledger (principal_id, occurred_at) "
            "VALUES (%s, clock_timestamp() - interval '3601 seconds')",
            (actor.principal_id,),
        )

    def ledger_count() -> int:
        row = db.execute(
            "SELECT count(*) AS n FROM agent_chat.principal_toggle_ledger WHERE principal_id = %s",
            (actor.principal_id,),
        ).fetchone()
        return row["n"]

    # First mute prunes the 2 expired rows and records 1; repeating the same state records nothing.
    sessions.mute(db, actor, actor.session_id, True)
    assert ledger_count() == MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR - 1
    sessions.mute(db, actor, actor.session_id, True)
    assert ledger_count() == MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR - 1

    # Resolve shares the same ledger and consumes the last available slot.
    threads.resolve(db, actor, thread_id, True)
    assert ledger_count() == MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR

    before = totals(db)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        sessions.mute(db, actor, actor.session_id, False)
    with pytest.raises(ChatError, match="^PUBLICATION_LIMIT$"):
        threads.resolve(db, actor, thread_id, False)
    assert ledger_count() == MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR
    assert totals(db) == before
    assert db.execute("SELECT muted FROM agent_chat.sessions WHERE id = %s", (actor.session_id,)).fetchone() == {
        "muted": True
    }
    assert (
        db.execute(
            "SELECT resolved_at IS NOT NULL AS r FROM agent_chat.threads WHERE id = %s", (thread_id,)
        ).fetchone()
        == {"r": True}
    )

    # Aging one ledger entry out of the rolling hour allows one toggle again.
    db.execute(
        "UPDATE agent_chat.principal_toggle_ledger SET occurred_at = clock_timestamp() - interval '3601 seconds' "
        "WHERE id IN (SELECT id FROM agent_chat.principal_toggle_ledger WHERE principal_id = %s ORDER BY id LIMIT 1)",
        (actor.principal_id,),
    )
    sessions.mute(db, actor, actor.session_id, False)
    assert ledger_count() == MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR
    assert db.execute("SELECT muted FROM agent_chat.sessions WHERE id = %s", (actor.session_id,)).fetchone() == {
        "muted": False
    }
    assert room1 != room2
