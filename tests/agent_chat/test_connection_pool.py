"""PostgreSQL connection pooling in the HTTP API."""

from __future__ import annotations

import json
import os
import signal
import socket
import time
from contextlib import closing
from http.client import HTTPConnection
from threading import Thread
from uuid import uuid4

import psycopg
import pytest
import uvicorn
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agent_chat import api
from agent_chat.api import create_app
from agent_chat.models import ChatError
from agent_chat.storage import ConnectionPool, connect, migrate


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


def test_pool_respects_max_size_and_idle_expiry(database):
    pool = ConnectionPool(lambda: connect(database), max_size=1, max_idle_seconds=0.05)
    try:
        with pool.acquire() as first:
            first_pid = _backend_pid(first)
            with pool.acquire() as second:
                second_pid = _backend_pid(second)
                assert second_pid != first_pid
            # `second` was released first into the 1-slot pool; `first` overflows and closes.
        assert len(pool._idle) == 1
        with pool.acquire() as third:
            assert _backend_pid(third) == second_pid

        time.sleep(0.08)
        with pool.acquire() as after_expiry:
            assert _backend_pid(after_expiry) != second_pid
            assert _backend_pid(after_expiry) != first_pid
    finally:
        pool.close()


def test_pool_sweeps_expired_older_entries_during_lifo_reuse(database):
    pool = ConnectionPool(lambda: connect(database), max_size=4, max_idle_seconds=0.12)
    try:
        older_cm = pool.acquire()
        older = older_cm.__enter__()
        newer_cm = pool.acquire()
        newer = newer_cm.__enter__()
        newer_pid = _backend_pid(newer)

        older_cm.__exit__(None, None, None)
        time.sleep(0.07)
        newer_cm.__exit__(None, None, None)
        assert len(pool._idle) == 2

        time.sleep(0.07)
        # `older` is now past max_idle_seconds (~0.14s > 0.12s) while `newer` is still fresh (~0.07s).
        with pool.acquire() as reused:
            assert _backend_pid(reused) == newer_pid
            assert older.closed
            assert len(pool._idle) == 0
    finally:
        pool.close()


def test_pool_bounds_stalled_write_and_discards_without_replay(database, db):
    pool = ConnectionPool(lambda: connect(database), max_size=2, max_idle_seconds=60.0)
    try:
        with pool.acquire() as warm:
            pid = _backend_pid(warm)

        os.kill(pid, signal.SIGSTOP)
        try:
            started = time.monotonic()
            with pytest.raises(psycopg.OperationalError):
                with pool.acquire() as conn:
                    with conn.io_timeout(0.2):
                        conn.execute("UPDATE agent_chat.event_clock SET position = position WHERE singleton")
            elapsed = time.monotonic() - started
            assert elapsed < 2.0
            assert conn.closed
            assert len(pool._idle) == 0
        finally:
            os.kill(pid, signal.SIGCONT)

        with pool.acquire() as fresh:
            assert _backend_pid(fresh) != pid
    finally:
        pool.close()


def test_readyz_bounds_stalled_pooled_backend_and_recovers(database, db):
    app = create_app(database, enabled=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_config=None,
                access_log=False,
                lifespan="on",
                ws="none",
                proxy_headers=False,
                timeout_graceful_shutdown=3,
            )
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)

            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/readyz")
                resp = client.getresponse()
                assert resp.status == 200
                resp.read()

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

            assert len(app.state.db_pool._idle) == 1
            assert app.state.db_pool._idle[0][0].info.backend_pid != stalled_pid
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive()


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
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            port = listener.getsockname()[1]
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    log_config=None,
                    access_log=False,
                    lifespan="on",
                    ws="none",
                    proxy_headers=False,
                    timeout_graceful_shutdown=3,
                )
            )
            thread = Thread(target=server.run, kwargs={"sockets": [listener]})
            thread.start()
            try:
                deadline = time.monotonic() + 5.0
                while not server.started:
                    assert thread.is_alive() and time.monotonic() < deadline
                    time.sleep(0.01)

                with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                    client.request("GET", "/readyz")
                    response = client.getresponse()
                    assert response.status == 200
                    response.read()
                assert len(app.state.db_pool._idle) == 1
            finally:
                server.should_exit = True
                thread.join(timeout=8)
                assert not thread.is_alive()

        assert len(app.state.db_pool._idle) == 0
        with connect(postgres_cluster) as admin:
            active = admin.execute(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE datname = %s", (name,)
            ).fetchone()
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

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                log_config=None,
                access_log=False,
                lifespan="on",
                ws="none",
                proxy_headers=False,
                timeout_graceful_shutdown=3,
            )
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)

            # /healthz touches no database connection.
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/healthz")
                resp = client.getresponse()
                assert resp.status == 200
                resp.read()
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
            assert len(opened) == 1

            # An SSE stream polling multiple times reuses the same pooled connection without opening a new one.
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("GET", "/v1/events", headers={"Authorization": "Bearer " + credentials.operator})
                resp = client.getresponse()
                assert resp.status == 200
                resp.read()
            assert len(opened) == 1
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive()
