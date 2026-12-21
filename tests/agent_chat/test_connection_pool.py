"""PostgreSQL connection pooling in the HTTP API."""

from __future__ import annotations

import json
import os
import signal
import socket
import threading
import time
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from uuid import uuid4

import psycopg
import pytest
import uvicorn
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agent_chat import api, storage
from agent_chat.api import create_app
from agent_chat.models import ChatError
from agent_chat.storage import ConnectionPool, PoolExhaustedError, connect, migrate


class _FakeTime:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now


class _HttpRequestTracker:
    """ASGI wrapper that counts completed HTTP scopes (after FastAPI dependency teardown)."""

    def __init__(self, app) -> None:
        self._app = app
        self._cond = threading.Condition()
        self._completed = 0

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self._app(scope, receive, send)
        finally:
            if scope["type"] == "http":
                with self._cond:
                    self._completed += 1
                    self._cond.notify_all()

    def wait_completed(self, target: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._completed < target:
                remaining = deadline - time.monotonic()
                assert remaining > 0, f"timed out waiting for HTTP scope #{target} (at {self._completed})"
                self._cond.wait(remaining)


@contextmanager
def _running_app(app):
    tracker = _HttpRequestTracker(app)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                tracker,
                log_config=None,
                access_log=False,
                lifespan="on",
                ws="none",
                proxy_headers=False,
                timeout_graceful_shutdown=3,
            )
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            yield port, tracker
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive()


def _backend_pid(db) -> int:
    row = db.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row is not None
    return int(row["pid"])


def test_pool_reuses_backend_pid_across_normal_calls_and_chat_errors(database):
    pool = ConnectionPool(lambda: connect(database), max_size=4, max_idle_seconds=60.0)
    try:
        with pool.acquire() as first:
            first_pid = _backend_pid(first)

        with pool.acquire() as second:
            assert _backend_pid(second) == first_pid

        with pytest.raises(ChatError):
            with pool.acquire() as third:
                assert _backend_pid(third) == first_pid
                with third.transaction():
                    third.execute("SELECT 1")
                    raise ChatError("NOT_FOUND")

        with pool.acquire() as fourth:
            assert _backend_pid(fourth) == first_pid
    finally:
        pool.close()


def test_pool_discards_connection_after_unexpected_error_non_idle_state_and_resets_deadline(database):
    pool = ConnectionPool(lambda: connect(database), max_size=4, max_idle_seconds=60.0)
    try:
        with pool.acquire() as conn:
            pid_with_deadline = _backend_pid(conn)
            conn._deadline = time.monotonic() + 10.0

        with pool.acquire() as reused:
            assert _backend_pid(reused) == pid_with_deadline
            assert reused._deadline is None

        with pytest.raises(RuntimeError):
            with pool.acquire() as failed:
                failed_pid = _backend_pid(failed)
                raise RuntimeError("boom")

        with pool.acquire() as replacement:
            replacement_pid = _backend_pid(replacement)
            assert replacement_pid != failed_pid

        # Leaving an uncommitted transaction (non-IDLE) forces discard on release.
        with pool.acquire() as dirty:
            dirty_pid = _backend_pid(dirty)
            dirty.execute("BEGIN")
            dirty.execute("SELECT 1")

        with pool.acquire() as clean:
            assert _backend_pid(clean) != dirty_pid
    finally:
        pool.close()


def test_pool_replaces_externally_terminated_backend_transparently(database):
    pool = ConnectionPool(lambda: connect(database), max_size=4, max_idle_seconds=60.0)
    try:
        with pool.acquire() as conn:
            stale_pid = _backend_pid(conn)

        with connect(database) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (stale_pid,))

        # Give PostgreSQL a brief moment to deliver the terminate frame to the idle socket.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with connect(database) as probe:
                row = probe.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE pid = %s", (stale_pid,)
                ).fetchone()
                if row is None:
                    break
            time.sleep(0.01)

        with pool.acquire() as fresh:
            fresh_pid = _backend_pid(fresh)
            assert fresh_pid != stale_pid
    finally:
        pool.close()


def test_pool_respects_max_size_and_idle_expiry(database, monkeypatch):
    fake_time = _FakeTime()
    monkeypatch.setattr(storage, "time", fake_time)
    opened = 0

    def counting_connect():
        nonlocal opened
        opened += 1
        return connect(database)

    pool = ConnectionPool(counting_connect, max_size=1, max_idle_seconds=10.0, acquire_timeout=0.05)
    try:
        with pool.acquire() as first:
            first_pid = _backend_pid(first)
            with pytest.raises(PoolExhaustedError):
                with pool.acquire():
                    pass
            assert opened == 1
        assert len(pool._idle) == 1
        with pool.acquire() as reused:
            assert _backend_pid(reused) == first_pid
            assert opened == 1

        fake_time.now += 11.0
        with pool.acquire() as after_expiry:
            assert _backend_pid(after_expiry) != first_pid
            assert opened == 2
    finally:
        pool.close()


def test_pool_bounds_concurrent_checkouts_and_hands_off_released_slots(database):
    opened = 0
    active = 0
    peak_active = 0
    guard = threading.Lock()
    holders_ready = threading.Barrier(3, timeout=5.0)
    release_holders = threading.Event()
    errors: list[BaseException] = []

    def counting_connect():
        nonlocal opened
        with guard:
            opened += 1
        return connect(database)

    pool = ConnectionPool(counting_connect, max_size=2, max_idle_seconds=60.0, acquire_timeout=3.0)

    def holder() -> None:
        nonlocal active, peak_active
        try:
            with pool.acquire() as conn:
                with guard:
                    active += 1
                    peak_active = max(peak_active, active)
                try:
                    _backend_pid(conn)
                    holders_ready.wait()
                    assert release_holders.wait(timeout=5.0)
                finally:
                    with guard:
                        active -= 1
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    def waiter() -> None:
        nonlocal active, peak_active
        try:
            with pool.acquire() as conn:
                with guard:
                    active += 1
                    peak_active = max(peak_active, active)
                try:
                    _backend_pid(conn)
                finally:
                    with guard:
                        active -= 1
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    try:
        holders = [threading.Thread(target=holder), threading.Thread(target=holder)]
        for thread in holders:
            thread.start()
        holders_ready.wait()

        waiters = [threading.Thread(target=waiter), threading.Thread(target=waiter)]
        for thread in waiters:
            thread.start()
        time.sleep(0.05)
        assert opened == 2
        release_holders.set()

        for thread in (*holders, *waiters):
            thread.join(timeout=10)
            assert not thread.is_alive()
        assert errors == []
        assert peak_active == 2
        assert opened == 2
    finally:
        release_holders.set()
        pool.close()


def test_pool_releases_slot_on_factory_error_and_rejects_after_close(database):
    attempts = 0

    def flaky_connect():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise psycopg.OperationalError("simulated connect failure")
        return connect(database)

    pool = ConnectionPool(flaky_connect, max_size=1, max_idle_seconds=60.0, acquire_timeout=0.2)
    try:
        with pytest.raises(psycopg.OperationalError, match="simulated connect failure"):
            with pool.acquire():
                pass

        with pool.acquire() as conn:
            assert _backend_pid(conn) > 0
        assert attempts == 2

        pool.close()
        with pytest.raises(PoolExhaustedError):
            with pool.acquire():
                pass
        assert attempts == 2
    finally:
        pool.close()


def test_pool_rejects_non_positive_acquire_timeout(database):
    with pytest.raises(ValueError, match="acquire_timeout"):
        ConnectionPool(lambda: connect(database), max_size=1, acquire_timeout=0)
    with pytest.raises(ValueError, match="acquire_timeout"):
        ConnectionPool(lambda: connect(database), max_size=1, acquire_timeout=-1.0)


def test_http_returns_503_database_unavailable_when_pool_exhausted(database, db):
    app = create_app(database, enabled=True, pool_max_size=1, pool_acquire_timeout=0.1)
    with _running_app(app) as (port, tracker):
        with app.state.db_pool.acquire():
            started = time.monotonic()
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/readyz")
                resp = client.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
            elapsed = time.monotonic() - started
            tracker.wait_completed(1)
            assert resp.status == 503
            assert body["error"]["code"] == "DATABASE_UNAVAILABLE"
            assert elapsed < 2.0

        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("GET", "/readyz")
            resp = client.getresponse()
            assert resp.status == 200
            resp.read()
        tracker.wait_completed(2)


def test_pool_sweeps_expired_older_entries_during_lifo_reuse(database, monkeypatch):
    fake_time = _FakeTime()
    monkeypatch.setattr(storage, "time", fake_time)
    pool = ConnectionPool(lambda: connect(database), max_size=4, max_idle_seconds=10.0)
    try:
        older_cm = pool.acquire()
        older = older_cm.__enter__()
        newer_cm = pool.acquire()
        newer = newer_cm.__enter__()
        newer_pid = _backend_pid(newer)

        older_cm.__exit__(None, None, None)
        fake_time.now += 6.0
        newer_cm.__exit__(None, None, None)
        assert len(pool._idle) == 2

        fake_time.now += 5.0
        # `older` is now past max_idle_seconds (11.0s > 10.0s) while `newer` is still fresh (5.0s <= 10.0s).
        with pool.acquire() as reused:
            assert _backend_pid(reused) == newer_pid
            assert older.closed
            assert len(pool._idle) == 0
    finally:
        pool.close()


def test_pool_bounds_stalled_write_and_discards_without_replay(database, db):
    opened = 0

    def counting_connect():
        nonlocal opened
        opened += 1
        return connect(database)

    pool = ConnectionPool(counting_connect, max_size=2, max_idle_seconds=60.0)
    try:
        with pool.acquire() as warm:
            pid = _backend_pid(warm)
        assert opened == 1

        before_row = db.execute("SELECT position FROM agent_chat.event_clock WHERE singleton").fetchone()
        assert before_row is not None
        before_position = int(before_row["position"])

        os.kill(pid, signal.SIGSTOP)
        try:
            started = time.monotonic()
            with pytest.raises(psycopg.OperationalError):
                with pool.acquire() as conn:
                    with conn.io_timeout(0.2):
                        conn.execute(
                            "UPDATE agent_chat.event_clock SET position = position + 1 WHERE singleton"
                        )
            elapsed = time.monotonic() - started
            assert elapsed < 2.0
            assert conn.closed
            assert len(pool._idle) == 0
            # While the stalled backend is still stopped, neither a reconnect nor a write replay occurred.
            assert opened == 1
            during_row = db.execute("SELECT position FROM agent_chat.event_clock WHERE singleton").fetchone()
            assert during_row is not None and int(during_row["position"]) == before_position
        finally:
            os.kill(pid, signal.SIGCONT)

        with pool.acquire() as fresh:
            assert _backend_pid(fresh) != pid
        assert opened == 2
    finally:
        pool.close()


def test_readyz_bounds_stalled_pooled_backend_and_recovers(database, db):
    app = create_app(database, enabled=True)
    with _running_app(app) as (port, tracker):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("GET", "/readyz")
            resp = client.getresponse()
            assert resp.status == 200
            resp.read()
        tracker.wait_completed(1)

        assert len(app.state.db_pool._idle) == 1
        stalled_pid = app.state.db_pool._idle[0][0].info.backend_pid

        os.kill(stalled_pid, signal.SIGSTOP)
        try:
            started = time.monotonic()
            with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as client:
                client.request("GET", "/readyz")
                resp = client.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
            elapsed = time.monotonic() - started
            tracker.wait_completed(2)
            assert resp.status == 503
            assert body["error"]["code"] == "DATABASE_UNAVAILABLE"
            assert elapsed < 5.0
            assert len(app.state.db_pool._idle) == 0
        finally:
            os.kill(stalled_pid, signal.SIGCONT)

        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("GET", "/readyz")
            resp = client.getresponse()
            assert resp.status == 200
            resp.read()
        tracker.wait_completed(3)

        assert len(app.state.db_pool._idle) == 1
        assert app.state.db_pool._idle[0][0].info.backend_pid != stalled_pid


def test_create_app_lifespan_closes_pool_for_clean_database_drop(postgres_cluster):
    name = f"agent_chat_pool_{uuid4().hex[:12]}"
    params = conninfo_to_dict(postgres_cluster)
    params["dbname"] = name
    dsn = make_conninfo(**params)
    with connect(postgres_cluster) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with connect(dsn) as db:
            migrate(db)
        app = create_app(dsn, enabled=True)
        with _running_app(app) as (port, tracker):
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/readyz")
                response = client.getresponse()
                assert response.status == 200
                response.read()
            tracker.wait_completed(1)
            assert len(app.state.db_pool._idle) == 1

        assert len(app.state.db_pool._idle) == 0
        with connect(postgres_cluster) as admin:
            active = None
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                active = admin.execute(
                    "SELECT count(*) AS n FROM pg_stat_activity WHERE datname = %s", (name,)
                ).fetchone()
                if active is not None and active["n"] == 0:
                    break
                time.sleep(0.01)
            assert active is not None and active["n"] == 0
            # Dropping without WITH (FORCE) proves no pooled connection leaked past lifespan shutdown.
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
    finally:
        with connect(postgres_cluster) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def test_create_app_is_lazy_and_reuses_pooled_connections_across_http_and_sse(
    database, credentials, monkeypatch
):
    opened: list[int] = []
    real_connect = api.connect

    def counting_connect(dsn: str):
        conn = real_connect(dsn)
        opened.append(_backend_pid(conn))
        return conn

    monkeypatch.setattr(api, "connect", counting_connect)
    app = create_app(database, enabled=True, stream_poll=0.05, stream_lifetime=0.25)
    assert opened == []

    with _running_app(app) as (port, tracker):
        completed = 0

        # /healthz touches no database connection.
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("GET", "/healthz")
            resp = client.getresponse()
            assert resp.status == 200
            resp.read()
        completed += 1
        tracker.wait_completed(completed)
        assert opened == []

        # Multiple sequential /readyz and /v1/rooms calls reuse the single pooled connection.
        for path, headers in [
            ("/readyz", {}),
            ("/v1/rooms", {"Authorization": "Bearer " + credentials.operator}),
            ("/v1/rooms", {"Authorization": "Bearer " + credentials.operator}),
            ("/v1/rooms", {"Authorization": "Bearer " + credentials.operator}),
        ]:
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", path, headers=headers)
                resp = client.getresponse()
                assert resp.status == 200
                resp.read()
            completed += 1
            tracker.wait_completed(completed)
        assert len(opened) == 1

        # An SSE stream polling multiple times reuses the same pooled connection without opening a new one.
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("GET", "/v1/events", headers={"Authorization": "Bearer " + credentials.operator})
            resp = client.getresponse()
            assert resp.status == 200
            resp.read()
        completed += 1
        tracker.wait_completed(completed)
        assert len(opened) == 1
