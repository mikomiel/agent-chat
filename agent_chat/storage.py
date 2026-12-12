"""Explicit migrations and bounded PostgreSQL connections, never implicit startup DDL."""

import contextlib
import select
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from .models import ChatError

MIGRATIONS = (
    "001_core.sql", "002_coordination.sql", "003_harness_admission.sql", "004_session_titles.sql", "005_viewer.sql",
    "006_quotas.sql", "007_sender_receipts.sql", "008_direct_threads.sql", "009_pm_mark.sql",
    "010_quota_backfill.sql", "011_roles_and_work.sql", "012_session_model.sql",
    "013_delivery_attempts.sql",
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


#: Seconds a claim deadline keeps free below the session's lock limit, for what follows its last check: RELEASE and
#: COMMIT, two round trips that wait on no lock, the response and its transport, and the request's own transit before
#: it was accepted. Production's 3 s lock limit equals the CLI's 3 s socket step (`agent_chat/client.py`), so an
#: admission that passes the check at most 2.25 s after the claim was accepted leaves 0.75 s for those, and only a
#: commit, response and transit slower than that together still land after the client gave the claim up (issue
#: #177). The two values are coupled only by this comment: raising the lock limit in `connect`, or lowering the
#: client step, moves the deadline to or past the client step and reopens #177.
#: tests/agent_chat/test_request_deadline.py pins the production budget.
REQUEST_MARGIN_SECONDS = 0.75

#: The session limits `connect` sets. A request deadline is measured from the lock limit.
LOCK_TIMEOUT_MS = 3000
STATEMENT_TIMEOUT_MS = 5000


class BoundedConnection(psycopg.Connection[dict[str, Any]]):
    """A connection that can carry one request deadline, which the code it serves checks with `deadline_spent`.

    PostgreSQL 16 has no transaction-wide timeout, and `lock_timeout` bounds each wait on its own, so a request that
    waits on several locks, in one statement or in several, can finish after its client gave it up. The deadline
    costs no query: it is taken from the lock limit this connection was given, and checked on the client.
    """

    _deadline: float | None = None
    _lock_ms: int = 0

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

    def set_limits(self, lock_ms: int, statement_ms: int) -> None:
        """Set this session's lock and statement limits, and the request budget measured from them."""
        self.execute(
            "SELECT set_config('lock_timeout', %s, false), set_config('statement_timeout', %s, false)",
            (f"{lock_ms}ms", f"{statement_ms}ms"),
        )
        self._lock_ms = lock_ms


def deadline_spent(db: psycopg.Connection[Any]) -> bool:
    """Whether `db` carries a request deadline that has passed. A connection without one never has."""
    deadline = db._deadline if isinstance(db, BoundedConnection) else None
    return deadline is not None and time.monotonic() >= deadline


def connect(dsn: str) -> BoundedConnection:
    db = BoundedConnection.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=3,
        options=(
            f"-c timezone=UTC -c statement_timeout={STATEMENT_TIMEOUT_MS} -c lock_timeout={LOCK_TIMEOUT_MS} "
            "-c idle_in_transaction_session_timeout=15000"
        ),
    )
    db._lock_ms = LOCK_TIMEOUT_MS
    return db


#: Bounds for the process-local idle PostgreSQL connection pool used by the HTTP API.
DEFAULT_POOL_MAX_SIZE = 16
DEFAULT_POOL_MAX_IDLE_SECONDS = 60.0


def _close_quietly(db: BoundedConnection) -> None:
    with contextlib.suppress(Exception):
        db.close()


class ConnectionPool:
    """Bounded LIFO pool of idle PostgreSQL connections with lazy creation and zero-RT liveness checks.

    No connection is opened until the first `acquire()`, so service startup and `/healthz` stay independent of
    database availability. Checked-out connections are never shared across threads; overflow beyond `max_size`
    opens a fresh connection and closes it on release rather than blocking callers.
    """

    def __init__(
        self,
        factory: Callable[[], BoundedConnection],
        *,
        max_size: int = DEFAULT_POOL_MAX_SIZE,
        max_idle_seconds: float = DEFAULT_POOL_MAX_IDLE_SECONDS,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be at least 1")
        if max_idle_seconds <= 0:
            raise ValueError("max_idle_seconds must be positive")
        self._factory = factory
        self._max_size = max_size
        self._max_idle_seconds = max_idle_seconds
        self._idle: list[tuple[BoundedConnection, float]] = []
        self._lock = threading.Lock()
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
            # sent EOF, Terminate or a fatal error while the connection sat idle.
            readable, _, errored = select.select([fd], [], [fd], 0)
        except (OSError, ValueError):
            return False
        return not (readable or errored)

    def _pop_idle(self) -> tuple[BoundedConnection, float] | None:
        with self._lock:
            if not self._idle:
                return None
            return self._idle.pop()

    def _release(self, db: BoundedConnection) -> None:
        with self._lock:
            if not self._closed and len(self._idle) < self._max_size:
                self._idle.append((db, time.monotonic()))
                return
        _close_quietly(db)

    @contextmanager
    def acquire(self) -> Generator[BoundedConnection, None, None]:
        db: BoundedConnection | None = None
        now = time.monotonic()
        while (entry := self._pop_idle()) is not None:
            candidate, stored_at = entry
            if self._is_usable(candidate, stored_at, now):
                db = candidate
                break
            _close_quietly(candidate)
        if db is None:
            db = self._factory()

        discard = False
        try:
            yield db
        except ChatError:
            # Normal domain refusal: any `db.transaction()` block already rolled back, and `transaction_status`
            # is still verified before reuse below.
            raise
        except BaseException:
            discard = True
            raise
        finally:
            db._deadline = None
            if (
                not discard
                and not db.closed
                and not db.broken
                and db.info.transaction_status == TransactionStatus.IDLE
            ):
                self._release(db)
            else:
                _close_quietly(db)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            stale = self._idle
            self._idle = []
        for db, _ in stale:
            _close_quietly(db)


_APPLIED = "SELECT version, digest FROM agent_chat.schema_migrations ORDER BY version"


def _digest_matches(version: int, recorded: str, expected: str) -> bool:
    """Whether a recorded digest is this release's bytes or one of its reviewed legacy values."""
    return recorded == expected or recorded in LEGACY_DIGESTS.get(version, frozenset())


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
