"""Recipient processing declarations are separate from transport evidence.

This module also owns sender receipts: a non-waking ledger that tells the sending session its message reached
`handed` or `acked` (migration 007). A `replied` receipt is the reply message itself and follows the wake rules.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal, LiteralString
from uuid import UUID, uuid4

from psycopg import Connection

from . import events, roles
from .auth import authorize_message_room, lock_actor, lock_agent, require_live
from .models import RECEIPT_FEED_LIMIT, Actor, ChatError, ReceiptDelivery
from .rooms import visible

# Kinds that carry sender receipts by default, and kinds that carry them only when the sender opted in.
# Every other kind (status, models.COORDINATION_KINDS) never does: this is an allowlist, so a new kind starts without.
RECEIPTS_BY_DEFAULT = ("question", "consultation")
RECEIPTS_ON_REQUEST = ("message", "reply")


def eligible(kind: str, requested: bool, sender_session: UUID | None) -> bool:
    """The one receipt policy. Callers apply it to an addressed message, so `addressed` is implied.

    An operator or browser publication has no sending session and nobody to notify.
    """
    if sender_session is None:
        return False
    return kind in RECEIPTS_BY_DEFAULT or (kind in RECEIPTS_ON_REQUEST and requested)


def record(
    db: Connection[dict[str, Any]], state: Literal["handed", "acked"], reached: Iterable[tuple[UUID, UUID]]
) -> None:
    """Record one sender receipt per (message, recipient) that just reached `state`, where the policy allows.

    Called only inside the transaction that made that state change, under the exclusive event clock. A repeat
    creates nothing (`ON CONFLICT DO NOTHING`). It writes no replay event and touches no delivery or wake ledger,
    so it can wake nothing.
    """
    pairs = list(reached)
    if not pairs:
        return
    senders = {
        row["id"]: row["sender_session_id"]
        for row in db.execute(
            "SELECT id, kind, sender_session_id, receipts_requested FROM agent_chat.messages "
            "WHERE id = ANY(%s::uuid[])",
            ([message for message, _recipient in pairs],),
        ).fetchall()
        if eligible(row["kind"], row["receipts_requested"], row["sender_session_id"])
    }
    rows = [(uuid4(), message, senders[message], recipient) for message, recipient in pairs if message in senders]
    if not rows:
        return
    db.execute(
        """
        INSERT INTO agent_chat.sender_receipts(id, message_id, sender_session_id, state, recipient_session_id)
        SELECT item.id, item.message_id, item.sender_session_id, %s, item.recipient_session_id
        FROM unnest(%s::uuid[], %s::uuid[], %s::uuid[], %s::uuid[])
             WITH ORDINALITY AS item(id, message_id, sender_session_id, recipient_session_id, ord)
        ORDER BY item.ord
        ON CONFLICT (message_id, recipient_session_id, state) DO NOTHING
    """,
        (state, *(list(column) for column in zip(*rows, strict=True))),
    )


_UNDELIVERED = """
    SELECT sr.id, sr.message_id, sr.state, sr.recipient_session_id, p.harness AS recipient_harness,
           p.host AS recipient_host, sr.created_at
    FROM agent_chat.sender_receipts sr JOIN agent_chat.messages m ON m.id = sr.message_id
    JOIN agent_chat.sessions s ON s.id = sr.recipient_session_id
    JOIN agent_chat.principals p ON p.id = s.principal_id
    WHERE sr.sender_session_id = %s AND sr.delivered_at IS NULL
      AND m.room_id = ANY(%s::uuid[]) AND m.body IS NOT NULL AND m.expires_at > clock_timestamp()
    ORDER BY sr.created_at, sr.id LIMIT %s
"""


def sender_feed(db: Connection[dict[str, Any]], actor: Actor, *, with_muted: bool = False) -> dict[str, Any]:
    """The live instance's own undelivered receipts, oldest first; reading marks nothing delivered.

    Only receipts of retained messages in rooms the session may still read are shown.

    `with_muted` adds the session's `muted` flag, because a receipt waits while its session is muted. The flag is read
    under the session row lock that `lock_agent` holds, so it cannot change before this read ends, and a reader needs
    no separate `status` request for it. `GET /v1/instance/receipts/feed` asks for it. The route of the released
    workers, `GET /v1/instance/receipts`, keeps its answer without it.

    It takes no event clock, which a stalled read would hold against every event writer (#176): the shared row locks
    of `lock_agent(..., read=True)` and `visible(..., read=True)` carry the authorization, so a revocation still waits
    for this read and a read that waited re-evaluates the rows, while concurrent reads of the same instance (`pending`,
    `status`, `history`, `events`) do not block one another. A clock-holding write of the same session (`send`,
    `rejoin`, `mute`, `end`, `claim`, `result`, `ack`) takes the clock first and then waits on the instance or session
    row held here.
    """
    with db.transaction():
        lock_agent(db, actor, read=True)
        rooms = [room["id"] for room in visible(db, actor, read=True)]
        rows = db.execute(_UNDELIVERED, (actor.session_id, rooms, RECEIPT_FEED_LIMIT)).fetchall()
        feed: dict[str, Any] = {"session_id": actor.session_id, "instance_id": actor.instance_id, "receipts": rows}
        if with_muted:
            session = db.execute("SELECT muted FROM agent_chat.sessions WHERE id = %s", (actor.session_id,)).fetchone()
            assert session is not None  # `lock_agent` holds the row
            feed["muted"] = session["muted"]
        # The lease can lapse during the wait for the shared locks or the reads above.
        require_live(db, actor)
        return feed


def mark_delivered(db: Connection[dict[str, Any]], actor: Actor, request: ReceiptDelivery) -> dict[str, Any]:
    """Record that the adapter output these receipts. Idempotent; IDs of another session are ignored, not disclosed.

    `delivered` lists the requested IDs the session owns, whether this call or an earlier one marked them.

    It takes no event clock either (see `sender_feed`), and `lock_agent` carries the authorization. The clock also kept
    it apart from `retention.prune`, whose delete of a tombstoned message cascades to these rows. So the messages are
    locked first, in prune's order, and held to commit. Prune never waits for this call: its redaction takes
    `FOR NO KEY UPDATE`, and its leaf delete and its end of a lapsed instance skip a row held here and do that work
    in a later pass. This call may wait for a leaf delete already in progress: one statement, in the same order,
    while it holds no receipt row. The same-session limit of `sender_feed` applies.
    """
    owned = (list(request.receipts), actor.session_id)
    with db.transaction():
        lock_agent(db, actor)
        # Prune locks messages by (expires_at, id), then deletes them and, by cascade, their receipts. The UPDATE below
        # locks receipt rows in the planner's order, which could cross that cascade. So lock the messages first, in
        # prune's order, and keep them to commit. Prune skips a message held here (`SKIP LOCKED`) and its redaction
        # takes NO KEY UPDATE, so it never waits for this call. KEY SHARE waits only for FOR UPDATE, which on messages
        # only a leaf delete takes: this call can wait for one already in progress, in this same order, holding no
        # receipt row.
        db.execute(
            """
            SELECT m.id FROM agent_chat.messages m JOIN agent_chat.sender_receipts sr ON sr.message_id = m.id
            WHERE sr.id = ANY(%s::uuid[]) AND sr.sender_session_id = %s
            ORDER BY m.expires_at, m.id FOR KEY SHARE OF m
        """,
            owned,
        )
        rows = db.execute(
            """
            UPDATE agent_chat.sender_receipts SET delivered_at = COALESCE(delivered_at, clock_timestamp())
            WHERE id = ANY(%s::uuid[]) AND sender_session_id = %s RETURNING id
        """,
            owned,
        ).fetchall()
        # The message locks and the UPDATE can wait on a row lock. Recheck the lease after those waits.
        require_live(db, actor)
        return {
            "session_id": actor.session_id,
            "instance_id": actor.instance_id,
            "delivered": sorted(row["id"] for row in rows),
        }


#: Materialized CTE matching `snapshots()`, evaluated once per distinct `page.receipt_message_id` against a single
#: `instant.now` cutoff so history and SSE frames share one consistent receipt projection in the same MVCC snapshot.
RECEIPT_MAP_CTE_SQL: LiteralString = """
    receipt_map AS MATERIALIZED (
        SELECT r.message_id,
               jsonb_agg(
                   jsonb_build_object(
                       'message_id', r.message_id,
                       'session_id', r.session_id,
                       'stored_at', r.stored_at,
                       'handed_at', r.handed_at,
                       'acknowledged_at', r.acknowledged_at,
                       'replying_message_id', r.replying_message_id,
                       'uncertainty_reason', r.uncertainty_reason,
                       'title', s.title,
                       'harness', p.harness,
                       'host', p.host,
                       'native_session_id', s.native_session_id,
                       'delivery', CASE WHEN a.id IS NOT NULL THEN jsonb_build_object(
                           'attempt', a.ordinal,
                           'outcome', CASE WHEN a.outcome IS NOT NULL THEN a.outcome
                                           WHEN a.lapsed THEN 'uncertain' ELSE 'claimed' END,
                           'reason', CASE WHEN a.outcome IS NULL AND a.lapsed THEN 'claim_expired' ELSE a.reason END
                       ) END
                   ) ORDER BY r.session_id
               ) AS receipts
        FROM (SELECT DISTINCT receipt_message_id FROM page WHERE receipt_message_id IS NOT NULL) ids
        CROSS JOIN instant
        JOIN agent_chat.recipients r ON r.message_id = ids.receipt_message_id
        JOIN agent_chat.messages rm ON rm.id = r.message_id
        JOIN agent_chat.sessions s ON s.id = r.session_id
        JOIN agent_chat.principals p ON p.id = s.principal_id
        LEFT JOIN LATERAL (
            SELECT d.id, d.ordinal, d.outcome, d.reason,
                   d.expires_at <= instant.now OR i.ended_at IS NOT NULL AS lapsed
            FROM agent_chat.delivery_attempts d JOIN agent_chat.instances i ON i.id = d.instance_id
            WHERE d.batch_id = r.delivery_batch_id AND r.message_id = ANY(d.message_ids)
            ORDER BY d.ordinal DESC LIMIT 1
        ) a ON true
        WHERE rm.expires_at > instant.now AND rm.body IS NOT NULL
        GROUP BY r.message_id
    )
"""

_SNAPSHOT_UUID_FIELDS = ("message_id", "session_id", "replying_message_id")
_SNAPSHOT_TIME_FIELDS = ("stored_at", "handed_at", "acknowledged_at")


def hydrate_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """Convert JSONB string fields from `RECEIPT_MAP_CTE_SQL` back to the Python types `snapshots()` returns."""
    row = dict(raw)
    for key in _SNAPSHOT_UUID_FIELDS:
        if row[key] is not None:
            row[key] = UUID(row[key])
    for key in _SNAPSHOT_TIME_FIELDS:
        if row[key] is not None:
            row[key] = datetime.fromisoformat(row[key])
    return row


def snapshots(db: Connection[dict[str, Any]], messages: list[UUID]) -> dict[UUID, list[dict[str, Any]]]:
    # Callers supply only authorized message IDs.
    # An unsettled claim whose reservation expired or whose instance ended is shown as the outcome
    # `deliveries.reconcile` will persist, so a dead adapter never leaves a receipt `claimed`.
    rows = db.execute(
        """
        SELECT r.message_id, r.session_id, r.stored_at, r.handed_at, r.acknowledged_at,
               r.replying_message_id, r.uncertainty_reason, s.title, p.harness, p.host, s.native_session_id,
               CASE WHEN a.id IS NOT NULL THEN jsonb_build_object(
                   'attempt', a.ordinal,
                   'outcome', CASE WHEN a.outcome IS NOT NULL THEN a.outcome
                                   WHEN a.lapsed THEN 'uncertain' ELSE 'claimed' END,
                   'reason', CASE WHEN a.outcome IS NULL AND a.lapsed THEN 'claim_expired' ELSE a.reason END
               ) END AS delivery
        FROM agent_chat.recipients r JOIN agent_chat.messages m ON m.id = r.message_id
        JOIN agent_chat.sessions s ON s.id = r.session_id
        JOIN agent_chat.principals p ON p.id = s.principal_id
        LEFT JOIN LATERAL (
            SELECT d.id, d.ordinal, d.outcome, d.reason,
                   d.expires_at <= clock_timestamp() OR i.ended_at IS NOT NULL AS lapsed
            FROM agent_chat.delivery_attempts d JOIN agent_chat.instances i ON i.id = d.instance_id
            WHERE d.batch_id = r.delivery_batch_id AND r.message_id = ANY(d.message_ids)
            ORDER BY d.ordinal DESC LIMIT 1
        ) a ON true
        WHERE r.message_id = ANY(%s::uuid[]) AND m.expires_at > clock_timestamp() AND m.body IS NOT NULL
        ORDER BY r.message_id, r.session_id
    """,
        (messages,),
    ).fetchall()
    result: dict[UUID, list[dict[str, Any]]] = {}
    for row in rows:
        result.setdefault(row["message_id"], []).append(row)
    return result


def locate(db: Connection[dict[str, Any]], actor: Actor, message: UUID) -> dict[str, Any]:
    """Caller holds the clock. This mutation helper never admits viewer access or discloses hidden IDs."""
    lock_actor(db, actor)
    row = db.execute(
        """
        SELECT id, room_id, thread_id
        FROM agent_chat.messages WHERE id = %s
    """,
        (message,),
    ).fetchone()
    if row is None:
        raise ChatError("NOT_FOUND")
    authorize_message_room(db, actor, row["room_id"])
    return row


def target(db: Connection[dict[str, Any]], actor: Actor, message: UUID) -> dict[str, Any]:
    """`locate` a message that must still be retained."""
    row = locate(db, actor, message)
    # Authorization can wait for grant locks. Evaluate expiry after those waits.
    retained = db.execute(
        "SELECT body IS NOT NULL AND expires_at > clock_timestamp() AS retained "
        "FROM agent_chat.messages WHERE id = %s",
        (message,),
    ).fetchone()
    if retained is None or not retained["retained"]:
        raise ChatError("MESSAGE_EXPIRED")
    return row


def acknowledge(db: Connection[dict[str, Any]], actor: Actor, message: UUID) -> dict[str, Any]:
    with db.transaction():
        events.lock(db)
        lock_agent(db, actor)
        parent = target(db, actor, message)
        changed = db.execute(
            """
            UPDATE agent_chat.recipients SET acknowledged_at = clock_timestamp()
            WHERE message_id = %s AND session_id = %s AND acknowledged_at IS NULL
        """,
            (message, actor.session_id),
        ).rowcount
        if changed:
            assert actor.session_id is not None
            # Its foreign-key checks can wait on row locks, so it precedes the lease recheck below.
            record(db, "acked", [(message, actor.session_id)])
            # A first acknowledgement is the holder's own action in the message's room; a repeat changes nothing.
            roles.touch(db, parent["room_id"], actor.session_id)
        # The UPDATE can wait on the recipient row lock. Recheck lease and retention after that wait.
        require_live(db, actor)
        current = next(
            (row for row in snapshots(db, [message]).get(message, []) if row["session_id"] == actor.session_id), None
        )
        if current is None:
            recipient = db.execute(
                "SELECT 1 FROM agent_chat.recipients WHERE message_id = %s AND session_id = %s",
                (message, actor.session_id),
            ).fetchone()
            raise ChatError("MESSAGE_EXPIRED" if recipient else "SESSION_FORBIDDEN")
        if changed:
            events.append(db, parent["room_id"], "receipt", message, actor.session_id)
        return current


def replied(db: Connection[dict[str, Any]], actor: Actor, room: UUID, parent: UUID, reply: UUID) -> None:
    """Called only inside publication's clock-locked transaction; first reply wins."""
    changed = db.execute(
        """
        UPDATE agent_chat.recipients SET replying_message_id = %s
        WHERE message_id = %s AND session_id = %s AND replying_message_id IS NULL
    """,
        (reply, parent, actor.session_id),
    ).rowcount
    if changed:
        events.append(db, room, "receipt", parent, actor.session_id)
