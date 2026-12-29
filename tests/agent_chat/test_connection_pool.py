"""PostgreSQL connection pooling in the HTTP API."""

from __future__ import annotations

import asyncio
import json
import os
import resource
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from http.client import HTTPConnection
from uuid import uuid4

import anyio.to_thread
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agent_chat import api, storage
from agent_chat.api import create_app
from agent_chat.models import ChatError
from agent_chat.storage import ConnectionPool, PoolExhaustedError, PoolSlot, connect, migrate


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


@pytest.mark.parametrize("pool_max_size, threads", [(4, 40), (64, 64)])
def test_the_worker_thread_limit_is_never_below_the_pool_size(pool_max_size, threads):
    with TestClient(create_app("", enabled=True, pool_max_size=pool_max_size)) as client:
        assert client.portal.call(lambda: anyio.to_thread.current_default_thread_limiter().total_tokens) == threads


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


def _get(port: int, path: str) -> tuple[int, float]:
    started = time.monotonic()
    with closing(HTTPConnection("127.0.0.1", port, timeout=15)) as client:
        client.request("GET", path)
        response = client.getresponse()
        response.read()
    return response.status, time.monotonic() - started


def test_requests_beyond_the_pool_queue_without_starving_the_server(database, db, monkeypatch):
    """Issue #271: 80 short requests, twice the 40 worker threads, wait for 8 slots that are all busy."""
    real_connect = api.connect

    def slow_connect(dsn: str):
        conn = real_connect(dsn)
        execute = conn.execute

        def slow_execute(*args, **kwargs):
            time.sleep(0.02)
            return execute(*args, **kwargs)

        monkeypatch.setattr(conn, "execute", slow_execute)
        return conn

    monkeypatch.setattr(api, "connect", slow_connect)
    app = create_app(database, enabled=True, pool_max_size=8, pool_acquire_timeout=3)
    with _running_app(app) as (port, _tracker), ThreadPoolExecutor(80) as clients:
        with ExitStack() as held:
            for _ in range(8):
                held.enter_context(app.state.db_pool.acquire())
            requests = [clients.submit(_get, port, "/readyz") for _ in range(80)]
            time.sleep(0.5)  # every request reaches the server and waits
            health = [_get(port, "/healthz")]
        while not all(request.done() for request in requests):
            health.append(_get(port, "/healthz"))
            time.sleep(0.01)
        statuses = [request.result()[0] for request in requests]
    outcome = f"readyz 200s: {statuses.count(200)} of 80, slowest healthz: {max(took for _, took in health):.2f} s"
    assert statuses == [200] * 80, outcome
    assert all(status == 200 and took < 0.5 for status, took in health), outcome


def test_async_and_thread_waiters_share_the_bound_and_time_out(database):
    async def scenario(pool: ConnectionPool) -> None:
        def checkout(slot: PoolSlot | None = None) -> None:
            with pool.acquire(slot):
                pass

        async with pool.reserve() as slot:
            with pytest.raises(PoolExhaustedError):
                async with pool.reserve():
                    pass
            with pytest.raises(PoolExhaustedError):
                await asyncio.to_thread(checkout)
            assert not pool._waiters
            await asyncio.to_thread(checkout, slot)
            # The checkout above ended the reservation; a second one must not run without a slot.
            assert pool._slots_in_use == 0
            with pytest.raises(PoolExhaustedError):
                await asyncio.to_thread(checkout, slot)
        assert pool._slots_in_use == 0
        await asyncio.to_thread(checkout)

    pool = ConnectionPool(lambda: connect(database), max_size=1, acquire_timeout=0.05)
    try:
        asyncio.run(scenario(pool))
        assert pool._slots_in_use == 0
    finally:
        pool.close()


@pytest.mark.parametrize("handed_over", [False, True])
def test_cancelled_waiter_returns_its_place_and_its_slot(database, handed_over):
    async def scenario(pool: ConnectionPool) -> None:
        async def wait() -> None:
            async with pool.reserve():
                pytest.fail("a cancelled waiter got the slot")

        async with pool.reserve():
            waiter = asyncio.create_task(wait())
            await asyncio.sleep(0)
            assert len(pool._waiters) == 1
            if not handed_over:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                assert not pool._waiters
        if handed_over:
            # The slot is the waiter's now, but its task has not run since.
            assert pool._slots_in_use == 1 and not pool._waiters
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        assert pool._slots_in_use == 0

    pool = ConnectionPool(lambda: connect(database), max_size=1, acquire_timeout=5)
    try:
        asyncio.run(scenario(pool))
    finally:
        pool.close()


def test_task_cancelled_during_connect_keeps_its_slot_until_the_connection_closes(database):
    """`max_size` bounds live connections even when the event loop gives up a thread that still connects."""
    connecting, proceed = threading.Event(), threading.Event()

    def blocked_connect():
        connecting.set()
        assert proceed.wait(5)
        return connect(database)

    pool = ConnectionPool(blocked_connect, max_size=1, acquire_timeout=5)

    async def scenario() -> None:
        def checkout(slot: PoolSlot) -> None:
            with pool.acquire(slot):
                pass

        async def request() -> None:
            async with pool.reserve() as slot:
                await asyncio.to_thread(checkout, slot)

        task = asyncio.create_task(request())
        assert await asyncio.to_thread(connecting.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool._slots_in_use == 1
        proceed.set()
        async with pool.reserve():
            assert len(pool._idle) == 1

    try:
        asyncio.run(scenario())
        assert pool._slots_in_use == 0
    finally:
        proceed.set()
        pool.close()


def test_disconnected_event_stream_leaves_the_pool_queue(database, credentials):
    app = create_app(database, enabled=True, stream_poll=0.05, pool_max_size=1, pool_acquire_timeout=30)
    pool = app.state.db_pool
    with _running_app(app) as (port, tracker):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            client.request("GET", "/v1/events", headers={"Authorization": "Bearer " + credentials.operator})
            response = client.getresponse()
            assert response.status == 200
            with pool.acquire():
                deadline = time.monotonic() + 5
                while not pool._waiters:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                response.close()
                client.close()
                # The slot is still held, so only the disconnect can end this request.
                tracker.wait_completed(1)
                assert not pool._waiters
        assert pool._slots_in_use == 0


class _SocketFakeConn:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self.closed = False
        self.broken = False
        self._deadline: float | None = None
        self._statement_ms = 0
        self.info = type("Info", (), {"transaction_status": psycopg.pq.TransactionStatus.IDLE})()

    def fileno(self) -> int:
        return self._sock.fileno()

    def close(self) -> None:
        self.closed = True

    @contextmanager
    def io_timeout(self, seconds: float):
        yield


def test_pool_is_usable_handles_fd_above_fd_setsize():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard < 1040:
        pytest.skip(f"RLIMIT_NOFILE hard={hard} < 1040")
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, max(soft, 2048)), hard))
    fillers: list[int] = []
    try:
        while True:
            fd = os.open("/dev/null", os.O_RDONLY)
            fillers.append(fd)
            if fd >= 1030:
                break
        left, right = socket.socketpair()
        try:
            assert left.fileno() >= 1024
            pool = ConnectionPool(lambda: _SocketFakeConn(left), max_size=1, max_idle_seconds=60.0)  # type: ignore[arg-type,return-value]
            conn = _SocketFakeConn(left)
            now = time.monotonic()
            assert pool._is_usable(conn, now, now) is True  # type: ignore[arg-type]
            right.sendall(b"x")
            assert pool._is_usable(conn, now, now) is False  # type: ignore[arg-type]
            pool.close()
        finally:
            left.close()
            right.close()
    finally:
        for fd in fillers:
            os.close(fd)


def test_pool_close_wakes_blocked_thread_waiter_immediately():
    held = threading.Event()
    release = threading.Event()
    waiting = threading.Event()
    outcome: list[BaseException | None] = []
    elapsed: list[float] = []
    left, right = socket.socketpair()
    try:
        pool = ConnectionPool(lambda: _SocketFakeConn(left), max_size=1, acquire_timeout=5.0)  # type: ignore[arg-type,return-value]

        def holder() -> None:
            with pool.acquire():
                held.set()
                release.wait(timeout=5.0)

        def waiter() -> None:
            waiting.set()
            t0 = time.monotonic()
            try:
                with pool.acquire():
                    outcome.append(None)
            except BaseException as exc:
                outcome.append(exc)
            finally:
                elapsed.append(time.monotonic() - t0)

        t_holder = threading.Thread(target=holder)
        t_waiter = threading.Thread(target=waiter)
        t_holder.start()
        assert held.wait(timeout=5.0)
        t_waiter.start()
        assert waiting.wait(timeout=5.0)
        time.sleep(0.05)
        pool.close()
        t_waiter.join(timeout=1.0)
        assert not t_waiter.is_alive()
        assert len(outcome) == 1 and isinstance(outcome[0], PoolExhaustedError)
        assert "closed" in str(outcome[0])
        assert elapsed[0] < 1.0
        assert pool.slots_in_use == 1
        release.set()
        t_holder.join(timeout=5.0)
        assert pool.slots_in_use == 0
    finally:
        release.set()
        left.close()
        right.close()


def test_pool_close_wakes_blocked_async_waiter_immediately():
    held = threading.Event()
    release = threading.Event()
    left, right = socket.socketpair()
    try:
        pool = ConnectionPool(lambda: _SocketFakeConn(left), max_size=1, acquire_timeout=5.0)  # type: ignore[arg-type,return-value]

        def holder() -> None:
            with pool.acquire():
                held.set()
                release.wait(timeout=5.0)

        t_holder = threading.Thread(target=holder)
        t_holder.start()
        assert held.wait(timeout=5.0)

        async def wait_and_close() -> tuple[BaseException | None, float]:
            async def consumer() -> None:
                async with pool.reserve() as slot:
                    with pool.acquire(slot):
                        pass

            task = asyncio.create_task(consumer())
            await asyncio.sleep(0.05)
            t0 = time.monotonic()
            pool.close()
            try:
                await asyncio.wait_for(task, timeout=1.0)
                return None, time.monotonic() - t0
            except BaseException as exc:
                return exc, time.monotonic() - t0

        exc, took = asyncio.run(wait_and_close())
        assert isinstance(exc, PoolExhaustedError)
        assert "closed" in str(exc)
        assert took < 1.0
        assert pool.slots_in_use == 1
        release.set()
        t_holder.join(timeout=5.0)
        assert pool.slots_in_use == 0
    finally:
        release.set()
        left.close()
        right.close()
