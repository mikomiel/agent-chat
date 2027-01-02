"""Bounded history/event reads against single-statement MVCC snapshots of the event clock."""

from __future__ import annotations

from typing import Any, LiteralString
from uuid import UUID

from psycopg import Connection

from . import deliveries, receipts
from .auth import Access, authorize_room, lock_actor, require_current
from .models import (
    LEASE_SECONDS,
    MESSAGE_KINDS,
    ROLE_FILTER_STAMPS,
    THREAD_STATUSES,
    WAITING_FOR,
    Actor,
    ChatError,
)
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


_HISTORY_HEAD = (
    """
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
               t.resolved_by_principal_id AS thread_resolved_by_principal_id,
               consultation.open AS thread_consultation_open,
               thread_class.direct AS thread_direct,
               t.agent_replies AS thread_agent_replies,
               ARRAY(SELECT r.session_id FROM agent_chat.recipients r
                     WHERE r.message_id = m.id ORDER BY r.session_id) AS recipients
        FROM clock CROSS JOIN instant
        JOIN agent_chat.events e ON e.kind = 'message' AND e.room_id = %(room)s
         AND e.position > COALESCE(%(after)s::bigint, clock.retained_floor)
         AND e.position < %(before)s::bigint
         AND e.position <= clock.position
        JOIN agent_chat.messages m ON m.id = e.message_id
        JOIN agent_chat.threads t ON t.id = m.thread_id
        """
    + deliveries.CONSULTATION
    + """
        LEFT JOIN agent_chat.sessions sender ON sender.id = m.sender_session_id
        JOIN agent_chat.principals principal ON principal.id = m.sender_principal_id
        WHERE COALESCE(%(after)s::bigint, clock.retained_floor) BETWEEN clock.retained_floor AND clock.position
          AND m.body IS NOT NULL AND m.expires_at > instant.now
          AND (%(thread)s::uuid IS NULL OR m.thread_id = %(thread)s)
          AND (%(ref_key)s::text IS NULL OR t.ref_key = %(ref_key)s)
          AND (%(sender_role)s::text IS NULL OR m.sender_role = %(sender_role)s)
          AND (%(kind)s::text IS NULL OR m.kind = %(kind)s)
          AND (%(sender_session)s::uuid IS NULL OR m.sender_session_id = %(sender_session)s)
"""
)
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
# What still waits for an answer, added to the retention and room predicates of `_HISTORY_HEAD`.
_ATTENTION_OPEN = """
          AND t.resolved_at IS NULL AND (
              m.id IN (SELECT undecided.id FROM undecided)
              OR (m.kind IN ('question', 'consultation')
                  AND (%(asker)s::uuid IS NULL OR m.sender_session_id = %(asker)s)
                  AND EXISTS (
                      SELECT 1 FROM agent_chat.recipients r
                      WHERE r.message_id = m.id AND r.acknowledged_at IS NULL AND r.replying_message_id IS NULL
                        AND r.session_id IS DISTINCT FROM m.sender_session_id
                        AND (%(asked)s::uuid IS NULL OR r.session_id = %(asked)s))))
"""
# `undecided` finds the decisions and blockers without a later operator message, by position, in one pass over the
# room: a lookup for each of them would read a long thread again for every item. An operator message is one without a
# sending session.
_ATTENTION = (
    """
    WITH undecided AS MATERIALIZED (
        SELECT entry.id FROM (
            SELECT m.id, m.kind, e.position,
                   max(e.position) FILTER (WHERE m.sender_session_id IS NULL)
                       OVER (PARTITION BY m.thread_id) AS answered
            FROM agent_chat.events e JOIN agent_chat.messages m ON m.id = e.message_id
            WHERE e.room_id = %(room)s AND e.kind = 'message' AND e.position > COALESCE(%(after)s::bigint, 0)
              AND (m.sender_session_id IS NULL OR m.kind IN ('decision_needed', 'blocked_on'))
              AND %(asker)s::uuid IS NULL AND %(asked)s::uuid IS NULL
        ) entry
        WHERE entry.kind IN ('decision_needed', 'blocked_on')
          AND (entry.answered IS NULL OR entry.answered <= entry.position)
    )
    -- Presence has the scope of the roster: a recipient that is no longer in the room is never online here.
    SELECT item.*, ARRAY(
        SELECT i.session_id FROM agent_chat.instances i
        JOIN agent_chat.sessions s ON s.id = i.session_id
        JOIN agent_chat.principals p ON p.id = s.principal_id AND NOT p.revoked
        JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id AND pr.room_id = %(room)s
        JOIN agent_chat.memberships member ON member.session_id = s.id AND member.room_id = %(room)s
        WHERE i.session_id = ANY(item.recipients) AND i.ended_at IS NULL
          AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %(lease)s)
    ) AS online
    FROM (
"""
    + _HISTORY_HEAD
    + _ATTENTION_OPEN
    + " ORDER BY e.position LIMIT %(limit)s"
    + _HISTORY_TAIL
    + ") item ORDER BY item.position"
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
               t.resolved_by_principal_id AS thread_resolved_by_principal_id,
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
# The most characters of a body that an attention item or thread preview shows; a cut body ends with an ellipsis.
EXCERPT_CHARS = 240
# The most participant summaries a thread summary returns inline alongside `participant_count`.
THREAD_PARTICIPANTS = 8

_THREADS = (
    """
    WITH instant AS MATERIALIZED (
        SELECT clock_timestamp() AS now
    ), clock AS (
        SELECT position, retained_floor FROM agent_chat.event_clock WHERE singleton
    ), undecided AS MATERIALIZED (
        SELECT entry.id FROM (
            SELECT m.id, m.kind, e.position,
                   max(e.position) FILTER (WHERE m.sender_session_id IS NULL)
                       OVER (PARTITION BY m.thread_id) AS answered
            FROM clock
            JOIN agent_chat.events e ON e.room_id = %(room)s AND e.kind = 'message' AND e.position > 0
             AND e.position <= clock.position
            JOIN agent_chat.messages m ON m.id = e.message_id
            WHERE m.sender_session_id IS NULL OR m.kind IN ('decision_needed', 'blocked_on')
        ) entry
        WHERE entry.kind IN ('decision_needed', 'blocked_on')
          AND (entry.answered IS NULL OR entry.answered <= entry.position)
    ), retained AS MATERIALIZED (
        SELECT m.thread_id, m.id, e.position, m.kind, m.sender_session_id
        FROM clock CROSS JOIN instant
        JOIN agent_chat.events e ON e.kind = 'message' AND e.room_id = %(room)s
         AND e.position > clock.retained_floor AND e.position <= clock.position
        JOIN agent_chat.messages m ON m.id = e.message_id
        WHERE m.body IS NOT NULL AND m.expires_at > instant.now
    ), thread_stats AS (
        SELECT t.id AS thread_id, t.ref_key, t.resolved_at,
               consultation.open AS consultation_open,
               thread_class.direct AS direct,
               t.agent_replies,
               CASE WHEN thread_class.direct THEN %(direct_reply_limit)s ELSE %(reply_limit)s END AS reply_limit,
               agg.first_position, agg.last_position, agg.first_message_id, agg.last_message_id,
               agg.message_count,
               CASE WHEN t.resolved_at IS NULL THEN agg.raw_operator_count ELSE 0 END AS open_operator_count,
               CASE WHEN t.resolved_at IS NULL THEN agg.raw_questions_count ELSE 0 END AS open_questions_count
        FROM (
            SELECT r.thread_id,
                   min(r.position) AS first_position,
                   max(r.position) AS last_position,
                   (array_agg(r.id ORDER BY r.position))[1] AS first_message_id,
                   (array_agg(r.id ORDER BY r.position DESC))[1] AS last_message_id,
                   count(*)::int AS message_count,
                   count(*) FILTER (WHERE r.id IN (SELECT id FROM undecided))::int AS raw_operator_count,
                   count(*) FILTER (
                       WHERE r.kind IN ('question', 'consultation')
                         AND EXISTS (
                             SELECT 1 FROM agent_chat.recipients rec
                             WHERE rec.message_id = r.id AND rec.acknowledged_at IS NULL
                               AND rec.replying_message_id IS NULL
                               AND rec.session_id IS DISTINCT FROM r.sender_session_id
                         )
                   )::int AS raw_questions_count
            FROM retained r
            GROUP BY r.thread_id
        ) agg
        JOIN agent_chat.threads t ON t.id = agg.thread_id
        """
    + deliveries.CONSULTATION
    + """
    ), page AS MATERIALIZED (
        SELECT ts.*,
               (ts.resolved_at IS NULL AND (ts.open_operator_count > 0 OR NOT ts.consultation_open))
                   AS needs_operator,
               (ts.open_operator_count + ts.open_questions_count) AS open_attention_count
        FROM thread_stats ts
        WHERE ts.last_position < %(before)s::bigint
          AND (NOT %(ref_only)s::boolean OR ts.ref_key IS NOT NULL)
          AND (
              %(status)s::text = 'all'
              OR (%(status)s::text = 'open' AND ts.resolved_at IS NULL)
              OR (%(status)s::text = 'resolved' AND ts.resolved_at IS NOT NULL)
              OR (%(status)s::text = 'consultation_closed'
                  AND ts.resolved_at IS NULL AND NOT ts.consultation_open)
              OR (%(status)s::text = 'attention' AND ts.resolved_at IS NULL
                  AND (ts.open_operator_count > 0 OR ts.open_questions_count > 0 OR NOT ts.consultation_open))
          )
        ORDER BY ts.last_position DESC
        LIMIT %(limit)s
    )
    SELECT clock.position AS clock_position, clock.retained_floor AS clock_retained_floor, page.*
    FROM clock
    LEFT JOIN page ON true
    ORDER BY page.last_position DESC
"""
)


def _excerpt(body: str) -> str:
    return body if len(body) <= EXCERPT_CHARS else body[: EXCERPT_CHARS - 1] + "\u2026"


def _thread_preview(row: dict[str, Any]) -> dict[str, Any]:
    message = message_view(row)
    return {
        "id": message["id"],
        "kind": message["kind"],
        "sender": message["sender"],
        "excerpt": _excerpt(row["body"]),
        "created_at": message["created_at"],
    }


def _snapshot(
    db: Connection[dict[str, Any]], actor: Actor, access: Access, query: LiteralString, params: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run one page statement; return its clock and rows if the caller's access and its start cursor still hold."""
    rows = db.execute(query, params).fetchall()
    # Fence against time-based expiry between authorization and the payload snapshot while locks are still held.
    require_current(db, actor, access)
    if not rows:
        raise ChatError("SCHEMA_MISMATCH")
    clock = {"position": rows[0]["clock_position"], "retained_floor": rows[0]["clock_retained_floor"]}
    _check_cursor(clock["retained_floor"] if params["after"] is None else params["after"], clock)
    return clock, [
        {key: value for key, value in row.items() if key not in _SNAPSHOT_META_KEYS}
        for row in rows
        if row["position"] is not None
    ]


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
    kind: str | None = None,
    sender_session_id: UUID | None = None,
) -> dict[str, Any]:
    """Forward pages start at `after` (default: the retained floor). A `before` page holds the newest
    messages below that cursor, in commit order; a cursor above the clock reads the newest page. `sender_role`
    keeps only the messages the service stamped with that role; `kind` and `sender_session_id` narrow further."""
    exclusive = (after is not None and before is not None) or (thread is not None and ref_key is not None)
    if not 1 <= limit <= 100 or exclusive or (kind is not None and kind not in MESSAGE_KINDS):
        raise ChatError("INVALID_REQUEST")
    stamp = None
    if sender_role is not None:
        stamp = ROLE_FILTER_STAMPS.get(sender_role)
        if stamp is None:
            raise ChatError("INVALID_REQUEST")
    with db.transaction():
        access = authorize_room(db, actor, room, read=True, by_grant=True)
        if after is not None:
            if after < _MIN_BIGINT:
                raise ChatError("CURSOR_EXPIRED")
            if after > _NO_UPPER_BOUND:
                raise ChatError("INVALID_CURSOR")
        if before is not None and (before < _MIN_BIGINT or before > _NO_UPPER_BOUND):
            raise ChatError("INVALID_CURSOR")
        # Every event writer holds `event_clock` exclusively until commit, so reading `event_clock` and `events`
        # inside one SQL statement sees a gap-free MVCC snapshot without locking `event_clock` (#176).
        clock, matched = _snapshot(
            db,
            actor,
            access,
            _OLDEST_FIRST if before is None else _NEWEST_FIRST,
            {
                **deliveries.consultation_params(),
                "room": room,
                "after": after,
                "before": _NO_UPPER_BOUND if before is None else before,
                "thread": thread,
                "ref_key": ref_key,
                "sender_role": stamp,
                "kind": kind,
                "sender_session": sender_session_id,
                "limit": limit + 1,
            },
        )
        more = len(matched) > limit
        page = matched[:limit]
        if before is not None:
            page.reverse()
        # A forward page continues after its last row; a `before` page continues before its first, whether or
        # not more rows follow. Only an exhausted forward page names the clock, which reads as "caught up". A
        # `before` page must never answer with the forward head, or a caller paging backwards would re-read the
        # newest page instead of stopping.
        if before is not None:
            next_cursor = page[0]["position"] if page else max(0, min(before, clock["retained_floor"]))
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


def _attention_item(row: dict[str, Any]) -> dict[str, Any]:
    message, body = message_view(row), row["body"]
    item = {key: message[key] for key in ("id", "kind", "sender", "thread_id", "thread_ref_key", "created_at")}
    item["excerpt"] = _excerpt(body)
    if row["kind"] in ("question", "consultation"):
        item["open_recipients"] = [
            {
                **{key: receipt[key] for key in ("session_id", "title", "harness", "host", "native_session_id")},
                "online": receipt["session_id"] in row["online"],
            }
            for receipt in map(receipts.hydrate_snapshot, row["receipts"])
            if receipt["acknowledged_at"] is None
            and receipt["replying_message_id"] is None
            and receipt["session_id"] != message["sender"]["session_id"]
        ]
    return item


def attention(
    db: Connection[dict[str, Any]],
    actor: Actor,
    room: UUID,
    after: int | None = None,
    limit: int = 100,
    waiting_for: str | None = None,
) -> dict[str, Any]:
    """The retained messages of the room that still wait for an answer, oldest first. It reads what `history` reads
    and changes nothing.

    A decision or blocker is open until its thread is resolved or an operator writes later in the thread. A question
    or consultation is open while a recipient other than its sender has neither acknowledged it nor replied to it,
    until its thread is resolved. `waiting_for` keeps only questions: `me` those the calling session has not
    answered, `others` those it asked. A decision waits for an operator, so neither value returns it.
    """
    if not 1 <= limit <= 100 or waiting_for not in (None, *WAITING_FOR):
        raise ChatError("INVALID_REQUEST")
    with db.transaction():
        access = authorize_room(db, actor, room, read=True, by_grant=True)
        if waiting_for is not None and access != "instance":
            raise ChatError("SESSION_FORBIDDEN")
        _clock, matched = _snapshot(
            db,
            actor,
            access,
            _ATTENTION,
            {
                **deliveries.consultation_params(),
                "room": room,
                "after": after,
                "before": _NO_UPPER_BOUND,
                "thread": None,
                "ref_key": None,
                "sender_role": None,
                "kind": None,
                "sender_session": None,
                "asked": actor.session_id if waiting_for == "me" else None,
                "asker": actor.session_id if waiting_for == "others" else None,
                "lease": LEASE_SECONDS,
                "limit": limit + 1,
            },
        )
        # The last page has no cursor, not the clock: an older item can open again, so the next read starts over.
        return {
            "items": [_attention_item(row) for row in matched[:limit]],
            "next_cursor": str(matched[limit - 1]["position"]) if len(matched) > limit else None,
        }


def threads(
    db: Connection[dict[str, Any]],
    actor: Actor,
    room: UUID,
    *,
    status: str = "all",
    ref_only: bool = False,
    before: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Bounded thread summaries for a room, newest activity first. Read-only and granted-room scoped."""
    if not 1 <= limit <= 100 or status not in THREAD_STATUSES:
        raise ChatError("INVALID_REQUEST")
    if before is not None and (before < _MIN_BIGINT or before > _NO_UPPER_BOUND):
        raise ChatError("INVALID_CURSOR")
    with db.transaction():
        access = authorize_room(db, actor, room, read=True, by_grant=True)
        rows = db.execute(
            _THREADS,
            {
                **deliveries.consultation_params(),
                "room": room,
                "before": _NO_UPPER_BOUND if before is None else before,
                "status": status,
                "ref_only": ref_only,
                "limit": limit + 1,
            },
        ).fetchall()
        if not rows:
            require_current(db, actor, access)
            raise ChatError("SCHEMA_MISMATCH")
        clock = {"position": rows[0]["clock_position"], "retained_floor": rows[0]["clock_retained_floor"]}
        matched = [row for row in rows if row["thread_id"] is not None]
        has_more = len(matched) > limit
        page = matched[:limit]
        previews: dict[UUID, dict[str, Any]] = {}
        participants_by_thread: dict[UUID, list[dict[str, Any]]] = {}
        participant_counts: dict[UUID, int] = {}
        if page:
            thread_ids = [row["thread_id"] for row in page]
            preview_ids = list({row["first_message_id"] for row in page} | {row["last_message_id"] for row in page})
            for prow in db.execute(
                """
                SELECT m.id, m.kind, m.body, m.created_at,
                       m.sender_principal_id, m.sender_session_id, m.sender_role,
                       sender.title AS sender_title, sender.native_session_id AS sender_native_session_id,
                       principal.harness AS sender_harness, principal.host AS sender_host
                FROM agent_chat.messages m
                LEFT JOIN agent_chat.sessions sender ON sender.id = m.sender_session_id
                JOIN agent_chat.principals principal ON principal.id = m.sender_principal_id
                WHERE m.id = ANY(%s::uuid[])
                """,
                (preview_ids,),
            ).fetchall():
                previews[prow["id"]] = _thread_preview(prow)
            for trow in db.execute(
                """
                WITH instant AS MATERIALIZED (
                    SELECT clock_timestamp() AS now
                ), clock AS (
                    SELECT position, retained_floor FROM agent_chat.event_clock WHERE singleton
                ), mentions AS (
                    SELECT m.thread_id, m.sender_session_id AS session_id, max(e.position) AS last_pos
                    FROM clock CROSS JOIN instant
                    JOIN agent_chat.events e ON e.kind = 'message' AND e.room_id = %(room)s
                     AND e.position > clock.retained_floor AND e.position <= clock.position
                    JOIN agent_chat.messages m ON m.id = e.message_id
                    WHERE m.thread_id = ANY(%(threads)s::uuid[])
                      AND m.body IS NOT NULL AND m.expires_at > instant.now
                      AND m.sender_session_id IS NOT NULL
                    GROUP BY m.thread_id, m.sender_session_id
                    UNION ALL
                    SELECT m.thread_id, r.session_id, max(e.position) AS last_pos
                    FROM clock CROSS JOIN instant
                    JOIN agent_chat.events e ON e.kind = 'message' AND e.room_id = %(room)s
                     AND e.position > clock.retained_floor AND e.position <= clock.position
                    JOIN agent_chat.messages m ON m.id = e.message_id
                    JOIN agent_chat.recipients r ON r.message_id = m.id
                    WHERE m.thread_id = ANY(%(threads)s::uuid[])
                      AND m.body IS NOT NULL AND m.expires_at > instant.now
                    GROUP BY m.thread_id, r.session_id
                ), ranked AS (
                    SELECT thread_id, session_id, max(last_pos) AS last_pos,
                           count(*) OVER (PARTITION BY thread_id)::int AS participant_count,
                           row_number() OVER (PARTITION BY thread_id ORDER BY max(last_pos) DESC, session_id) AS rn
                    FROM mentions
                    GROUP BY thread_id, session_id
                )
                SELECT rk.thread_id, rk.session_id, rk.participant_count,
                       s.title, p.harness, p.host,
                       EXISTS (
                           SELECT 1 FROM agent_chat.instances i
                           JOIN agent_chat.principals ip ON ip.id = s.principal_id AND NOT ip.revoked
                           JOIN agent_chat.principal_rooms pr ON pr.principal_id = ip.id AND pr.room_id = %(room)s
                           JOIN agent_chat.memberships member ON member.session_id = s.id AND member.room_id = %(room)s
                           CROSS JOIN instant
                           WHERE i.session_id = s.id AND i.ended_at IS NULL
                             AND i.heartbeat_at > instant.now - make_interval(secs => %(lease)s)
                       ) AS online
                FROM ranked rk
                JOIN agent_chat.sessions s ON s.id = rk.session_id
                JOIN agent_chat.principals p ON p.id = s.principal_id
                WHERE rk.rn <= %(limit)s
                ORDER BY rk.thread_id, rk.rn
                """,
                {"room": room, "threads": thread_ids, "lease": LEASE_SECONDS, "limit": THREAD_PARTICIPANTS},
            ).fetchall():
                tid = trow["thread_id"]
                participant_counts[tid] = trow["participant_count"]
                participants_by_thread.setdefault(tid, []).append({
                    "session_id": trow["session_id"],
                    "title": trow["title"],
                    "harness": trow["harness"],
                    "host": trow["host"],
                    "online": trow["online"],
                })
        require_current(db, actor, access)
        summaries = [
            {
                "thread_id": row["thread_id"],
                "ref_key": row["ref_key"],
                "resolved_at": row["resolved_at"],
                "consultation_open": row["consultation_open"],
                "direct": row["direct"],
                "agent_replies": row["agent_replies"],
                "reply_limit": row["reply_limit"],
                "message_count": row["message_count"],
                "open_operator_count": row["open_operator_count"],
                "open_questions_count": row["open_questions_count"],
                "open_attention_count": row["open_attention_count"],
                "needs_operator": row["needs_operator"],
                "last_cursor": str(row["last_position"]),
                "root": previews[row["first_message_id"]],
                "latest": previews[row["last_message_id"]],
                "participants": participants_by_thread.get(row["thread_id"], []),
                "participant_count": participant_counts.get(row["thread_id"], 0),
            }
            for row in page
        ]
        return {
            "threads": summaries,
            "next_cursor": str(page[-1]["last_position"]) if has_more else None,
            "has_more": has_more,
            "retained_floor": str(clock["retained_floor"]),
            "position": str(clock["position"]),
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
        clock, matched = _snapshot(
            db, actor, access, _EVENTS, {"allowed": list(allowed), "after": after, "limit": EVENT_PAGE}
        )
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
