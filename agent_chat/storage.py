"""Explicit migrations and bounded PostgreSQL connections, never implicit startup DDL."""

import asyncio
import contextlib
import select
import threading
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any, TypeVar

import psycopg
from psycopg.abc import PQGen
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from .contract import LOCK_TIMEOUT_MS, REQUEST_MARGIN_SECONDS
from .models import ChatError

RV = TypeVar("RV")

MIGRATIONS = (
    "001_core.sql", "002_coordination.sql", "003_harness_admission.sql", "004_session_titles.sql", "005_viewer.sql",
    "006_quotas.sql", "007_sender_receipts.sql", "008_direct_threads.sql", "009_pm_mark.sql",
    "010_quota_backfill.sql", "011_roles_and_work.sql", "012_session_model.sql",
    "013_delivery_attempts.sql", "014_antigravity_vibe_harness_admission.sql",
    "015_connection_key.sql", "016_open_harness_names.sql", "017_delivery_attempt_messages.sql",
    "018_connection_key_history_index.sql", "019_connection_key_owners.sql", "020_principal_quotas.sql",
    "021_instance_wake_ready.sql",
)

#: Digests a database can still hold from the migration bytes released before 0.1.1.
#:
#: That release scrubbed private identifiers from one comment line in each of these two files, so the
#: bytes changed while the executable SQL did not. A database initialized from the earlier bytes
#: records the earlier digest; accepting exactly these reviewed values lets it upgrade without
#: rewriting its history, and leaving them unrewritten lets the earlier release read it again.
#: Every other recorded value, including any other comment-only edit, still raises SCHEMA_MISMATCH.
LEGACY_DIGESTS: dict[int, frozenset[str]] = {
    9: frozenset({"39ba29970ae65754207d4ef985715aea1fad9c3b8b5b6cbe7789de7170ebb2ab"}),
    11: frozenset({"e4e5ea6f47acebb4d33b226651f613fdabe36ce443ac907c1a6066d3c15bda29"}),
}


#: Seconds a claim deadline keeps free below the session's lock limit, and the lock limit itself, are owned by
#: `agent_chat.contract` and imported by `storage.py`, `client.py` and `mcp/thin.py`, so the server admission budget
#: (`LOCK_TIMEOUT_MS / 1000 - REQUEST_MARGIN_SECONDS`) and client step stay coupled.
#: tests/agent_chat/test_request_deadline.py pins the production budget.
STATEMENT_TIMEOUT_MS = 5000
#: Client-side connect and TCP retransmission timeouts, plus margin above `statement_timeout` for client-side waits.
CONNECT_TIMEOUT_SECONDS = 3
TCP_USER_TIMEOUT_MS = 3000
IO_TIMEOUT_MARGIN_SECONDS = 1.0


class BoundedConnection(psycopg.Connection[dict[str, Any]]):
    """A connection that can carry one request deadline, which the code it serves checks with `deadline_spent`.

    PostgreSQL 16 has no transaction-wide timeout, and `lock_timeout` bounds each wait on its own, so a request that
    waits on several locks, in one statement or in several, can finish after its client gave it up. The deadline
    costs no query: it is taken from the lock limit this connection was given, and checked on the client.
    """

    _deadline: float | None = None
    _lock_ms: int = 0
    _statement_ms: int = 0
    _io_timeout: float | None = None

    @contextmanager
    def request_deadline(self, accepted: float) -> Generator[None, None, None]:
        """Carry a deadline in this block: `accepted` plus the session's lock limit, less `REQUEST_MARGIN_SECONDS`.
        `accepted` is a `time.monotonic()` reading taken when the request arrived. A lock limit of 0 (none) sets none.
        """
        lock_ms = self._lock_ms
        self._deadline = accepted + lock_ms / 1000 - REQUEST_MARGIN_SECONDS if lock_ms else None
        try:
            yield
        finally:
            self._deadline = None

    @contextmanager
    def io_timeout(self, seconds: float) -> Generator[None, None, None]:
        """Temporarily bound client-side database I/O waits on this connection."""
        previous = self._io_timeout
        self._io_timeout = seconds
        try:
            yield
        finally:
            self._io_timeout = previous

    def set_limits(self, lock_ms: int, statement_ms: int) -> None:
        """Set this session's lock and statement limits, and the request budget measured from them."""
        self.execute(
            "SELECT set_config('lock_timeout', %s, false), set_config('statement_timeout', %s, false)",
            (f"{lock_ms}ms", f"{statement_ms}ms"),
        )
        self._lock_ms = lock_ms
        self._statement_ms = statement_ms

    def wait(self, gen: PQGen[RV], interval: float = 0.1, timeout: float | None = None) -> RV:
        effective = self._io_timeout if timeout is None else timeout
        try:
            return super().wait(gen, interval=interval, timeout=effective)
        except psycopg.OperationalError:
            if not self.closed and self.pgconn.transaction_status == TransactionStatus.ACTIVE:
                with contextlib.suppress(Exception):
                    self.close()
            raise


def deadline_spent(db: psycopg.Connection[Any]) -> bool:
    """Whether `db` carries a request deadline that has passed. A connection without one never has."""
    deadline = db._deadline if isinstance(db, BoundedConnection) else None
    return deadline is not None and time.monotonic() >= deadline


def connect(dsn: str) -> BoundedConnection:
    db = BoundedConnection.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        tcp_user_timeout=TCP_USER_TIMEOUT_MS,
        keepalives=1,
        keepalives_idle=2,
        keepalives_interval=1,
        keepalives_count=3,
        options=(
            f"-c timezone=UTC -c statement_timeout={STATEMENT_TIMEOUT_MS} -c lock_timeout={LOCK_TIMEOUT_MS} "
            "-c idle_in_transaction_session_timeout=15000"
        ),
    )
    db._lock_ms = LOCK_TIMEOUT_MS
    db._statement_ms = STATEMENT_TIMEOUT_MS
    return db


def wrong_encoding(db: psycopg.Connection[Any]) -> str | None:
    """The encoding of a database that the service cannot use, else None. The server reports it at connect, so no
    statement runs. psycopg returns `text` as bytes under SQL_ASCII, and then every session is refused."""
    encoding = db.info.parameter_status("server_encoding")
    return None if encoding == "UTF8" else encoding or "unknown"


#: Bounds for the process-local PostgreSQL connection pool used by the HTTP API.
DEFAULT_POOL_MAX_SIZE = 16
DEFAULT_POOL_MAX_IDLE_SECONDS = 60.0
#: How long a request waits for a free slot. The wait spends the client's 3 s socket step, so 1 s returns the coded 503
#: with 2 s to spare. It also ends 1.25 s before the claim deadline (3 s less `REQUEST_MARGIN_SECONDS`), so a claim
#: that gets its slot at the last moment still has time for its admission.
DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS = 1.0


class PoolExhaustedError(psycopg.OperationalError):
    """Raised when all connection pool slots remain busy past acquire_timeout or the pool is closed."""


class PoolSlot:
    """One slot from `ConnectionPool.reserve`. Whoever claims it first, and only that caller, must free it."""

    def __init__(self) -> None:
        self._claimed = threading.Lock()

    def claim(self) -> bool:
        return self._claimed.acquire(blocking=False)


class _PoolWaiter:
    """One queued slot waiter. `closed` distinguishes close() wakeup from slot handover."""

    def __init__(self, notify: Callable[[], None]) -> None:
        self.notify = notify
        self.closed = False


def _close_quietly(db: BoundedConnection) -> None:
    with contextlib.suppress(Exception):
        db.close()


class ConnectionPool:
    """Bounded LIFO pool of PostgreSQL connections with lazy creation and zero-RT liveness checks.

    No connection is opened until the first `acquire()`, so service startup and `/healthz` stay independent of
    database availability. Checked-out connections are never shared across threads, and `max_size` bounds total
    live connections (active + idle): callers beyond `max_size` wait up to `acquire_timeout` seconds for a slot
    and then fail with `PoolExhaustedError` rather than opening unbounded connections.

    Threads and event-loop tasks wait in one first-come queue. A thread calls `acquire()`. A task waits in `reserve()`,
    which holds no thread, and then runs `acquire(slot)` in a worker thread.
    """

    def __init__(
        self,
        factory: Callable[[], BoundedConnection],
        *,
        max_size: int = DEFAULT_POOL_MAX_SIZE,
        max_idle_seconds: float = DEFAULT_POOL_MAX_IDLE_SECONDS,
        acquire_timeout: float = DEFAULT_POOL_ACQUIRE_TIMEOUT_SECONDS,
        on_timeout: Callable[[], None] = lambda: None,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be at least 1")
        if max_idle_seconds <= 0:
            raise ValueError("max_idle_seconds must be positive")
        if acquire_timeout <= 0:
            raise ValueError("acquire_timeout must be positive")
        self._factory = factory
        self._max_size = max_size
        self._max_idle_seconds = max_idle_seconds
        self._acquire_timeout = acquire_timeout
        self._on_timeout = on_timeout
        self._idle: list[tuple[BoundedConnection, float]] = []
        self._lock = threading.Lock()
        self._slots_in_use = 0
        self._waiters: deque[_PoolWaiter] = deque()
        self._closed = False

    def _is_usable(self, db: BoundedConnection, stored_at: float, now: float) -> bool:
        if now - stored_at > self._max_idle_seconds:
            return False
        if db.closed or db.broken:
            return False
        if db.info.transaction_status != TransactionStatus.IDLE:
            return False
        try:
            fd = db.fileno()
            if fd < 0:
                return False
            # An idle connection must have no unread bytes or socket error waiting; readable data means the server
            # sent EOF, Terminate or a fatal error while the connection sat idle. poll() avoids select()'s 1024-FD cap.
            poller = select.poll()
            poller.register(fd, select.POLLIN | select.POLLPRI | select.POLLERR | select.POLLHUP | select.POLLNVAL)
            events = poller.poll(0)
        except (OSError, ValueError):
            return False
        return not events

    def _sweep_expired_locked(self, now: float) -> list[BoundedConnection]:
        kept: list[tuple[BoundedConnection, float]] = []
        expired: list[BoundedConnection] = []
        for candidate, stored_at in self._idle:
            if now - stored_at > self._max_idle_seconds:
                expired.append(candidate)
            else:
                kept.append((candidate, stored_at))
        self._idle = kept
        return expired

    def _pop_idle(self, now: float) -> tuple[tuple[BoundedConnection, float] | None, list[BoundedConnection]]:
        with self._lock:
            if self._closed:
                raise PoolExhaustedError("connection pool closed")
            expired = self._sweep_expired_locked(now)
            if not self._idle:
                return None, expired
            return self._idle.pop(), expired

    def _release(self, db: BoundedConnection) -> None:
        now = time.monotonic()
        discard_db = False
        with self._lock:
            expired = self._sweep_expired_locked(now)
            if not self._closed and len(self._idle) < self._max_size:
                self._idle.append((db, now))
            else:
                discard_db = True
        for stale in expired:
            _close_quietly(stale)
        if discard_db:
            _close_quietly(db)

    @property
    def slots_in_use(self) -> int:
        return self._slots_in_use

    def _take_slot(self, waiter: _PoolWaiter) -> bool:
        """Take a free slot, or queue `waiter`, which is notified on handover or pool close."""
        with self._lock:
            if self._closed:
                raise PoolExhaustedError("connection pool closed")
            if self._slots_in_use < self._max_size:
                self._slots_in_use += 1
                return True
            self._waiters.append(waiter)
            return False

    def _free_slot(self) -> None:
        with self._lock:
            if not self._waiters:
                self._slots_in_use -= 1
                return
            waiter = self._waiters.popleft()
        waiter.notify()

    def _stop_waiting(self, waiter: _PoolWaiter) -> None:
        """Leave the queue, or pass on the slot that was handed over before the waiter could use it."""
        with self._lock:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
                return
            if waiter.closed:
                return
        self._free_slot()

    @asynccontextmanager
    async def reserve(self) -> AsyncGenerator[PoolSlot, None]:
        """Wait for a slot on the event loop and yield it for one `acquire(slot)`.

        `acquire` claims the slot as soon as its thread runs, so a task cancelled while that thread still connects
        cannot free the slot under it. If no `acquire` claimed it, this block frees it.
        """
        loop = asyncio.get_running_loop()
        granted = asyncio.Event()

        def wake() -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(granted.set)

        waiter = _PoolWaiter(wake)
        if not self._take_slot(waiter):
            try:
                async with asyncio.timeout(self._acquire_timeout):
                    await granted.wait()
                if waiter.closed:
                    raise PoolExhaustedError("connection pool closed")
            except TimeoutError:
                self._stop_waiting(waiter)
                self._on_timeout()
                raise PoolExhaustedError("connection pool exhausted") from None
            except BaseException:
                self._stop_waiting(waiter)
                raise
        slot = PoolSlot()
        try:
            yield slot
        finally:
            if slot.claim():
                self._free_slot()

    def _wait_in_thread(self) -> None:
        granted = threading.Event()
        waiter = _PoolWaiter(granted.set)
        if self._take_slot(waiter):
            return
        try:
            if not granted.wait(self._acquire_timeout):
                self._on_timeout()
                raise PoolExhaustedError("connection pool exhausted")
            if waiter.closed:
                raise PoolExhaustedError("connection pool closed")
        except BaseException:
            self._stop_waiting(waiter)
            raise

    @contextmanager
    def acquire(self, slot: PoolSlot | None = None) -> Generator[BoundedConnection, None, None]:
        """Check out a connection on the slot from `reserve`, or wait for a slot in this thread."""
        if slot is None:
            self._wait_in_thread()
        elif not slot.claim():
            raise PoolExhaustedError("connection pool slot already used or given up")
        db: BoundedConnection | None = None
        discard = False
        try:
            now = time.monotonic()
            while True:
                entry, expired = self._pop_idle(now)
                for stale in expired:
                    _close_quietly(stale)
                if entry is None:
                    break
                candidate, stored_at = entry
                if self._is_usable(candidate, stored_at, now):
                    db = candidate
                    break
                _close_quietly(candidate)
            if db is None:
                db = self._factory()

            io_limit = (
                db._statement_ms / 1000 + IO_TIMEOUT_MARGIN_SECONDS
                if db._statement_ms
                else STATEMENT_TIMEOUT_MS / 1000 + IO_TIMEOUT_MARGIN_SECONDS
            )
            try:
                with db.io_timeout(io_limit):
                    yield db
            except ChatError:
                # Normal domain refusal: any `db.transaction()` block already rolled back, and `transaction_status`
                # is still verified before reuse below.
                raise
            except BaseException:
                discard = True
                raise
        finally:
            try:
                if db is not None:
                    db._deadline = None
                    reusable = False
                    if not discard and not db.closed and not db.broken:
                        with contextlib.suppress(Exception):
                            reusable = db.info.transaction_status == TransactionStatus.IDLE
                    if reusable:
                        self._release(db)
                    else:
                        _close_quietly(db)
            finally:
                self._free_slot()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            stale = self._idle
            self._idle = []
            waiters = list(self._waiters)
            self._waiters.clear()
            for waiter in waiters:
                waiter.closed = True
        for waiter in waiters:
            waiter.notify()
        for db, _ in stale:
            _close_quietly(db)


_APPLIED = "SELECT version, digest FROM agent_chat.schema_migrations ORDER BY version"


def _digest_matches(version: int, recorded: str, expected: str) -> bool:
    """Whether a recorded digest is this release's bytes or one of its reviewed legacy values."""
    return recorded == expected or recorded in LEGACY_DIGESTS.get(version, frozenset())


@lru_cache(maxsize=8)
def _expected_digests(entries: tuple[tuple[str, int, int], ...], root: str) -> tuple[tuple[int, str], ...]:
    base = Path(root)
    return tuple(
        (version, sha256((base / name).read_bytes()).hexdigest())
        for version, (name, _, _) in enumerate(entries, 1)
    )


def schema_current(db: psycopg.Connection[dict[str, Any]]) -> bool:
    """Whether `event_clock` exists and every recorded migration version and digest matches this release."""
    base = Path(__file__).parent
    entries = tuple(
        (name, stat.st_mtime_ns, stat.st_size)
        for name in MIGRATIONS
        for stat in ((base / name).stat(),)
    )
    expected = _expected_digests(entries, str(base))
    applied = db.execute(
        """
        SELECT sm.version, sm.digest
        FROM agent_chat.event_clock ec
        JOIN agent_chat.schema_migrations sm ON true
        WHERE ec.singleton
        ORDER BY sm.version
        """
    ).fetchall()
    return bool(expected) and len(applied) == len(expected) and all(
        row["version"] == version and _digest_matches(version, row["digest"], digest)
        for row, (version, digest) in zip(applied, expected, strict=True)
    )


def review_lines(pending: list[dict[str, Any]]) -> list[str]:
    """The lines an operator reads before an apply: one per pending migration, in apply order."""
    return [f"{entry['version']} {entry['name']} sha256={entry['digest']}" for entry in pending]


def review_digest(pending: list[dict[str, Any]]) -> str:
    """The reviewed digest: sha256 over the `review_lines`, each followed by a newline.

    `migrate --check` prints it and `migrate --reviewed` compares against it, so both paths share this one function.
    """
    return sha256("".join(line + "\n" for line in review_lines(pending)).encode()).hexdigest()


def migrate(
    db: psycopg.Connection[dict[str, Any]], *, check: bool = False, reviewed: str | None = None
) -> list[dict[str, Any]]:
    """Apply the pending migrations and return them as `{version, name, digest}`.

    `check` takes the same lock and runs the same prefix check, runs no DDL (not even the bookkeeping table) and
    rolls the transaction back, so an operator can see what an apply would run before it does.

    `reviewed` binds the run to what the operator read: under the lock, after the prefix check and before any DDL,
    the `review_digest` of the pending set must equal it, else `ChatError("REVIEW_MISMATCH")` rolls back with no
    DDL run. An empty pending set has a digest too, so a digest that no longer matches nothing pending also refuses.

    A recorded digest is accepted when it matches this release's bytes or one of the reviewed
    `LEGACY_DIGESTS` for that version; the check never rewrites the ledger, so the database stays
    readable by the release that recorded it.
    """
    sources = [Path(__file__).with_name(name).read_bytes() for name in MIGRATIONS]
    expected: list[dict[str, Any]] = [
        {"version": version, "name": name, "digest": sha256(source).hexdigest()}
        for version, (name, source) in enumerate(zip(MIGRATIONS, sources, strict=True), 1)
    ]
    with db.transaction(force_rollback=check):
        # Migration serialization is separate from the event clock, which does not exist yet.
        db.execute("SELECT pg_advisory_xact_lock(617204831095)")
        present = db.execute("SELECT to_regclass('agent_chat.schema_migrations') AS name").fetchone()
        applied = db.execute(_APPLIED).fetchall() if present and present["name"] else []
        if len(applied) > len(expected) or any(
            row["version"] != want["version"] or not _digest_matches(want["version"], row["digest"], want["digest"])
            for row, want in zip(applied, expected, strict=False)
        ):
            raise ChatError("SCHEMA_MISMATCH")
        pending = expected[len(applied) :]
        if reviewed is not None and review_digest(pending) != reviewed:
            raise ChatError("REVIEW_MISMATCH")
        if not check:
            db.execute("CREATE SCHEMA IF NOT EXISTS agent_chat")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_chat.schema_migrations (
                version integer PRIMARY KEY, digest text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
            for entry, source in zip(pending, sources[len(applied) :], strict=True):
                db.execute(source)
                db.execute(
                    "INSERT INTO agent_chat.schema_migrations(version, digest) VALUES (%s, %s)",
                    (entry["version"], entry["digest"]),
                )
    return pending
