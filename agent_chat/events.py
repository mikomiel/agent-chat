"""Clock-first mutations share one allocator; no transport or model work occurs here."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg import Connection

from .models import ChatError

_EXCLUSIVE = "SELECT position, retained_floor FROM agent_chat.event_clock WHERE singleton FOR UPDATE"


def lock(db: Connection[dict[str, Any]]) -> dict[str, Any]:
    """Hold the clock exclusively. Every event-writing mutation takes this before any other row lock."""
    row = db.execute(_EXCLUSIVE).fetchone()
    if row is None:
        raise ChatError("SCHEMA_MISMATCH")
    return row


def append_many(
    db: Connection[dict[str, Any]], items: Sequence[tuple[UUID, str, UUID | None, UUID | None, str | None]]
) -> None:
    """Append events `(room, kind, message, session, state_key)` in the given order with contiguous positions.

    One statement allocates the positions and inserts the rows. The caller holds the clock before authorization and
    all other row locks.
    """
    if not items:
        return
    count = len(items)
    db.execute(
        """
        WITH batch AS (
            SELECT ord, room_id, kind, message_id, session_id, state_key
            FROM unnest(%s::uuid[], %s::text[], %s::uuid[], %s::uuid[], %s::text[])
                 WITH ORDINALITY AS item(room_id, kind, message_id, session_id, state_key, ord)
        ), clock AS (
            UPDATE agent_chat.event_clock SET position = position + %s WHERE singleton RETURNING position - %s AS base
        ) INSERT INTO agent_chat.events(position, room_id, kind, message_id, session_id, state_key)
          SELECT clock.base + batch.ord, batch.room_id, batch.kind, batch.message_id, batch.session_id, batch.state_key
          FROM clock CROSS JOIN batch ORDER BY batch.ord
    """,
        (
            [item[0] for item in items],
            [item[1] for item in items],
            [item[2] for item in items],
            [item[3] for item in items],
            [item[4] for item in items],
            count,
            count,
        ),
    )


def append(
    db: Connection[dict[str, Any]],
    room: UUID,
    kind: str,
    message: UUID | None = None,
    session: UUID | None = None,
    state_key: str | None = None,
) -> None:
    append_many(db, ((room, kind, message, session, state_key),))
