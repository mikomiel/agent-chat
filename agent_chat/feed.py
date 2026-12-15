"""Bounded history/event reads against single-statement MVCC snapshots of the event clock."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import Connection

from . import receipts
from .auth import authorize_room, lock_actor, require_current
from .models import ROLE_FILTER_STAMPS, Actor, ChatError
from .rooms import visible


def message_view(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    # The stored role is a fact about the sender at publication; it is shown under `sender` only when set.
    role = result.pop("sender_role", None)
    result["sender"] = {
        "principal_id": result.pop("sender_principal_id"),
        "session_id": result.pop("sender_session_id"),
        **{key: result.pop(f"sender_{key}") for key in ("title", "harness", "host", "native_session_id")
           if f"sender_{key}" in result},
        **({} if role is None else {"role": role}),
    }
    return result


def _check_cursor(after: int, clock: dict[str, Any]) -> None:
    if after < clock["retained_floor"]:
        raise ChatError("CURSOR_EXPIRED")
    if after > clock["position"]:
        raise ChatError("INVALID_CURSOR")


_HISTORY_HEAD = """
    WITH instant AS MATERIALIZED (
        SELECT clock_timestamp() AS now
    ), clock AS (
        SELECT position, retained_floor FROM agent_chat.event_clock WHERE singleton
    ), page AS MATERIALIZED (
        SELECT e.position, m.id, m.id AS receipt_message_id, m.room_id, m.thread_id, m.reply_to, m.body, m.kind,
               m.sender_principal_id, m.sender_session_id, m.sender_role, m.created_at,
               sender.title AS sender_title, sender.native_session_id AS sender_native_session_id,
               principal.harness AS sender_harness, principal.host AS sender_host,
               t.ref_key AS thread_ref_key, t.resolved_at AS thread_resolved_at,
               ARRAY(SELECT r.session_id FROM agent_chat.recipients r
                     WHERE r.message_id = m.id ORDER BY r.session_id) AS recipients
        FROM clock CROSS JOIN instant
        JOIN agent_chat.events e ON e.kind = 'message' AND e.room_id = %(room)s
         AND e.position > COALESCE(%(after)s::bigint, clock.retained_floor)
         AND e.position < %(before)s::bigint
         AND e.position <= clock.position
        JOIN agent_chat.messages m ON m.id = e.message_id
        JOIN agent_chat.threads t ON t.id = m.thread_id
        LEFT JOIN agent_chat.sessions sender ON sender.id = m.sender_session_id
        JOIN agent_chat.principals principal ON principal.id = m.sender_principal_id
        WHERE COALESCE(%(after)s::bigint, clock.retained_floor) BETWEEN clock.retained_floor AND clock.position
          AND m.body IS NOT NULL AND m.expires_at > instant.now
          AND (%(thread)s::uuid IS NULL OR m.thread_id = %(thread)s)
          AND (%(ref_key)s::text IS NULL OR t.ref_key = %(ref_key)s)
          AND (%(sender_role)s::text IS NULL OR m.sender_role = %(sender_role)s)
"""
_HISTORY_TAIL = (
    """
    ),
"""
    + receipts.RECEIPT_MAP_CTE_SQL
    + """
    SELECT clock.position AS clock_position, clock.retained_floor AS clock_retained_floor,
           page.*, COALESCE(receipt_map.receipts, '[]'::jsonb) AS receipts
    FROM clock
    LEFT JOIN page ON true
    LEFT JOIN receipt_map ON receipt_map.message_id = page.receipt_message_id
"""
)
_OLDEST_FIRST = _HISTORY_HEAD + " ORDER BY e.position LIMIT %(limit)s" + _HISTORY_TAIL + " ORDER BY page.position"
_NEWEST_FIRST = (
    _HISTORY_HEAD + " ORDER BY e.position DESC LIMIT %(limit)s" + _HISTORY_TAIL + " ORDER BY page.position DESC"
)
_EVENTS = (
    """
    WITH instant AS MATERIALIZED (
        SELECT clock_timestamp() AS now
    ), clock AS (
        SELECT position, retained_floor FROM agent_chat.event_clock WHERE singleton
    ), page AS MATERIALIZED (
        SELECT e.position, e.kind AS event_kind, e.room_id AS event_room, e.message_id,
               e.message_id AS receipt_message_id, e.session_id AS event_session,
               CASE WHEN EXISTS (
                   SELECT 1 FROM agent_chat.memberships member
                   JOIN agent_chat.principal_rooms grant_row ON grant_row.room_id = member.room_id
                   JOIN agent_chat.principals principal ON principal.id = grant_row.principal_id
                   WHERE member.session_id = s.id AND member.room_id = e.room_id
                     AND grant_row.principal_id = s.principal_id AND NOT principal.revoked
               ) THEN s.muted END AS current_muted,
               e.state_key AS event_state_key, state.ref_key AS state_ref_key,
               t.ref_key AS thread_ref_key, t.resolved_at AS thread_resolved_at,
               m.id, m.room_id, m.thread_id, m.reply_to, m.kind,
               CASE WHEN m.expires_at > instant.now THEN m.body ELSE NULL END AS body,
               m.sender_principal_id, m.sender_session_id, m.sender_role, m.created_at,
               sender.title AS sender_title, sender.native_session_id AS sender_native_session_id,
               principal.harness AS sender_harness, principal.host AS sender_host,
               ARRAY(SELECT r.session_id FROM agent_chat.recipients r
                     WHERE r.message_id = m.id ORDER BY r.session_id) AS recipients
        FROM clock CROSS JOIN instant
        JOIN agent_chat.events e ON e.room_id = ANY(%(allowed)s::uuid[])
         AND e.position > %(after)s::bigint AND e.position <= clock.position
        LEFT JOIN agent_chat.messages m ON m.id = e.message_id
        LEFT JOIN agent_chat.sessions s ON s.id = e.session_id
        LEFT JOIN agent_chat.sessions sender ON sender.id = m.sender_session_id
        LEFT JOIN agent_chat.principals principal ON principal.id = m.sender_principal_id
        LEFT JOIN agent_chat.threads t ON t.id = m.thread_id
        LEFT JOIN agent_chat.room_state state ON state.room_id = e.room_id AND state.state_key = e.state_key
        WHERE %(after)s::bigint BETWEEN clock.retained_floor AND clock.position
        ORDER BY e.position LIMIT %(limit)s
    ),
"""
    + receipts.RECEIPT_MAP_CTE_SQL
    + """
    SELECT clock.position AS clock_position, clock.retained_floor AS clock_retained_floor,
           page.*, COALESCE(receipt_map.receipts, '[]'::jsonb) AS receipts
    FROM clock
    LEFT JOIN page ON true
    LEFT JOIN receipt_map ON receipt_map.message_id = page.receipt_message_id
    ORDER BY page.position
"""
)
_SNAPSHOT_META_KEYS = ("clock_position", "clock_retained_floor", "receipt_message_id")
_MIN_BIGINT = -(1 << 63)
_NO_UPPER_BOUND = 9223372036854775807
EVENT_PAGE = 16


def history(
    db: Connection[dict[str, Any]],
    actor: Actor,
    room: UUID,
    after: int | None = None,
    limit: int = 100,
    thread: UUID | None = None,
    before: int | None = None,
    ref_key: str | None = None,
    sender_role: str | None = None,
) -> dict[str, Any]:
    """Forward pages start at `after` (default: the retained floor). A `before` page holds the newest
    messages below that cursor, in commit order; a cursor above the clock reads the newest page. `sender_role`
    keeps only the messages the service stamped with that role."""
    exclusive = (after is not None and before is not None) or (thread is not None and ref_key is not None)
    if not 1 <= limit <= 100 or exclusive:
        raise ChatError("INVALID_REQUEST")
    stamp = None
    if sender_role is not None:
        stamp = ROLE_FILTER_STAMPS.get(sender_role)
        if stamp is None:
            raise ChatError("INVALID_REQUEST")
    with db.transaction():
        access = authorize_room(db, actor, room, read=True)
        if after is not None:
            if after < _MIN_BIGINT:
                raise ChatError("CURSOR_EXPIRED")
            if after > _NO_UPPER_BOUND:
                raise ChatError("INVALID_CURSOR")
        if before is not None and (before < _MIN_BIGINT or before > _NO_UPPER_BOUND):
            raise ChatError("INVALID_CURSOR")
        # Every event writer holds `event_clock` exclusively until commit, so reading `event_clock` and `events`
        # inside one SQL statement sees a gap-free MVCC snapshot without locking `event_clock` (#176).
        rows = db.execute(
            _OLDEST_FIRST if before is None else _NEWEST_FIRST,
            {
                "room": room,
                "after": after,
                "before": _NO_UPPER_BOUND if before is None else before,
                "thread": thread,
                "ref_key": ref_key,
                "sender_role": stamp,
                "limit": limit + 1,
            },
        ).fetchall()
        # Fence against time-based expiry between authorization and the payload snapshot while locks are still held.
        require_current(db, actor, access)
        if not rows:
            raise ChatError("SCHEMA_MISMATCH")
        clock = {"position": rows[0]["clock_position"], "retained_floor": rows[0]["clock_retained_floor"]}
        start = clock["retained_floor"] if after is None else after
        _check_cursor(start, clock)
        matched = [
            {key: value for key, value in row.items() if key not in _SNAPSHOT_META_KEYS}
            for row in rows
            if row["id"] is not None
        ]
        more = len(matched) > limit
        page = matched[:limit]
        if before is not None:
            page.reverse()
        # A forward page continues after its last row; a `before` page continues before its first, whether or
        # not more rows follow. Only an exhausted forward page names the clock, which reads as "caught up". A
        # `before` page must never answer with the forward head, or a caller paging backwards would re-read the
        # newest page instead of stopping.
        if before is not None:
            next_cursor = page[0]["position"] if page else clock["position"]
        else:
            next_cursor = page[-1]["position"] if more else clock["position"]
        for row in page:
            row["cursor"] = str(row.pop("position"))
            row["receipts"] = [receipts.hydrate_snapshot(item) for item in row.pop("receipts") or ()]
        return {
            "messages": [message_view(row) for row in page],
            "next_cursor": str(next_cursor),
            "retained_floor": str(clock["retained_floor"]),
            "position": str(clock["position"]),
            "has_more": more,
        }


def events(
    db: Connection[dict[str, Any]], actor: Actor, after: int, expected_rooms: tuple[UUID, ...] | None = None
) -> dict[str, Any]:
    with db.transaction():
        access = lock_actor(db, actor, allow_closed=True, read=True)
        allowed = tuple(sorted(row["id"] for row in visible(db, actor, read=True)))
        if expected_rooms is not None and allowed != expected_rooms:
            # A new room may contain history older than this cursor. Close on additions too.
            raise ChatError("ROOM_SCOPE_CHANGED")
        if after < _MIN_BIGINT:
            raise ChatError("CURSOR_EXPIRED")
        if after > _NO_UPPER_BOUND:
            raise ChatError("INVALID_CURSOR")
        rows = db.execute(
            _EVENTS,
            {"allowed": list(allowed), "after": after, "limit": EVENT_PAGE},
        ).fetchall()
        # Fence against time-based expiry between authorization and the payload snapshot while locks are still held.
        require_current(db, actor, access)
        if not rows:
            raise ChatError("SCHEMA_MISMATCH")
        clock = {"position": rows[0]["clock_position"], "retained_floor": rows[0]["clock_retained_floor"]}
        _check_cursor(after, clock)
        matched = [
            {key: value for key, value in row.items() if key not in _SNAPSHOT_META_KEYS}
            for row in rows
            if row["position"] is not None
        ]
        result: list[dict[str, Any]] = []
        for row in matched:
            position, kind, room, message_id = (
                row.pop(k) for k in ("position", "event_kind", "event_room", "message_id")
            )
            session, muted = row.pop("event_session"), row.pop("current_muted")
            state_key, state_ref = row.pop("event_state_key"), row.pop("state_ref_key")
            raw_receipts = row.pop("receipts") or ()
            data = {"room_id": room, "message_id": message_id}
            if kind == "state":
                # An invalidation only: the value is read from the state table, never from the replay log. The key
                # may no longer exist (pruned), in which case it has no ref_key to report.
                data = {"room_id": room, "state_key": state_key, "ref_key": state_ref}
            elif kind == "thread":
                data = {"room_id": room, "thread_id": row["thread_id"]}
            elif kind == "message":
                row["receipts"] = [receipts.hydrate_snapshot(item) for item in raw_receipts]
                data["message"] = message_view(row) if row["body"] is not None else None
            elif kind == "receipt":
                hydrated = [receipts.hydrate_snapshot(item) for item in raw_receipts]
                data.update(
                    session_id=session,
                    receipt=next((item for item in hydrated if item["session_id"] == session), None),
                )
            else:
                data.update(session_id=session, muted=muted)
            result.append({"id": str(position), "event": kind, "data": data})
        # Advancing the in-memory scan over inaccessible rooms is safe; reconnect may
        # repeat that scan. Only actual durable events receive an SSE id on the wire.
        full = len(matched) == EVENT_PAGE
        next_cursor = int(result[-1]["id"]) if full else clock["position"]
        # A full page means the reader is behind: it should read the next page at once.
        return {"events": result, "next_cursor": next_cursor, "rooms": allowed, "full": full}
