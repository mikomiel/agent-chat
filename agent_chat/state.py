"""Room state: the latest observed value per key, written only by an authenticated producer.

The value is untrusted observation data, never an instruction or a grant. The table owns it; an event only
invalidates a reader's view. The server clock stamps every time, so a producer's clock is never used.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.errors import CheckViolation
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from . import events
from .auth import authorize_room, lock_producer, require_current
from .models import Actor, ChatError, ProducerActor, StateEntry, StateUpsert


def _namespace(actor: ProducerActor, entries: Sequence[StateEntry]) -> None:
    prefix = f"{actor.producer}:{actor.host}:"
    resource = f"resource:{actor.host}:"
    for entry in entries:
        if actor.producer == "validation-lease" and (
            entry.state_key not in {prefix + name for name in ("leaf", "c1", "shared")}
            or entry.ref_key not in (None, resource + "ci-validation")
        ):
            raise ChatError("STATE_KEY_FORBIDDEN")
        if not entry.state_key.startswith(prefix) or (
            entry.ref_key is not None and not entry.ref_key.startswith(resource)
        ):
            raise ChatError("STATE_KEY_FORBIDDEN")


def _now(db: Connection[dict[str, Any]]) -> datetime:
    row = db.execute("SELECT clock_timestamp() AS now").fetchone()
    assert row is not None
    return row["now"]


def _lock_entry(
    db: Connection[dict[str, Any]], actor: ProducerActor, room: UUID, entry: StateEntry, value: Jsonb
) -> dict[str, Any] | None:
    """Lock one state row and compare it with the request. The database compares the jsonb, never Python."""
    return db.execute(
        """
        SELECT value = %s AS same_value, ref_key IS NOT DISTINCT FROM %s AS same_ref,
               producer_principal_id = %s AS same_producer, expires_at
        FROM agent_chat.room_state WHERE room_id = %s AND state_key = %s FOR UPDATE
    """,
        (value, entry.ref_key, actor.principal_id, room, entry.state_key),
    ).fetchone()


def _unchanged(previous: dict[str, Any]) -> bool:
    return bool(previous["same_value"] and previous["same_ref"] and previous["same_producer"])


def _try_silent_refresh(
    db: Connection[dict[str, Any]], actor: ProducerActor, room: UUID, entries: list[StateEntry]
) -> dict[str, Any] | None:
    """Refresh a batch whose every entry is an identical value on a fresh row, without the event clock.

    A silent refresh appends no event, so it needs no clock. It locks the same rows in the same order as the
    clock-first path (producer, grant, then `room_state` by key), so the two cannot deadlock. Anything else, a new
    key, a change, a different credential or a row that expired, returns `None` having written nothing, and the
    caller runs the clock-first path.
    """
    with db.transaction():
        actor = lock_producer(db, actor, room)
        _namespace(actor, entries)
        locked: list[tuple[StateEntry, dict[str, Any]]] = []
        for entry in entries:
            previous = _lock_entry(db, actor, room, entry, Jsonb(entry.value))
            if previous is None or not _unchanged(previous):
                return None
            locked.append((entry, previous))
        # Read after every row lock: a wait on a row cannot leave the freshness check or the stamp behind it.
        observed = _now(db)
        if any(previous["expires_at"] <= observed for _, previous in locked):
            return None
        results: list[dict[str, Any]] = []
        for entry, _previous in locked:
            expires = observed + timedelta(seconds=entry.ttl_seconds)
            db.execute(
                """
                UPDATE agent_chat.room_state SET observed_at = %s, expires_at = %s
                WHERE room_id = %s AND state_key = %s
            """,
                (observed, expires, room, entry.state_key),
            )
            results.append(
                {"state_key": entry.state_key, "changed": False, "observed_at": observed, "expires_at": expires}
            )
        return {"entries": results}


def upsert(db: Connection[dict[str, Any]], actor: ProducerActor, room: UUID, request: StateUpsert) -> dict[str, Any]:
    entries = sorted(request.entries, key=lambda item: item.state_key)
    try:
        # Only a top-level call may try the clockless path: inside a caller's transaction the rows it locks would
        # be held past a return of `None`, and the clock-first path would then take the clock after them.
        if db.info.transaction_status == TransactionStatus.IDLE:
            refreshed = _try_silent_refresh(db, actor, room, entries)
            if refreshed is not None:
                return refreshed
        with db.transaction():
            events.lock(db)
            actor = lock_producer(db, actor, room)
            # The whole batch is refused before any row is written.
            _namespace(actor, entries)
            # Lock every row before the one reading that stamps the batch, so a wait on a row cannot leave the
            # stamp behind a concurrent refresh, and no entry's expiry can exceed its own observation by more than
            # its TTL.
            locked: list[tuple[StateEntry, Jsonb, dict[str, Any] | None]] = []
            for entry in entries:
                value = Jsonb(entry.value)
                locked.append((entry, value, _lock_entry(db, actor, room, entry, value)))
            observed = _now(db)
            results: list[dict[str, Any]] = []
            for entry, value, previous in locked:
                expires = observed + timedelta(seconds=entry.ttl_seconds)
                # A new key, a changed value or ref_key, a different credential, or a return from stale is a
                # change. Only an identical value on a fresh row is a silent refresh.
                changed = previous is None or not _unchanged(previous) or previous["expires_at"] <= observed
                if previous is None:
                    db.execute(
                        """
                        INSERT INTO agent_chat.room_state(room_id, state_key, ref_key, value, producer_principal_id,
                                                          changed_at, observed_at, expires_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                        (room, entry.state_key, entry.ref_key, value, actor.principal_id, observed, observed, expires),
                    )
                elif changed:
                    db.execute(
                        """
                        UPDATE agent_chat.room_state
                        SET ref_key = %s, value = %s, producer_principal_id = %s,
                            changed_at = %s, observed_at = %s, expires_at = %s
                        WHERE room_id = %s AND state_key = %s
                    """,
                        (entry.ref_key, value, actor.principal_id, observed, observed, expires, room, entry.state_key),
                    )
                else:
                    db.execute(
                        """
                        UPDATE agent_chat.room_state SET observed_at = %s, expires_at = %s
                        WHERE room_id = %s AND state_key = %s
                    """,
                        (observed, expires, room, entry.state_key),
                    )
                if changed:
                    events.append(db, room, "state", state_key=entry.state_key)
                results.append(
                    {"state_key": entry.state_key, "changed": changed, "observed_at": observed, "expires_at": expires}
                )
            return {"entries": results}
    except CheckViolation:
        # A value the model's size estimate admitted but the database's jsonb text form refused.
        raise ChatError("INVALID_REQUEST") from None


def read(
    db: Connection[dict[str, Any]],
    actor: Actor,
    room: UUID,
    ref_key: str | None = None,
    after_key: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Staleness, age and remaining lifetime are computed here, on the server clock, from one reading."""
    if not 1 <= limit <= 100:
        raise ChatError("INVALID_REQUEST")
    with db.transaction():
        access = authorize_room(db, actor, room, read=True, by_grant=True)
        clock = db.execute("SELECT clock_timestamp() AS now").fetchone()
        assert clock is not None
        rows = db.execute(
            """
            SELECT s.state_key, s.ref_key, s.value, p.host, p.producer, s.changed_at, s.observed_at, s.expires_at,
                   GREATEST(0, floor(extract(epoch FROM s.expires_at - %(now)s)))::integer AS expires_in_seconds,
                   GREATEST(0, floor(extract(epoch FROM %(now)s - s.observed_at)))::integer AS age_seconds,
                   CASE WHEN p.revoked THEN 'revoked' WHEN s.expires_at <= %(now)s THEN 'expired' END AS stale_reason
            FROM agent_chat.room_state s JOIN agent_chat.principals p ON p.id = s.producer_principal_id
            WHERE s.room_id = %(room)s AND (%(ref)s::text IS NULL OR s.ref_key = %(ref)s)
              AND (%(after)s::text IS NULL OR s.state_key > %(after)s)
            ORDER BY s.state_key LIMIT %(limit)s
        """,
            {"now": clock["now"], "room": room, "ref": ref_key, "after": after_key, "limit": limit + 1},
        ).fetchall()
        # Credential expiry can pass during the wait for the authorization locks or the read itself.
        require_current(db, actor, access)
        page = rows[:limit]
        entries = []
        for row in page:
            producer = {"host": row.pop("host"), "producer": row.pop("producer")}
            entries.append({**row, "producer": producer, "stale": row["stale_reason"] is not None})
        return {
            "server_time": clock["now"],
            "entries": entries,
            "next_key": page[-1]["state_key"] if len(rows) > limit else None,
        }
