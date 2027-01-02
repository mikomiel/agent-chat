"""Logical sessions survive resume; a process binding never does."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.errors import CheckViolation, UniqueViolation
from psycopg.types.json import Jsonb

from . import deliveries, events
from .auth import lock_actor, lock_agent, require_current, require_live
from .models import (
    DELIVERY_MAX_AGE_SECONDS,
    LEASE_SECONDS,
    MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR,
    MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    MAX_REGISTRATIONS_PER_PRINCIPAL_HOUR,
    QUOTA_WINDOW_SECONDS,
    ROOM_SLUG_PATTERN,
    Actor,
    ChatError,
    Forge,
    Heartbeat,
    LaneDeclaration,
    Registration,
    RoomJoin,
    RoomRoute,
    TitleDeclaration,
    WorkDeclaration,
    resolve_work_rooms,
)
from .protocol import session_label
from .rooms import visible


def _quota(db: Connection[dict[str, Any]], principal: UUID, live_limit: int) -> None:
    """Refuse a new instance beyond the principal's live or hourly caps; `register` holds the principal's lock."""
    live = db.execute(
        """
        SELECT count(*) AS n FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
        WHERE s.principal_id = %s AND i.ended_at IS NULL
          AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %s)
    """,
        (principal, LEASE_SECONDS),
    ).fetchone()
    recent = db.execute(
        """
        SELECT count(*) AS n FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
        WHERE s.principal_id = %s AND i.created_at > clock_timestamp() - make_interval(secs => %s)
    """,
        (principal, QUOTA_WINDOW_SECONDS),
    ).fetchone()
    assert live is not None and recent is not None
    if live["n"] >= live_limit:
        raise ChatError("INSTANCE_LIMIT", log_fields=f"principal={principal} limit={live_limit}")
    if recent["n"] >= MAX_REGISTRATIONS_PER_PRINCIPAL_HOUR:
        raise ChatError("REGISTRATION_LIMIT")


def _binding_digest_taken(
    db: Connection[dict[str, Any]], actor: Actor, request: Registration, connection_key_hash: str | None
) -> bool:
    """Whether the instance token digest or connection key digest conflicts with a principal credential, an instance
    token, or a connection key digest ever bound to another principal (live, ended, lapsed or revoked). The caller
    holds the event clock, so no other registration commits between this read and its insert."""
    if connection_key_hash is None:
        return (
            db.execute(
                "SELECT 1 AS taken FROM agent_chat.connection_key_owners WHERE connection_key_hash = %s LIMIT 1",
                (request.instance_token_hash,),
            ).fetchone()
            is not None
        )
    if connection_key_hash == request.instance_token_hash:
        return True
    conflict = db.execute(
        """
        SELECT 1 AS taken
        WHERE EXISTS (SELECT 1 FROM agent_chat.principals WHERE credential_hash = %(key)s)
           OR EXISTS (SELECT 1 FROM agent_chat.instances WHERE token_hash = %(key)s)
           OR EXISTS (SELECT 1 FROM agent_chat.connection_key_owners WHERE connection_key_hash = %(token)s)
           OR EXISTS (
               SELECT 1 FROM agent_chat.connection_key_owners
               WHERE connection_key_hash = %(key)s AND principal_id <> %(principal)s
           )
    """,
        {"key": connection_key_hash, "token": request.instance_token_hash, "principal": actor.principal_id},
    ).fetchone()
    return conflict is not None


def _apply_work(
    db: Connection[dict[str, Any]],
    actor: Actor,
    repositories: Mapping[Forge, tuple[str, ...]],
    room_routes: Mapping[str, RoomRoute] | None = None,
) -> dict[str, Any]:
    """Store the declaration and join the granted rooms resolved for it. The caller holds the transaction and already
    locked the target instance (and the session)."""
    row = db.execute(
        """
        UPDATE agent_chat.instances SET repositories = %s::jsonb
        WHERE id = %s
        RETURNING id AS instance_id, repositories
        """,
        (Jsonb(repositories), actor.instance_id),
    ).fetchone()
    assert row is not None
    wanted = resolve_work_rooms(repositories, room_routes)
    # Lock every grant before the first membership, as `rooms.visible` and `auth._lock_room_grants` do.
    granted = db.execute(
        """
        SELECT r.id, r.slug FROM agent_chat.rooms r JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
        WHERE pr.principal_id = %s ORDER BY r.id FOR SHARE OF pr
    """,
        (actor.principal_id,),
    ).fetchall()
    for room in granted:
        if room["slug"] in wanted:
            db.execute(
                "INSERT INTO agent_chat.memberships VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (room["id"], actor.session_id),
            )
    return row


def register(
    db: Connection[dict[str, Any]],
    actor: Actor,
    request: Registration,
    *,
    connection_key_hash: str | None = None,
    names: bool = False,
    live_limit: int = MAX_LIVE_INSTANCES_PER_PRINCIPAL,
    room_routes: Mapping[str, RoomRoute] | None = None,
) -> dict[str, Any]:
    if actor.session_id is not None or actor.instance_id is not None:
        raise ChatError("SESSION_FORBIDDEN")
    if actor.browser_session_hash is not None or actor.credential_hash is None:
        raise ChatError("UNAUTHENTICATED")
    try:
        with db.transaction():
            principal = db.execute(
                """
                SELECT host, harness FROM agent_chat.principals
                WHERE id = %s AND kind = 'agent' AND credential_hash = %s AND NOT revoked FOR SHARE
            """,
                (actor.principal_id, actor.credential_hash),
            ).fetchone()
            if principal is None:
                raise ChatError("UNAUTHENTICATED")
            # Shared principal locks do not exclude one another. This lock serializes one principal's registrations
            # so the quota counts are exact. It follows the principal lock and precedes every session and instance
            # lock, so no registration waits on it while holding a row its holder needs.
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('agent_chat.register:' || %s::text, 0))",
                (actor.principal_id,),
            )
            room = db.execute(
                """
                SELECT r.id, r.slug, r.label
                FROM agent_chat.rooms r JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
                WHERE r.slug = 'homelab' AND pr.principal_id = %s FOR SHARE OF pr
            """,
                (actor.principal_id,),
            ).fetchone()
            if room is None:
                raise ChatError("ROOM_FORBIDDEN")
            if (
                db.execute(
                    "SELECT 1 FROM agent_chat.principals WHERE credential_hash = %s", (request.instance_token_hash,)
                ).fetchone()
                is not None
            ):
                raise ChatError("BINDING_CONFLICT")
            # Prune takes the event clock before its membership snapshot, so this
            # registration takes the same lock before its session and instance
            # writes: a batch that saw no open instance cannot then delete the
            # membership the new instance relies on. Taken after the
            # grant read, not while a room grant is waited on.
            events.lock(db)
            if _binding_digest_taken(db, actor, request, connection_key_hash):
                raise ChatError("BINDING_CONFLICT")
            db.execute(
                """
                INSERT INTO agent_chat.sessions(id, principal_id, native_session_id, label)
                VALUES (%s, %s, %s, %s) ON CONFLICT (principal_id, native_session_id) DO NOTHING
            """,
                (
                    uuid4(),
                    actor.principal_id,
                    request.native_session_id,
                    session_label(principal["harness"], principal["host"], request.native_session_id),
                ),
            )
            session = db.execute(
                """
                SELECT id, label, title FROM agent_chat.sessions
                WHERE principal_id = %s AND native_session_id = %s FOR UPDATE
            """,
                (actor.principal_id, request.native_session_id),
            ).fetchone()
            assert session is not None
            previous = db.execute(
                """
                SELECT id, token_hash, connection_key_hash, ended_at IS NULL AND
                    heartbeat_at > clock_timestamp() - make_interval(secs => %s) AS live
                FROM agent_chat.instances WHERE session_id = %s AND boot_id = %s FOR UPDATE
            """,
                (LEASE_SECONDS, session["id"], request.boot_id),
            ).fetchone()
            if previous is not None:
                if previous["token_hash"] != request.instance_token_hash:
                    raise ChatError("BINDING_CONFLICT")
                if not previous["live"]:
                    raise ChatError("STALE_INSTANCE")
                # A live binding keeps the key digest of its first registration: a repeat that changes, adds or omits
                # it is refused and changes nothing. After the lease the client gets the answer that makes it start a
                # new boot ID.
                if previous["connection_key_hash"] != connection_key_hash:
                    raise ChatError("BINDING_CONFLICT")
                instance_id = previous["id"]
            else:
                current = db.execute(
                    """
                    SELECT id, heartbeat_at > clock_timestamp() - make_interval(secs => %s) AS live
                    FROM agent_chat.instances WHERE session_id = %s AND ended_at IS NULL FOR UPDATE
                """,
                    (LEASE_SECONDS, session["id"]),
                ).fetchone()
                if current is not None:
                    if current["live"]:
                        raise ChatError("BINDING_CONFLICT")
                    db.execute(
                        "UPDATE agent_chat.instances SET ended_at = clock_timestamp() WHERE id = %s", (current["id"],)
                    )
                _quota(db, actor.principal_id, live_limit)
                instance_id = uuid4()
                db.execute(
                    """
                    INSERT INTO agent_chat.instances(
                        id, session_id, boot_id, token_hash, connection_key_hash, lane, lane_since)
                    VALUES (%s, %s, %s, %s, %s, %s::text,
                            CASE WHEN %s::text IS NULL THEN NULL ELSE clock_timestamp() END)
                """,
                    (
                        instance_id,
                        session["id"],
                        request.boot_id,
                        request.instance_token_hash,
                        connection_key_hash,
                        request.lane,
                        request.lane,
                    ),
                )
            if request.repositories is not None:
                _apply_work(
                    db,
                    Actor(
                        actor.principal_id,
                        session["id"],
                        instance_id,
                        actor.browser_session_hash,
                        actor.credential_hash,
                    ),
                    request.repositories,
                    room_routes,
                )
            db.execute(
                "INSERT INTO agent_chat.memberships VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (room["id"], session["id"]),
            )
            binding = {
                "session_id": session["id"],
                "instance_id": instance_id,
                "room_id": room["id"],
                "host": principal["host"],
                "harness": principal["harness"],
            }
            # Added only on request: a client that does not ask gets the same five keys.
            if names:
                binding.update(
                    room_slug=room["slug"],
                    room_label=room["label"],
                    session_label=session["label"],
                    session_title=session["title"],
                )
            return binding
    except CheckViolation:
        # A declaration the model's size estimate admitted but the database's jsonb text form refused.
        raise ChatError("INVALID_REQUEST") from None
    except UniqueViolation:
        # A reused token hash conflicts; its value never enters an HTTP error or log.
        raise ChatError("BINDING_CONFLICT") from None


def heartbeat(db: Connection[dict[str, Any]], actor: Actor, request: Heartbeat) -> dict[str, Any]:
    with db.transaction():
        # Metadata belongs to the live instance. Lock the session exclusively before changing it.
        set_title = "title" in request.model_fields_set
        set_model = "model" in request.model_fields_set
        if lock_actor(db, actor, exclusive_session=set_title or set_model) != "instance":
            raise ChatError("SESSION_FORBIDDEN")
        if set_title or set_model:
            db.execute(
                """
                UPDATE agent_chat.sessions
                SET title = CASE WHEN %(set_title)s THEN %(title)s ELSE title END,
                    model = CASE WHEN %(set_model)s THEN %(model)s ELSE model END
                WHERE id = %(session)s AND (
                    (%(set_title)s AND title IS DISTINCT FROM %(title)s)
                    OR (%(set_model)s AND model IS DISTINCT FROM %(model)s)
                )
                """,
                {"session": actor.session_id, "set_title": set_title, "title": request.title,
                 "set_model": set_model, "model": request.model},
            )
        row = db.execute(
            """
            UPDATE agent_chat.instances SET heartbeat_at = clock_timestamp(), native_state = %s,
                stopped = %s, plan_mode = %s, wake_ready = %s WHERE id = %s
            RETURNING id AS instance_id, heartbeat_at, native_state, stopped, plan_mode, wake_ready
        """,
            (request.native_state, request.stopped, request.plan_mode, request.wake_ready, actor.instance_id),
        ).fetchone()
        assert row is not None
        return row


def declare_title(db: Connection[dict[str, Any]], actor: Actor, request: TitleDeclaration) -> dict[str, Any]:
    """Set or clear the session's title, and nothing of its instance: a title is no sign of life or native state."""
    with db.transaction():
        if lock_actor(db, actor, exclusive_session=True, shared_instance=True) != "instance":
            raise ChatError("SESSION_FORBIDDEN")
        row = db.execute(
            "UPDATE agent_chat.sessions SET title = %s WHERE id = %s RETURNING id AS session_id, title",
            (request.title, actor.session_id),
        ).fetchone()
        assert row is not None
        return row


def declare_work(
    db: Connection[dict[str, Any]],
    actor: Actor,
    request: WorkDeclaration,
    *,
    room_routes: Mapping[str, RoomRoute] | None = None,
) -> dict[str, Any]:
    """Set or clear the live instance's work map and join the granted rooms resolved for the declared repositories.
    It creates no room or grant, and no declaration removes a membership. `rooms` lists every joined room."""
    try:
        with db.transaction():
            lock_agent(db, actor)
            row = _apply_work(db, actor, request.repositories, room_routes)
            # Also refuses a lease that expired during the lock waits above, which rolls the whole declaration back.
            row["rooms"] = visible(db, actor)
            return row
    except CheckViolation:
        # A declaration the model's size estimate admitted but the database's jsonb text form refused.
        raise ChatError("INVALID_REQUEST") from None


def _is_uuid_text(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def join_for_publication(db: Connection[dict[str, Any]], actor: Actor, room: UUID) -> None:
    """Join `room` when the publishing session's principal is granted it and the session is not yet a member. The
    caller holds the clock and the transaction, so a refused publication also undoes the join. An ungranted or unknown
    room changes nothing: the publication then refuses it as before."""
    missing = db.execute(
        """
        SELECT 1 FROM agent_chat.principal_rooms pr
        WHERE pr.principal_id = %s AND pr.room_id = %s AND NOT EXISTS (
            SELECT 1 FROM agent_chat.memberships m WHERE m.room_id = pr.room_id AND m.session_id = %s
        )
    """,
        (actor.principal_id, room, actor.session_id),
    ).fetchone()
    if missing is None:
        return
    lock_agent(db, actor)
    db.execute(
        """
        INSERT INTO agent_chat.memberships
        SELECT room_id, %s FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s
        FOR SHARE
        ON CONFLICT DO NOTHING
    """,
        (actor.session_id, actor.principal_id, room),
    )


def join_rooms(db: Connection[dict[str, Any]], actor: Actor, request: RoomJoin) -> dict[str, Any]:
    """Additively join one or more granted rooms by slug or UUID.

    Never creates a room, never creates or widens a grant, and never removes an existing membership.
    Unknown and ungranted rooms both report `ROOM_FORBIDDEN` so ungranted room existence never leaks.
    """
    with db.transaction():
        lock_agent(db, actor)
        granted = db.execute(
            """
            SELECT r.id, r.slug FROM agent_chat.rooms r
            JOIN agent_chat.principal_rooms pr ON pr.room_id = r.id
            WHERE pr.principal_id = %s ORDER BY r.id FOR SHARE OF r, pr
        """,
            (actor.principal_id,),
        ).fetchall()
        memberships = db.execute(
            "SELECT room_id FROM agent_chat.memberships WHERE session_id = %s ORDER BY room_id FOR SHARE",
            (actor.session_id,),
        ).fetchall()
        existing = {row["room_id"] for row in memberships}
        by_slug = {row["slug"]: row for row in granted}
        by_id = {str(row["id"]): row for row in granted}
        joined: list[str] = []
        already_joined: list[str] = []
        refused: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw in request.rooms:
            if raw in seen:
                continue
            seen.add(raw)
            is_uuid = _is_uuid_text(raw)
            if not is_uuid and not re.fullmatch(ROOM_SLUG_PATTERN, raw):
                refused.append({"room": raw, "reason": "INVALID_ROOM"})
                continue
            # As every other room selector resolves: a 36-character UUID is a room ID, even when a room has it as
            # its slug; any other text is a slug first and then an ID.
            if is_uuid and len(raw) == 36:
                target = by_id.get(str(UUID(raw)))
            else:
                target = by_slug.get(raw) or (by_id.get(str(UUID(raw))) if is_uuid else None)
            if target is None:
                refused.append({"room": raw, "reason": "ROOM_FORBIDDEN"})
                continue
            if target["id"] in existing:
                if target["slug"] not in already_joined and target["slug"] not in joined:
                    already_joined.append(target["slug"])
                continue
            db.execute(
                "INSERT INTO agent_chat.memberships VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (target["id"], actor.session_id),
            )
            existing.add(target["id"])
            joined.append(target["slug"])
        rooms = visible(db, actor)
        return {
            "joined": joined,
            "already_joined": already_joined,
            "refused": refused,
            "rooms": rooms,
        }


def declare_lane(db: Connection[dict[str, Any]], actor: Actor, request: LaneDeclaration) -> dict[str, Any]:
    """Set or clear the advisory lane. Nothing reads it for authorization, delivery or admission."""
    with db.transaction():
        lock_agent(db, actor)
        # `lane_since` moves only when the value changes; a repeat keeps the declaration's age.
        row = db.execute(
            """
            UPDATE agent_chat.instances
            SET lane = %s::text,
                lane_since = CASE WHEN %s::text IS NULL THEN NULL
                                  WHEN lane IS DISTINCT FROM %s::text THEN clock_timestamp() ELSE lane_since END
            WHERE id = %s
            RETURNING id AS instance_id, lane, lane_since,
                      floor(extract(epoch FROM clock_timestamp() - lane_since))::integer AS lane_age_seconds
        """,
            (request.lane, request.lane, request.lane, actor.instance_id),
        ).fetchone()
        assert row is not None
        return row


def end(db: Connection[dict[str, Any]], actor: Actor) -> dict[str, Any]:
    with db.transaction():
        # End also settles abandoned reservations; preserve clock-first ordering.
        events.lock(db)
        # A repeated end may close only this same old binding, never its replacement.
        lock_agent(db, actor, allow_closed=True)
        row = db.execute(
            """
            UPDATE agent_chat.instances SET ended_at = COALESCE(ended_at, clock_timestamp()),
                native_state = 'unknown', stopped = true, plan_mode = true, wake_ready = false WHERE id = %s
            RETURNING id AS instance_id, ended_at
        """,
            (actor.instance_id,),
        ).fetchone()
        assert row is not None
        deliveries.reconcile(db, instance_id=actor.instance_id)
        return row


def status(db: Connection[dict[str, Any]], actor: Actor, *, delivery_enabled: bool = False) -> dict[str, Any]:
    with db.transaction():
        lock_agent(db, actor, read=True)
        allowed = visible(db, actor, read=True)
        state = db.execute(
            """
            SELECT s.id AS session_id, s.label, s.title, s.muted, i.id AS instance_id,
                   i.heartbeat_at, i.native_state, i.stopped, i.plan_mode, i.wake_ready,
                   i.lane, i.lane_since, i.repositories,
                   floor(extract(epoch FROM clock_timestamp() - i.lane_since))::integer AS lane_age_seconds,
                   i.heartbeat_at > clock_timestamp() - make_interval(secs => %s) AS online
            FROM agent_chat.sessions s JOIN agent_chat.instances i ON i.session_id = s.id
            WHERE i.id = %s
        """,
            (LEASE_SECONDS, actor.instance_id),
        ).fetchone()
        assert state is not None
        counts = db.execute(
            """
            -- Only deliverable kinds are gated by consultation.open; fresh status and coordination rows remain
            -- visible in status.pending for pull-only clients even inside a closed consultation.
            SELECT count(*) FILTER (
                WHERE r.handed_at IS NULL
                  AND r.uncertainty_reason IS NULL
                  AND r.stored_at > clock_timestamp() - make_interval(secs => %(max_age)s)
                  AND (m.kind NOT IN ('question', 'consultation', 'reply') OR consultation.open)
                  AND retry.refusal IS DISTINCT FROM 'DELIVERY_CLOSED'
                  AND retry.refusal IS DISTINCT FROM 'DELIVERY_EXHAUSTED'
            ) AS pending,
                   count(*) FILTER (WHERE r.uncertainty_reason IS NOT NULL) AS uncertain
            FROM agent_chat.recipients r JOIN agent_chat.messages m ON m.id = r.message_id
            JOIN agent_chat.threads t ON t.id = m.thread_id
            """
            + deliveries.CONSULTATION
            + deliveries.MEMBER_RETRY
            + """
            WHERE r.session_id = %(session)s AND m.room_id = ANY(%(rooms)s::uuid[])
              AND m.body IS NOT NULL AND m.expires_at > clock_timestamp()
              -- IS DISTINCT FROM keeps operator messages (sender_session_id IS NULL) eligible.
              AND m.sender_session_id IS DISTINCT FROM r.session_id
              AND r.acknowledged_at IS NULL AND r.replying_message_id IS NULL
        """,
            {
                **deliveries.consultation_params(),
                **deliveries.retry_params(),
                "max_age": DELIVERY_MAX_AGE_SECONDS,
                "session": actor.session_id,
                "rooms": [room["id"] for room in allowed],
            },
        ).fetchone()
        state.update(counts or {})
        assert actor.session_id is not None
        state.update(
            rooms=allowed,
            delivery_supported=delivery_enabled,
            wake_budget=deliveries.budget(db, actor.session_id) if delivery_enabled else None,
        )
        # Fence against time-based lease expiry before the counts/budget queries ran while locks are still held.
        require_live(db, actor)
        return state


def record_principal_toggle(db: Connection[dict[str, Any]], principal_id: UUID) -> None:
    """Enforce and record one rolling-hour principal control toggle, pruning expired rows for that principal."""
    db.execute(
        "DELETE FROM agent_chat.principal_toggle_ledger "
        "WHERE principal_id = %s AND occurred_at <= clock_timestamp() - make_interval(secs => %s)",
        (principal_id, QUOTA_WINDOW_SECONDS),
    )
    toggled = db.execute(
        "SELECT count(*) AS n FROM agent_chat.principal_toggle_ledger "
        "WHERE principal_id = %s AND occurred_at > clock_timestamp() - make_interval(secs => %s)",
        (principal_id, QUOTA_WINDOW_SECONDS),
    ).fetchone()
    assert toggled is not None
    if toggled["n"] >= MAX_CONTROL_TOGGLES_PER_PRINCIPAL_HOUR:
        raise ChatError("PUBLICATION_LIMIT")
    db.execute("INSERT INTO agent_chat.principal_toggle_ledger (principal_id) VALUES (%s)", (principal_id,))


def mute(db: Connection[dict[str, Any]], actor: Actor, session: UUID, muted: bool) -> dict[str, Any]:
    with db.transaction():
        events.lock(db)
        # Self mutation needs the session UPDATE lock before the instance lock.
        # Upgrading SHARE afterwards would deadlock against a concurrent heartbeat.
        access = lock_actor(db, actor, exclusive_session=True)
        operator = access == "operator"
        if not operator and actor.session_id != session:
            raise ChatError("SESSION_FORBIDDEN")
        if operator:
            owner = db.execute("SELECT principal_id FROM agent_chat.sessions WHERE id = %s", (session,)).fetchone()
            if (
                owner is None
                or db.execute(
                    "SELECT id FROM agent_chat.principals WHERE id = %s AND NOT revoked FOR SHARE",
                    (owner["principal_id"],),
                ).fetchone()
                is None
            ):
                raise ChatError("NOT_FOUND")
        target = db.execute(
            "SELECT principal_id, muted FROM agent_chat.sessions WHERE id = %s FOR UPDATE", (session,)
        ).fetchone()
        if target is None:
            raise ChatError("NOT_FOUND")
        target_rooms = db.execute(
            """
            SELECT m.room_id FROM agent_chat.memberships m
            JOIN agent_chat.principal_rooms pr ON pr.room_id = m.room_id
            JOIN agent_chat.principals p ON p.id = pr.principal_id
            WHERE m.session_id = %s AND pr.principal_id = %s AND NOT p.revoked
            FOR SHARE OF pr, m, p
        """,
            (session, target["principal_id"]),
        ).fetchall()
        room_ids = {row["room_id"] for row in target_rooms}
        if operator:
            permitted = {row["id"] for row in visible(db, actor)}
            # This is one global session flag; partial room access cannot authorize
            # changing that flag for hidden rooms.
            if not room_ids or not room_ids.issubset(permitted):
                raise ChatError("NOT_FOUND")
        require_current(db, actor, access)
        if target["muted"] != muted:
            if actor.session_id is not None:
                record_principal_toggle(db, actor.principal_id)
            db.execute("UPDATE agent_chat.sessions SET muted = %s WHERE id = %s", (muted, session))
            for room in sorted(room_ids):
                events.append(db, room, "control", session=session)
        return {"session_id": session, "muted": muted}
