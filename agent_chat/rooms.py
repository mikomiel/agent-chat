"""Operator room administration never expands another principal's credential scope."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection

from . import roles
from .auth import authorize_room, lock_actor, require_current
from .models import (
    LEASE_SECONDS,
    Actor,
    ChatError,
    RoomCreation,
    RoomRoute,
    pr_ref_parts,
    ref_key_repository,
)


def visible(db: Connection[dict[str, Any]], actor: Actor, *, read: bool = False) -> list[dict[str, Any]]:
    """Granted rooms, narrowed to joined rooms for an instance: the default room first, then by slug. Viewer reads
    must opt in."""
    with db.transaction():
        access = lock_actor(db, actor, allow_closed=True, read=read)
        granted = db.execute(
            """
            SELECT r.id, r.slug, r.label FROM agent_chat.rooms r
            JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
            WHERE pr.principal_id = %s ORDER BY r.id FOR SHARE OF r, pr
        """,
            (actor.principal_id,),
        ).fetchall()
        if access in ("operator", "viewer"):
            require_current(db, actor, access)
            return sorted(granted, key=lambda row: (row["slug"] != "homelab", row["slug"]))
        # Keep grant-before-membership lock order in room_id order, as authorize_room does. A stream
        # batch must not lose its authorization between listing rooms and reading events.
        memberships = db.execute(
            "SELECT room_id FROM agent_chat.memberships WHERE session_id = %s ORDER BY room_id FOR SHARE",
            (actor.session_id,),
        ).fetchall()
        # Grant and membership locks can block; refuse an expired lease only once they are held.
        require_current(db, actor, access)
        joined = {row["room_id"] for row in memberships}
        return sorted(
            (row for row in granted if row["id"] in joined),
            key=lambda row: (row["slug"] != "homelab", row["slug"]),
        )


def catalog(
    db: Connection[dict[str, Any]],
    actor: Actor,
    *,
    read: bool = False,
    room_routes: Mapping[str, RoomRoute] | None = None,
    include_sessions: bool = False,
    details: bool = False,
    session_limit: int | None = None,
) -> list[dict[str, Any]]:
    """Every room the caller's principal is granted, with map metadata (default room first, then by slug).

    `details` adds the counts and the newest message time. They are opt-in because every client resolves a room
    slug through this list, and the newest message time reads all retained messages of the granted rooms.

    Unlike `visible`, instances also see granted rooms they have not joined yet. Viewers keep the minimal
    `id`/`slug`/`label` rows. No ungranted room, session or count is ever returned.
    """
    if session_limit is not None and (not include_sessions or not 1 <= session_limit <= 100):
        raise ChatError("INVALID_REQUEST")
    with db.transaction():
        access = lock_actor(db, actor, allow_closed=True, read=read)
        granted = db.execute(
            """
            SELECT r.id, r.slug, r.label FROM agent_chat.rooms r
            JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
            WHERE pr.principal_id = %s ORDER BY r.id FOR SHARE OF r, pr
        """,
            (actor.principal_id,),
        ).fetchall()
        if access == "viewer" or not granted:
            require_current(db, actor, access)
            return sorted(granted, key=lambda row: (row["slug"] != "homelab", row["slug"]))
        joined: set[UUID] = set()
        if access == "instance":
            memberships = db.execute(
                "SELECT room_id FROM agent_chat.memberships WHERE session_id = %s ORDER BY room_id FOR SHARE",
                (actor.session_id,),
            ).fetchall()
            joined = {row["room_id"] for row in memberships}
        granted_ids = [row["id"] for row in granted]
        live_counts = {} if not details else {
            row["room_id"]: row["n"]
            for row in db.execute(
                """
                SELECT m.room_id, count(DISTINCT s.id)::int AS n
                FROM agent_chat.memberships m
                JOIN agent_chat.sessions s ON s.id = m.session_id
                JOIN agent_chat.principals p ON p.id = s.principal_id AND NOT p.revoked
                JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id AND pr.room_id = m.room_id
                JOIN agent_chat.instances i ON i.session_id = s.id AND i.ended_at IS NULL
                WHERE m.room_id = ANY(%s::uuid[])
                  AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %s)
                GROUP BY m.room_id
            """,
                (granted_ids, LEASE_SECONDS),
            ).fetchall()
        }
        last_messages = {} if not details else {
            row["room_id"]: row["last_message_at"]
            for row in db.execute(
                """
                SELECT m.room_id, max(m.created_at) AS last_message_at
                FROM agent_chat.messages m
                WHERE m.room_id = ANY(%s::uuid[])
                  AND m.body IS NOT NULL AND m.expires_at > clock_timestamp()
                GROUP BY m.room_id
            """,
                (granted_ids,),
            ).fetchall()
        }
        unread_counts: dict[UUID, int] = {}
        attention_operator_counts: dict[UUID, int] = {}
        attention_question_counts: dict[UUID, int] = {}
        closed_consultation_counts: dict[UUID, int] = {}
        if details:
            # Lazy import: deliveries -> receipts -> rooms.visible.
            from . import deliveries

            if actor.session_id is not None:
                unread_counts = {
                    row["room_id"]: row["n"]
                    for row in db.execute(
                        """
                        SELECT m.room_id, count(*)::int AS n
                        FROM agent_chat.recipients r
                        JOIN agent_chat.messages m ON m.id = r.message_id
                        WHERE r.session_id = %s
                          AND m.room_id = ANY(%s::uuid[])
                          AND m.body IS NOT NULL AND m.expires_at > clock_timestamp()
                          AND m.sender_session_id IS DISTINCT FROM r.session_id
                          AND r.acknowledged_at IS NULL AND r.replying_message_id IS NULL
                        GROUP BY m.room_id
                    """,
                        (actor.session_id, granted_ids),
                    ).fetchall()
                }
            for arow in db.execute(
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
                        FROM agent_chat.events e JOIN agent_chat.messages m ON m.id = e.message_id
                        WHERE e.room_id = ANY(%(rooms)s::uuid[]) AND e.kind = 'message' AND e.position > 0
                          AND (m.sender_session_id IS NULL OR m.kind IN ('decision_needed', 'blocked_on'))
                    ) entry
                    WHERE entry.kind IN ('decision_needed', 'blocked_on')
                      AND (entry.answered IS NULL OR entry.answered <= entry.position)
                )
                SELECT e.room_id,
                       count(*) FILTER (WHERE m.id IN (SELECT id FROM undecided))::int AS attention_operator,
                       count(*) FILTER (
                           WHERE m.kind IN ('question', 'consultation')
                             AND EXISTS (
                                 SELECT 1 FROM agent_chat.recipients r
                                 WHERE r.message_id = m.id AND r.acknowledged_at IS NULL
                                   AND r.replying_message_id IS NULL
                                   AND r.session_id IS DISTINCT FROM m.sender_session_id
                             )
                       )::int AS attention_questions
                FROM clock CROSS JOIN instant
                JOIN agent_chat.events e ON e.kind = 'message' AND e.room_id = ANY(%(rooms)s::uuid[])
                 AND e.position > clock.retained_floor AND e.position <= clock.position
                JOIN agent_chat.messages m ON m.id = e.message_id
                JOIN agent_chat.threads t ON t.id = m.thread_id
                WHERE t.resolved_at IS NULL
                  AND m.body IS NOT NULL AND m.expires_at > instant.now
                GROUP BY e.room_id
                """,
                {"rooms": granted_ids},
            ).fetchall():
                attention_operator_counts[arow["room_id"]] = arow["attention_operator"]
                attention_question_counts[arow["room_id"]] = arow["attention_questions"]
            for crow in db.execute(
                """
                WITH instant AS MATERIALIZED (
                    SELECT clock_timestamp() AS now
                )
                SELECT t.room_id, count(*)::int AS n
                FROM instant
                JOIN agent_chat.threads t ON t.room_id = ANY(%(rooms)s::uuid[])
                """
                + deliveries.CONSULTATION
                + """
                WHERE t.resolved_at IS NULL
                  AND NOT consultation.open
                  AND EXISTS (
                      SELECT 1 FROM agent_chat.messages m
                      WHERE m.thread_id = t.id AND m.body IS NOT NULL AND m.expires_at > instant.now
                  )
                GROUP BY t.room_id
                """,
                {**deliveries.consultation_params(), "rooms": granted_ids},
            ).fetchall():
                closed_consultation_counts[crow["room_id"]] = crow["n"]
        sessions_by_room: dict[UUID, list[dict[str, Any]]] = {}
        if include_sessions:
            for srow in db.execute(
                """
                SELECT room_id, session_id, label, host, harness, title, muted, model,
                       native_state, wake_ready, stopped, plan_mode, lane
                FROM (
                    SELECT m.room_id, s.id AS session_id, s.label, p.host, p.harness, s.title, s.muted, s.model,
                           i.native_state, i.wake_ready, i.stopped, i.plan_mode, i.lane,
                           row_number() OVER (PARTITION BY m.room_id ORDER BY s.id) AS rn
                    FROM agent_chat.memberships m
                    JOIN agent_chat.sessions s ON s.id = m.session_id
                    JOIN agent_chat.principals p ON p.id = s.principal_id AND NOT p.revoked
                    JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id AND pr.room_id = m.room_id
                    JOIN agent_chat.instances i ON i.session_id = s.id AND i.ended_at IS NULL
                    WHERE m.room_id = ANY(%(rooms)s::uuid[])
                      AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %(lease)s)
                ) ranked
                WHERE %(session_limit)s::int IS NULL OR rn <= %(session_limit)s::int
                ORDER BY room_id, session_id
            """,
                {"rooms": granted_ids, "lease": LEASE_SECONDS, "session_limit": session_limit},
            ).fetchall():
                sessions_by_room.setdefault(srow["room_id"], []).append({
                    "session_id": srow["session_id"],
                    "label": srow["label"],
                    "host": srow["host"],
                    "harness": srow["harness"],
                    "title": srow["title"],
                    "native_state": srow["native_state"],
                    "wake_ready": srow["wake_ready"],
                    "muted": srow["muted"],
                    "stopped": srow["stopped"],
                    "plan_mode": srow["plan_mode"],
                    "model": srow["model"],
                    "lane": srow["lane"],
                })
        require_current(db, actor, access)
        routes = room_routes or {}
        result: list[dict[str, Any]] = []
        for row in sorted(granted, key=lambda item: (item["slug"] != "homelab", item["slug"])):
            route = routes.get(row["slug"])
            entry: dict[str, Any] = {
                "id": row["id"],
                "slug": row["slug"],
                "label": row["label"],
                "joined": True if access == "operator" else row["id"] in joined,
                "repositories": list(route.repositories) if route is not None else [],
                "forges": list(route.forges) if route is not None else [],
            }
            if details:
                entry["live_sessions"] = live_counts.get(row["id"], 0)
                entry["last_message_at"] = last_messages.get(row["id"])
                entry["unread_addressed"] = unread_counts.get(row["id"], 0)
                entry["attention_operator"] = attention_operator_counts.get(row["id"], 0)
                entry["attention_questions"] = attention_question_counts.get(row["id"], 0)
                entry["closed_consultations"] = closed_consultation_counts.get(row["id"], 0)
            if include_sessions:
                entry["sessions"] = sessions_by_room.get(row["id"], [])
            result.append(entry)
        return result


def routed_room_for_ref(
    db: Connection[dict[str, Any]],
    actor: Actor,
    ref_key: str | None,
    room_routes: Mapping[str, RoomRoute] | None,
) -> dict[str, Any] | None:
    """The one room granted to the actor whose explicit route names the repository of `ref_key`.

    Only explicit `repositories` routes match, as in `resolve_work_rooms` priority 1; catch-all `forges` routes
    and the default repository-name slug never route a message. An ungranted room is ignored, and ambiguity returns
    None so callers keep the requested room rather than guess.
    """
    if ref_key is None:
        return None
    repository = ref_key_repository(ref_key)
    if repository is None:
        return None
    wanted = repository.lower()
    slugs = {
        slug
        for slug, route in (room_routes or {}).items()
        if any(name.lower() == wanted for name in route.repositories)
    }
    if not slugs:
        return None
    with db.transaction():
        rows = db.execute(
            """
            SELECT r.id, r.slug, r.label FROM agent_chat.rooms r
            JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id AND pr.principal_id = %s
            WHERE r.slug = ANY(%s::text[]) ORDER BY r.id
            """,
            (actor.principal_id, sorted(slugs)),
        ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    return {"id": row["id"], "slug": row["slug"], "label": row["label"]}


def create(db: Connection[dict[str, Any]], actor: Actor, request: RoomCreation) -> dict[str, Any]:
    with db.transaction():
        access = lock_actor(db, actor)
        if access != "operator":
            raise ChatError("SESSION_FORBIDDEN")
        created = db.execute(
            """
            INSERT INTO agent_chat.rooms(id, slug, label) VALUES (%s, %s, %s)
            ON CONFLICT (slug) DO NOTHING RETURNING id, slug, label
        """,
            (uuid4(), request.slug, request.label),
        ).fetchone()
        if created is not None:
            db.execute("INSERT INTO agent_chat.principal_rooms VALUES (%s, %s)", (actor.principal_id, created["id"]))
            require_current(db, actor, access)
            return created
        existing = db.execute(
            """
            SELECT r.id, r.slug, r.label FROM agent_chat.rooms r
            JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
            WHERE r.slug = %s AND pr.principal_id = %s AND r.label = %s
        """,
            (request.slug, actor.principal_id, request.label),
        ).fetchone()
        require_current(db, actor, access)
        if existing is None:
            raise ChatError("ROOM_CONFLICT")
        return existing


def join(db: Connection[dict[str, Any]], actor: Actor, room: UUID, session: UUID) -> dict[str, Any]:
    with db.transaction():
        access = authorize_room(db, actor, room)
        if access != "operator":
            raise ChatError("SESSION_FORBIDDEN")
        permitted = db.execute(
            """
            SELECT s.id FROM agent_chat.sessions s JOIN agent_chat.principals p ON p.id = s.principal_id
            JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id
            WHERE s.id = %s AND pr.room_id = %s AND NOT p.revoked FOR SHARE OF s, p, pr
        """,
            (session, room),
        ).fetchone()
        require_current(db, actor, access)
        if permitted is None:
            raise ChatError("INVALID_RECIPIENT")
        db.execute("INSERT INTO agent_chat.memberships VALUES (%s, %s) ON CONFLICT DO NOTHING", (room, session))
        require_current(db, actor, access)
        return {"room_id": room, "session_id": session}


# The row keys `fields` may name: the default row, plus keys that exist only on request.
ROSTER_FIELDS = (
    "session_id", "label", "title", "host", "harness", "native_session_id", "muted", "instance_id", "heartbeat_at",
    "online", "native_state", "stopped", "plan_mode", "wake_ready", "lane", "lane_since", "lane_age_seconds",
    "repositories", "last_published_at", "messages_24h", "announced_prs", "last_seen_at", "recent_refs",
    "model", "recent_counterparts", "rooms",
)
RECENT_REFS = 5
RECENT_COUNTERPARTS = 5


def participants(
    db: Connection[dict[str, Any]],
    actor: Actor,
    room: UUID,
    after: UUID | None = None,
    limit: int = 100,
    online: bool = False,
    *,
    sort: str = "session",
    harness: str | None = None,
    host: str | None = None,
    repository: str | None = None,
    ref: str | None = None,
    q: str | None = None,
    fields: str | None = None,
) -> dict[str, Any]:
    """Roster page. `sort="session"` pages by session id. `sort="activity"` is one page, with no continuation: live
    sessions first, then newest `last_seen_at`, then newest `last_published_at`, then session id. `online`,
    `harness`, `host`, `repository` (a live session's declared work), `ref` (published into that thread key) and `q`
    (case-insensitive substring of label or title) all filter before paging. `fields` projects the row keys;
    `last_seen_at`, `recent_refs`, `model` and `recent_counterparts` are projected on request."""
    names = None if fields is None else fields.split(",")
    if (
        not 1 <= limit <= 100
        or sort not in ("session", "activity")
        or (sort == "activity" and after is not None)
        or (names is not None and not set(names) <= set(ROSTER_FIELDS))
    ):
        raise ChatError("INVALID_REQUEST")
    activity = sort == "activity"
    order = (
        "liveness.online DESC, last_seen_at DESC NULLS LAST, last_published_at DESC NULLS LAST, s.id"
        if activity
        else "s.id"
    )
    with db.transaction():
        access = authorize_room(db, actor, room, read=True, by_grant=True)
        # `ref` and `recent_refs` read messages of this room only, under the rule `feed.history` applies: unredacted
        # and unexpired, with no per-recipient filter. A reader of the room learns nothing here that history does
        # not already show. Each subquery scopes the room once, through the table it reaches first.
        rows = db.execute(
            """
            SELECT s.id AS session_id, s.label, s.title, s.model, p.host, p.harness, s.native_session_id,
                   s.muted, i.id AS instance_id, i.heartbeat_at, liveness.online,
                   i.native_state, i.stopped, i.plan_mode, i.wake_ready,
                   i.lane, i.lane_since,
                   floor(extract(epoch FROM clock_timestamp() - i.lane_since))::integer AS lane_age_seconds,
                   COALESCE(i.repositories, '{}'::jsonb) AS repositories,
                   (SELECT max(m.created_at) FROM agent_chat.messages m
                    WHERE m.sender_session_id = s.id AND m.room_id = %(room)s
                      AND m.body IS NOT NULL AND m.expires_at > clock_timestamp())
                       AS last_published_at,
                   (SELECT count(*) FROM agent_chat.messages m
                    WHERE m.sender_session_id = s.id AND m.room_id = %(room)s AND m.body IS NOT NULL
                      AND m.created_at > clock_timestamp() - interval '24 hours') AS messages_24h,
                   COALESCE(announced.refs, '[]'::jsonb) AS announced_refs,
                   CASE WHEN %(seen)s::boolean THEN GREATEST(
                       (SELECT max(b.heartbeat_at) FROM agent_chat.instances b
                        WHERE b.session_id = s.id AND b.heartbeat_at > clock_timestamp() - interval '720 hours'),
                       (SELECT max(m.created_at) FROM agent_chat.messages m
                        WHERE m.sender_session_id = s.id AND m.room_id = %(room)s
                          AND m.body IS NOT NULL AND m.expires_at > clock_timestamp())
                   ) END AS last_seen_at,
                   CASE WHEN %(refs)s::boolean THEN (
                       SELECT COALESCE(jsonb_agg(jsonb_build_object('ref_key', r.ref_key, 'last_at', r.last_at)
                                                 ORDER BY r.last_at DESC, r.ref_key), '[]'::jsonb)
                       FROM (
                           SELECT t.ref_key, max(x.created_at) AS last_at
                           FROM agent_chat.messages x JOIN agent_chat.threads t ON t.id = x.thread_id
                           WHERE x.sender_session_id = s.id AND x.room_id = %(room)s AND t.ref_key IS NOT NULL
                             AND x.body IS NOT NULL AND x.expires_at > clock_timestamp()
                           GROUP BY t.ref_key ORDER BY last_at DESC, t.ref_key LIMIT %(recent)s
                       ) r
                   ) END AS recent_refs,
                   CASE WHEN %(counterparts)s::boolean THEN (
                       SELECT COALESCE(jsonb_agg(peer ORDER BY newest DESC, peer), '[]'::jsonb)
                       FROM (
                           SELECT peer, max(x.created_at) AS newest
                           FROM (
                               SELECT r.session_id AS peer, m.id
                               FROM agent_chat.messages m JOIN agent_chat.recipients r ON r.message_id = m.id
                               WHERE m.sender_session_id = s.id
                               UNION ALL
                               SELECT m.sender_session_id, r.message_id
                               FROM agent_chat.recipients r JOIN agent_chat.messages m ON m.id = r.message_id
                               WHERE r.session_id = s.id
                               UNION ALL
                               SELECT parent.sender_session_id, reply.id
                               FROM agent_chat.messages reply
                               JOIN agent_chat.messages parent ON parent.id = reply.reply_to
                               WHERE reply.sender_session_id = s.id AND parent.body IS NOT NULL
                                 AND parent.expires_at > clock_timestamp()
                               UNION ALL
                               SELECT reply.sender_session_id, reply.id
                               FROM agent_chat.messages parent
                               JOIN agent_chat.messages reply ON reply.reply_to = parent.id
                               WHERE parent.sender_session_id = s.id AND parent.body IS NOT NULL
                                 AND parent.expires_at > clock_timestamp()
                           ) links
                           JOIN agent_chat.messages x ON x.id = links.id
                           WHERE x.room_id = %(room)s AND x.body IS NOT NULL AND x.expires_at > clock_timestamp()
                             AND peer IS NOT NULL AND peer <> s.id
                           GROUP BY peer ORDER BY newest DESC, peer LIMIT %(recent_counterparts)s
                       ) counterpart
                   ) END AS recent_counterparts,
                   CASE WHEN %(rooms)s::boolean THEN COALESCE((
                       SELECT array_agg(r.slug ORDER BY (r.slug <> 'homelab'), r.slug)
                       FROM agent_chat.memberships rm
                       JOIN agent_chat.rooms r ON r.id = rm.room_id
                       JOIN agent_chat.principal_rooms caller_pr ON caller_pr.room_id = rm.room_id
                       JOIN agent_chat.principal_rooms target_pr
                         ON target_pr.room_id = rm.room_id AND target_pr.principal_id = p.id
                       WHERE rm.session_id = s.id AND caller_pr.principal_id = %(caller_principal)s
                   ), ARRAY[]::text[]) END AS rooms
            FROM agent_chat.memberships m JOIN agent_chat.sessions s ON s.id = m.session_id
            JOIN agent_chat.principals p ON p.id = s.principal_id
            JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id AND pr.room_id = m.room_id
            LEFT JOIN agent_chat.instances i ON i.session_id = s.id AND i.ended_at IS NULL
            CROSS JOIN LATERAL (
                SELECT COALESCE(i.heartbeat_at > clock_timestamp() - make_interval(secs => %(lease)s), false) AS online
            ) liveness
            LEFT JOIN LATERAL (
                SELECT jsonb_agg(jsonb_build_object('ref_key', x.ref_key, 'created_at', x.created_at)
                                 ORDER BY x.created_at DESC) AS refs
                FROM (
                    SELECT t.ref_key, root.created_at
                    FROM agent_chat.threads t
                    JOIN agent_chat.messages root ON root.id = t.root_message_id
                    WHERE t.room_id = %(room)s AND t.ref_key LIKE 'pr:%%' AND root.sender_session_id = s.id
                      AND root.body IS NOT NULL AND root.expires_at > clock_timestamp()
                    ORDER BY root.created_at DESC
                    LIMIT 20
                ) x
            ) announced ON true
            WHERE m.room_id = %(room)s AND NOT p.revoked AND (%(after)s::uuid IS NULL OR s.id > %(after)s)
              AND (NOT %(online)s::boolean OR liveness.online)
              AND (%(harness)s::text IS NULL OR p.harness = %(harness)s)
              AND (%(host)s::text IS NULL OR p.host = %(host)s)
              AND (%(repository)s::text IS NULL OR (liveness.online
                   AND EXISTS (SELECT 1 FROM jsonb_each(i.repositories) AS entry
                               WHERE entry.value ? %(repository)s::text)))
              AND (%(ref)s::text IS NULL OR EXISTS (
                   SELECT 1 FROM agent_chat.threads t JOIN agent_chat.messages x ON x.thread_id = t.id
                   WHERE t.room_id = %(room)s AND t.ref_key = %(ref)s AND x.sender_session_id = s.id
                     AND x.body IS NOT NULL AND x.expires_at > clock_timestamp()))
              AND (%(q)s::text IS NULL OR strpos(lower(s.label), lower(%(q)s::text)) > 0
                   OR strpos(lower(COALESCE(s.title, '')), lower(%(q)s::text)) > 0)
            ORDER BY """
            + order
            + " LIMIT %(limit)s",
            {
                "lease": LEASE_SECONDS,
                "room": room,
                "after": after,
                "online": online,
                "harness": harness,
                "host": host,
                "repository": repository,
                "ref": ref,
                "q": q,
                # Computed per row only when read: by the activity order, or when `fields` names the key.
                "seen": activity or (names is not None and "last_seen_at" in names),
                "refs": names is not None and "recent_refs" in names,
                "recent": RECENT_REFS,
                "counterparts": names is not None and "recent_counterparts" in names,
                "recent_counterparts": RECENT_COUNTERPARTS,
                "rooms": names is not None and "rooms" in names,
                "caller_principal": actor.principal_id,
                "limit": limit + 1,
            },
        ).fetchall()
        page = rows[:limit]
        for row in page:
            announced = []
            for ref_row in row.pop("announced_refs") or []:
                parts = pr_ref_parts(ref_row["ref_key"])
                if parts is not None:
                    announced.append(
                        {
                            "ref_key": ref_row["ref_key"],
                            "repository": parts[0],
                            "number": parts[1],
                            "created_at": ref_row["created_at"],
                        }
                    )
            row["announced_prs"] = announced
            # A lapsed lease cannot resume (only a fresh join revives the session): never report its last beat.
            # The work declaration belongs to the live instance, so an offline row keeps its historical lane
            # but reports no repositories; otherwise abandoned work would look current.
            if not row["online"]:
                row["native_state"] = "unknown"
                row["stopped"] = row["plan_mode"] = True
                row["wake_ready"] = False
                row["repositories"] = {}
        # The activity order has no continuation: its sort key moves while a caller would page.
        next_session = page[-1]["session_id"] if len(rows) > limit and not activity else None
        # Project last: the continuation above and the offline blanking read keys the caller may not name.
        if names is None:
            for row in page:
                del row["last_seen_at"], row["recent_refs"], row["model"], row["recent_counterparts"], row["rooms"]
        else:
            page = [{name: row[name] for name in names} for row in page]
        # The mark is a room fact: it does not depend on the page, the `online` filter or the holder's lease.
        live = roles.current_all(db, room)
        # Credential expiry can pass during the wait for the authorization locks or the reads above.
        require_current(db, actor, access)
        return {
            "participants": page,
            "next_session_id": next_session,
            "roles": live,
            "pm": live["pm"],
        }
