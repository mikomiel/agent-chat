"""Focused checks for the dependency-free Prometheus registry and the `/metrics` route."""

import secrets
from hashlib import sha256
from uuid import uuid4

import psycopg
import pytest
from starlette.testclient import TestClient

from agent_chat import api, feed
from agent_chat.api import create_app
from agent_chat.metrics import Metrics
from agent_chat.models import Publication
from agent_chat.publication import publish
from agent_chat.retention import prune
from tests.agent_chat.conftest import seed_actor

DATABASE_GAUGES = {
    "agent_chat_instances_active", "agent_chat_delivery_pending", "agent_chat_delivery_oldest_pending_seconds",
    "agent_chat_delivery_uncertain", "agent_chat_retention_overdue_seconds", "agent_chat_instances_principal_max",
}


def test_counter_preserves_integer_values_above_one_million():
    metrics = Metrics()
    metrics.inc("agent_chat_test_total", value=1_000_001)
    assert "agent_chat_test_total 1000001" in metrics.render()


def test_gauge_preserves_value_without_scientific_rounding():
    metrics = Metrics()
    metrics.gauge("agent_chat_test_gauge", 1_000_001)
    assert "agent_chat_test_gauge 1000001" in metrics.render()


def scrape(client: TestClient) -> dict[str, float]:
    response = client.get("/metrics")
    assert response.status_code == 200
    samples = (line.rsplit(" ", 1) for line in response.text.splitlines() if not line.startswith("#"))
    return {name: float(value) for name, value in samples}


def test_metrics_omit_only_the_database_gauges_while_the_pool_is_full(database, db):
    app = create_app(database, enabled=True, pool_max_size=1, pool_acquire_timeout=0.05)
    with TestClient(app) as client:
        before = scrape(client)
        assert DATABASE_GAUGES <= before.keys()
        assert before["agent_chat_database_up"] == 1
        assert before["agent_chat_pool_slots_in_use"] == 0
        assert before["agent_chat_pool_acquire_timeouts_total"] == 0
        with app.state.db_pool.acquire():
            full = scrape(client)
        # The gauges of the first scrape must not come back as if they were current.
        assert not DATABASE_GAUGES & full.keys()
        assert full["agent_chat_database_up"] == 0
        assert full["agent_chat_pool_slots_in_use"] == 1
        assert full["agent_chat_pool_acquire_timeouts_total"] == 1
        assert full["agent_chat_sse_connections_active"] == 0
        assert DATABASE_GAUGES <= scrape(client).keys()


def test_principal_gauges_follow_the_principal_with_the_most_live_instances(database, db, credentials):
    app = create_app(database, enabled=True, max_live_instances_per_principal=7)
    with TestClient(app) as client:

        def live():
            samples = scrape(client)
            assert samples["agent_chat_instances_principal_limit"] == 7
            return samples["agent_chat_instances_active"], samples["agent_chat_instances_principal_max"]

        def join(name):
            token = secrets.token_hex(32)
            answer = client.post("/v1/sessions", headers={"Authorization": "Bearer " + credentials.agent}, json={
                "native_session_id": name, "boot_id": str(uuid4()),
                "instance_token_hash": sha256(token.encode()).hexdigest(),
            })
            assert answer.status_code == 200
            return token

        assert live() == (0, 0)
        # Two other principals with one live instance each: the maximum is not the total.
        room = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
        seed_actor(db, room)
        seed_actor(db, room)
        assert live() == (2, 1)
        tokens = [join(f"synthetic-{n}") for n in range(3)]
        assert live() == (5, 3)
        assert client.post("/v1/instance/end", headers={"Authorization": "Bearer " + tokens[0]}).status_code == 200
        assert live() == (4, 2)
        # An instance whose lease lapsed is not live, although it did not end.
        db.execute("UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp() - interval '1 day'")
        assert live() == (0, 0)


def test_retention_gauge_follows_the_expired_bodies_that_prune_left(database, db, actors):
    room, sender, _, _ = actors

    def overdue():
        return scrape(client)["agent_chat_retention_overdue_seconds"]

    with TestClient(create_app(database, enabled=True)) as client:
        assert overdue() == 0
        oldest, later, _retained = (
            publish(db, sender, room, uuid4(), Publication(kind="message", body=body))["id"] for body in "abc"
        )
        assert overdue() == 0
        for message_id, hours in ((oldest, 96), (later, 1)):
            db.execute(
                "UPDATE agent_chat.messages SET expires_at = clock_timestamp() - make_interval(hours => %s)"
                " WHERE id = %s",
                (hours, message_id),
            )
        first = overdue()
        assert 96 * 3600 <= first < 97 * 3600
        assert overdue() > first
        # The batch limit ends this run with one expired body left.
        assert prune(db, limit=1)["redacted"] == 1
        assert 3600 <= overdue() < 2 * 3600
        assert prune(db)["redacted"] == 1
        # The events keep both redacted rows, which are not overdue.
        assert db.execute("SELECT count(*) AS n FROM agent_chat.messages WHERE body IS NULL").fetchone()["n"] == 2
        assert overdue() == 0


def test_metrics_answer_without_a_database(monkeypatch):
    def refuse(_dsn: str):
        raise psycopg.OperationalError("synthetic outage")

    monkeypatch.setattr(api, "connect", refuse)
    with TestClient(create_app("", enabled=True)) as client:
        assert client.get("/readyz").status_code == 503
        samples = scrape(client)
    assert samples["agent_chat_database_up"] == 0
    assert samples["agent_chat_instances_principal_limit"] == 32
    assert samples["agent_chat_pool_acquire_timeouts_total"] == 0
    # The alerted errors have a series before their first occurrence.
    assert samples['agent_chat_http_errors_total{code="INTERNAL_ERROR",route="/v1/events",status="500"}'] == 0
    assert samples['agent_chat_http_errors_total{code="INSTANCE_LIMIT",route="/v1/sessions",status="429"}'] == 0
    assert samples['agent_chat_http_errors_total{code="DATABASE_UNAVAILABLE",route="/readyz",status="503"}'] == 1


def test_unhandled_failure_is_counted_as_500(database, credentials, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(feed, "history", fail)
    with TestClient(create_app(database, enabled=True), raise_server_exceptions=False) as client:
        path = f"/v1/rooms/{credentials.room}/history"
        assert client.get(path, headers={"Authorization": "Bearer " + credentials.operator}).status_code == 500
        samples = scrape(client)
    route = "/v1/rooms/{room}/history"
    assert samples[f'agent_chat_http_errors_total{{code="INTERNAL_ERROR",route="{route}",status="500"}}'] == 1


@pytest.mark.parametrize(
    "error,code",
    [(psycopg.OperationalError("synthetic outage"), "DATABASE_UNAVAILABLE"), (RuntimeError("bug"), "INTERNAL_ERROR")],
)
def test_failure_inside_an_event_stream_is_counted_once(database, credentials, monkeypatch, error, code):
    read = feed.events
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise error
        return read(*args, **kwargs)

    monkeypatch.setattr(feed, "events", fail_second)
    app = create_app(database, enabled=True, stream_poll=0.01)
    with TestClient(app, raise_server_exceptions=False) as client:
        stream = client.get("/v1/events", headers={"Authorization": "Bearer " + credentials.operator})
        assert stream.status_code == 200
        samples = scrape(client)
    assert samples[f'agent_chat_sse_failures_total{{code="{code}"}}'] == 1
    # The client saw a 200, so no HTTP error is counted as well.
    assert not any(value for name, value in samples.items() if name.startswith("agent_chat_http_errors_total"))
    assert samples["agent_chat_sse_connections_active"] == 0


def test_delivery_pending_gauge_requires_membership_grant_and_active_principal(database, db):
    room = db.execute("SELECT id FROM agent_chat.rooms WHERE slug = 'homelab'").fetchone()["id"]
    sender = seed_actor(db, room)
    target = seed_actor(db, room)
    publish(
        db, sender, room, uuid4(),
        Publication(kind="question", body="pending visibility", recipients=(target.session_id,)),
    )
    with TestClient(create_app(database, enabled=True, delivery_enabled=True)) as client:
        assert scrape(client)["agent_chat_delivery_pending"] == 1
        # Removing room membership drops the pending and oldest-pending gauges to 0.
        db.execute(
            "DELETE FROM agent_chat.memberships WHERE room_id = %s AND session_id = %s",
            (room, target.session_id),
        )
        samples = scrape(client)
        assert samples["agent_chat_delivery_pending"] == 0
        assert samples["agent_chat_delivery_oldest_pending_seconds"] == 0
        db.execute("INSERT INTO agent_chat.memberships VALUES (%s, %s)", (room, target.session_id))
        assert scrape(client)["agent_chat_delivery_pending"] == 1
        # Removing principal room grant drops both gauges to 0.
        db.execute(
            "DELETE FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s",
            (target.principal_id, room),
        )
        samples = scrape(client)
        assert samples["agent_chat_delivery_pending"] == 0
        assert samples["agent_chat_delivery_oldest_pending_seconds"] == 0
        db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (target.principal_id, room))
        assert scrape(client)["agent_chat_delivery_pending"] == 1
        # Revoking the recipient principal drops both gauges to 0.
        db.execute("UPDATE agent_chat.principals SET revoked = true WHERE id = %s", (target.principal_id,))
        samples = scrape(client)
        assert samples["agent_chat_delivery_pending"] == 0
        assert samples["agent_chat_delivery_oldest_pending_seconds"] == 0
