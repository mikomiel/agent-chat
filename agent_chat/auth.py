"""Token purposes and transaction-time fences shared by session and message operations."""

from __future__ import annotations

import hmac
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from psycopg import Connection

from .models import LEASE_SECONDS, Actor, ChatError, ProducerActor
from .protocol import connection_key_digest, token_digest

Access = Literal["operator", "instance", "viewer"]


@dataclass(frozen=True)
class ConnectionSelector:
    """A route that accepts a connection key gives this to `authenticate`; without it a key is refused."""

    native_session_id: str | None = field(repr=False)


def live_under_key(db: Connection[dict[str, Any]], digest: str) -> list[dict[str, Any]]:
    """Every live instance that registered the connection key with this digest."""
    return db.execute(
        """
        SELECT p.id AS principal_id, s.id AS session_id, i.id AS instance_id, s.native_session_id
        FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
        JOIN agent_chat.principals p ON p.id = s.principal_id
        WHERE i.connection_key_hash = %s AND NOT p.revoked AND i.ended_at IS NULL
          AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %s)
    """,
        (digest, LEASE_SECONDS),
    ).fetchall()


def _resolve_connection(db: Connection[dict[str, Any]], digest: str, selector: ConnectionSelector) -> Actor:
    """The one live instance that the key and the selector name; never a guess such as the latest one. The rows are
    not locked here: `lock_actor` later refuses a lease that ended in between, as for an instance token."""
    named = live_under_key(db, digest)
    if not named:
        raise ChatError("NOT_JOINED")
    # Registration keeps a key digest with one principal; this check still fails closed on pre-existing shared state.
    if len({row["principal_id"] for row in named}) != 1:
        raise ChatError("AMBIGUOUS_CONNECTION")
    if selector.native_session_id is not None:
        # A selector that matches nothing is refused also when one instance is live: it names another session.
        named = [row for row in named if row["native_session_id"] == selector.native_session_id]
    if len(named) != 1:
        raise ChatError("AMBIGUOUS_CONNECTION")
    return Actor(named[0]["principal_id"], named[0]["session_id"], named[0]["instance_id"])


def authenticate(
    db: Connection[dict[str, Any]],
    token: str,
    *,
    registration: bool = False,
    connection: ConnectionSelector | None = None,
) -> Actor:
    if connection is not None and (key := connection_key_digest(token)) is not None:
        return _resolve_connection(db, key, connection)
    digest = token_digest(token)
    principal = db.execute(
        """
        SELECT id FROM agent_chat.principals
        WHERE credential_hash = %s AND NOT revoked AND kind = %s
    """,
        (digest, "agent" if registration else "operator"),
    ).fetchone()
    if principal is not None:
        return Actor(principal["id"], None, None, credential_hash=digest)
    if not registration:
        instance = db.execute(
            """
            SELECT p.id AS principal_id, s.id AS session_id, i.id AS instance_id, s.native_session_id
            FROM agent_chat.instances i JOIN agent_chat.sessions s ON s.id = i.session_id
            JOIN agent_chat.principals p ON p.id = s.principal_id
            WHERE i.token_hash = %s AND NOT p.revoked
              AND NOT EXISTS (SELECT 1 FROM agent_chat.principals WHERE credential_hash = %s)
        """,
            (digest, digest),
        ).fetchone()
        if instance is not None:
            # A selector never moves the token to another session: one that names another is refused.
            if connection is not None and connection.native_session_id not in (None, instance["native_session_id"]):
                raise ChatError("AMBIGUOUS_CONNECTION")
            return Actor(instance["principal_id"], instance["session_id"], instance["instance_id"])
    raise ChatError("UNAUTHENTICATED")


def authenticate_producer(db: Connection[dict[str, Any]], token: str) -> ProducerActor:
    """Match only a live producer credential. `authenticate` never accepts one, so a producer token reaches
    no route except the one that calls this."""
    digest = token_digest(token)
    principal = db.execute(
        """
        SELECT id, host, producer FROM agent_chat.principals
        WHERE credential_hash = %s AND kind = 'producer' AND NOT revoked
    """,
        (digest,),
    ).fetchone()
    if principal is None:
        raise ChatError("UNAUTHENTICATED")
    return ProducerActor(principal["id"], principal["host"], principal["producer"], digest)


def lock_producer(db: Connection[dict[str, Any]], actor: ProducerActor, room: UUID) -> ProducerActor:
    """Caller holds a transaction. Lock the live principal still bearing the authenticated credential digest, then its
    grant to the room, and return the identity those locked rows carry."""
    principal = db.execute(
        """
        SELECT host, producer FROM agent_chat.principals
        WHERE id = %s AND kind = 'producer' AND credential_hash = %s AND NOT revoked FOR SHARE
    """,
        (actor.principal_id, actor.credential_hash),
    ).fetchone()
    if principal is None:
        raise ChatError("UNAUTHENTICATED")
    allowed = db.execute(
        "SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = %s FOR SHARE",
        (actor.principal_id, room),
    ).fetchone()
    if allowed is None:
        raise ChatError("ROOM_FORBIDDEN")
    return ProducerActor(actor.principal_id, principal["host"], principal["producer"], actor.credential_hash)


def lock_actor(
    db: Connection[dict[str, Any]], actor: Actor, *, allow_closed: bool = False,
    exclusive_session: bool = False, read: bool = False, shared_instance: bool = False,
) -> Access:
    """Caller holds a transaction; lock principal, session, then instance in that order."""
    principal = db.execute(
        "SELECT kind, credential_hash FROM agent_chat.principals WHERE id = %s AND NOT revoked FOR SHARE",
        (actor.principal_id,),
    ).fetchone()
    if principal is None:
        raise ChatError("UNAUTHENTICATED")
    kind = principal["kind"]
    if kind == "viewer" and not read:
        raise ChatError("SESSION_FORBIDDEN")
    if kind in ("operator", "viewer"):
        if actor.session_id is not None or actor.instance_id is not None:
            raise ChatError("SESSION_FORBIDDEN")
        if actor.browser_session_hash is not None:
            if actor.credential_hash is not None:
                raise ChatError("UNAUTHENTICATED")
            binding = db.execute(
                """
                SELECT token_hash FROM agent_chat.browser_sessions
                WHERE token_hash = %s AND principal_id = %s
            """
                + (" FOR SHARE" if read and not exclusive_session else " FOR UPDATE"),
                (actor.browser_session_hash, actor.principal_id),
            ).fetchone()
            if binding is None:
                raise ChatError("UNAUTHENTICATED")
            require_current(db, actor, kind)
            return kind
        if kind == "viewer":
            raise ChatError("UNAUTHENTICATED")
        if (
            actor.credential_hash is None
            or not hmac.compare_digest(principal["credential_hash"], actor.credential_hash)
        ):
            raise ChatError("UNAUTHENTICATED")
        return kind
    if kind != "agent" or actor.browser_session_hash is not None or actor.credential_hash is not None:
        raise ChatError("SESSION_FORBIDDEN")
    session = db.execute(
        """
        SELECT id FROM agent_chat.sessions WHERE id = %s AND principal_id = %s
    """
        + (" FOR NO KEY UPDATE" if exclusive_session else " FOR SHARE"),
        (actor.session_id, actor.principal_id),
    ).fetchone()
    if session is None:
        raise ChatError("STALE_INSTANCE")
    # Exclusive instance locking serializes instance writes (heartbeat/end/claims) without lock upgrades;
    # read-only operations share the row so concurrent reads do not block one another while writes still wait.
    instance = db.execute(
        """
        SELECT id FROM agent_chat.instances WHERE id = %s AND session_id = %s
    """
        + (" FOR SHARE" if (read or shared_instance) else " FOR UPDATE"),
        (actor.instance_id, actor.session_id),
    ).fetchone()
    if instance is None:
        raise ChatError("STALE_INSTANCE")
    if not allow_closed:
        require_live(db, actor)
    return "instance"


def require_current(db: Connection[dict[str, Any]], actor: Actor, access: Access) -> None:
    # The principal and binding are already locked. Time, unlike those rows, can change during a later wait.
    if access == "instance":
        require_live(db, actor)
    elif actor.browser_session_hash is not None:
        binding = db.execute(
            """SELECT expires_at > clock_timestamp() AS live FROM agent_chat.browser_sessions
            WHERE token_hash = %s AND principal_id = %s""",
            (actor.browser_session_hash, actor.principal_id),
        ).fetchone()
        if binding is None or not binding["live"]:
            raise ChatError("UNAUTHENTICATED")


def require_live(db: Connection[dict[str, Any]], actor: Actor) -> None:
    """Refuse an ended or expired lease. Call it after every lock wait the operation can still incur:
    a WHERE predicate on SELECT FOR UPDATE can be evaluated before its wait, so a late request could
    otherwise act on a lease that expired while it waited."""
    live = db.execute(
        """
        SELECT ended_at IS NULL AND heartbeat_at > clock_timestamp() - make_interval(secs => %s) AS live
        FROM agent_chat.instances WHERE id = %s
    """,
        (LEASE_SECONDS, actor.instance_id),
    ).fetchone()
    assert live is not None
    if not live["live"]:
        raise ChatError("STALE_INSTANCE")


def lock_agent(
    db: Connection[dict[str, Any]], actor: Actor, *, allow_closed: bool = False, read: bool = False
) -> None:
    """`lock_actor` for operations only an agent instance may perform."""
    if lock_actor(db, actor, allow_closed=allow_closed, shared_instance=read) != "instance":
        raise ChatError("SESSION_FORBIDDEN")


def _lock_room_grants(
    db: Connection[dict[str, Any]], actor: Actor, access: Access, rooms: list[UUID], *, by_grant: bool = False
) -> None:
    """Lock the grants of `rooms`, then an instance's memberships of them, each in room order, and refuse unless all
    exist. Grants come before memberships, as `rooms.visible` locks them. The expiry check precedes the refusal, so a
    credential that lapsed during a lock wait is reported as lapsed."""
    allowed = db.execute(
        """
        SELECT 1 FROM agent_chat.principal_rooms WHERE principal_id = %s AND room_id = ANY(%s::uuid[])
        ORDER BY room_id FOR SHARE
    """,
        (actor.principal_id, rooms),
    ).fetchall()
    joined = (
        db.execute(
            """
            SELECT 1 FROM agent_chat.memberships WHERE session_id = %s AND room_id = ANY(%s::uuid[])
            ORDER BY room_id FOR SHARE
        """,
            (actor.session_id, rooms),
        ).fetchall()
        if access == "instance" and not by_grant
        else None
    )
    require_current(db, actor, access)
    if len(allowed) != len(rooms) or (joined is not None and len(joined) != len(rooms)):
        raise ChatError("ROOM_FORBIDDEN")


def authorize_room(
    db: Connection[dict[str, Any]], actor: Actor, room: UUID, *, read: bool = False, by_grant: bool = False
) -> Access:
    """Viewer authority is opt-in for reads; every default path still refuses viewer operations.

    `by_grant` is for reads that change nothing: an instance then needs its principal's grant, not a membership.

    Always derive access from locked rows, never from a caller-supplied operator shortcut.
    """
    access = lock_actor(db, actor, allow_closed=True, read=read)
    _lock_room_grants(db, actor, access, [room], by_grant=by_grant)
    return access


def member(db: Connection[dict[str, Any]], room: UUID, session: UUID) -> bool:
    """Whether the session is still authorized in the room; lock the rows that say so."""
    return (
        db.execute(
            """
            SELECT s.id FROM agent_chat.sessions s
            JOIN agent_chat.principals p ON p.id = s.principal_id
            JOIN agent_chat.principal_rooms pr ON pr.principal_id = p.id
            JOIN agent_chat.memberships m ON m.session_id = s.id AND m.room_id = pr.room_id
            WHERE s.id = %s AND m.room_id = %s AND NOT p.revoked
            FOR SHARE OF s, p, pr, m
        """,
            (session, room),
        ).fetchone()
        is not None
    )


def authorize_message_room(
    db: Connection[dict[str, Any]], actor: Actor, room: UUID, *, read: bool = False
) -> Access:
    """`authorize_room` for a room learned from a message ID: a refusal reads as NOT_FOUND, never as existence."""
    try:
        return authorize_room(db, actor, room, read=read)
    except ChatError as error:
        if error.code == "ROOM_FORBIDDEN":
            raise ChatError("NOT_FOUND") from None
        raise


def authorize_message_rooms(
    db: Connection[dict[str, Any]], actor: Actor, rooms: Iterable[UUID], *, agent_locked: bool = False
) -> Access:
    """`authorize_message_room` for every room of a batch of messages, with one grant and one membership statement.

    A refusal reads as NOT_FOUND. `agent_locked` says the caller already holds `lock_agent` in this transaction, so
    the principal, session and instance rows are not locked again; it admits an instance only, never an operator or
    a viewer, and its memberships and lease are still checked.
    """
    unique = sorted(set(rooms))
    if agent_locked:
        if actor.session_id is None or actor.instance_id is None:
            raise ChatError("SESSION_FORBIDDEN")
        access: Access = "instance"
    else:
        access = lock_actor(db, actor, allow_closed=True)
    if not unique:
        require_current(db, actor, access)
        return access
    try:
        _lock_room_grants(db, actor, access, unique)
    except ChatError as error:
        if error.code == "ROOM_FORBIDDEN":
            raise ChatError("NOT_FOUND") from None
        raise
    return access
