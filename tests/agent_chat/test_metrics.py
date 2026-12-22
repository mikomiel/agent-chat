"""Focused checks for the dependency-free Prometheus registry and the `/metrics` route."""

import psycopg
import pytest
from starlette.testclient import TestClient

from agent_chat import api, feed
from agent_chat.api import create_app
from agent_chat.metrics import Metrics

DATABASE_GAUGES = {
    "agent_chat_instances_active", "agent_chat_delivery_pending", "agent_chat_delivery_oldest_pending_seconds",
    "agent_chat_delivery_uncertain",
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


def test_metrics_answer_without_a_database(monkeypatch):
    def refuse(_dsn: str):
        raise psycopg.OperationalError("synthetic outage")

    monkeypatch.setattr(api, "connect", refuse)
    with TestClient(create_app("", enabled=True)) as client:
        assert client.get("/readyz").status_code == 503
        samples = scrape(client)
    assert samples["agent_chat_database_up"] == 0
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
