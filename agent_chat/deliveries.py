"""Durable chat reservations, not native calls or proof of model processing."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled
from psycopg.pq import TransactionStatus

from . import events, receipts
from .auth import authorize_message_rooms, lock_agent, require_live
from .models import (
    BACKOFF_SECONDS,
    COUNTED_ATTEMPT_LIMIT,
    DELIVERY_MAX_AGE_SECONDS,
    DIRECT_REPLY_LIMIT,
    DIRECT_WAKE_LIMIT,
    LEASE_SECONDS,
    LOOP_REPLIES,
    LOOP_WINDOW_SECONDS,
    MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR,
    MAX_WAKES_PER_PRINCIPAL_HOUR,
    REPLY_LIMIT,
    UNCOUNTED_DEFERRALS,
    WAKE_LIMIT,
    WAKE_WINDOW_SECONDS,
    Actor,
    ChatError,
    DeliveryClaim,
    DeliveryResult,
)
from .storage import deadline_spent

# The one judgement of a thread's consultation limit, for publication, pending, claim and the delivery gauges.
# `direct` is the thread's class (008_direct_threads.sql), counting the sessions `joining` would add; a thread
# that existed before the migration is never direct, because its participants are not known to be complete.
# `open` holds while its agent replies are below the class's limit and the loop detector has not tripped. Both
# read the thread row alone, never its messages. Every stamp is a counted reply and the detector needs
# LOOP_REPLIES of them, more than REPLY_LIMIT, so a thread that is not direct is closed by its counter first and
# only a direct thread can trip. Joins on `t`.
CONSULTATION = """
    CROSS JOIN LATERAL (
        SELECT agent_chat.thread_direct(t.participants_complete, t.participants, %(joining)s::uuid[]) AS direct
    ) thread_class
    CROSS JOIN LATERAL (
        SELECT t.agent_replies < CASE WHEN thread_class.direct THEN %(direct_reply_limit)s ELSE %(reply_limit)s END
           AND NOT agent_chat.thread_loop_tripped(t.loop_stamps, %(loop_replies)s, %(loop_window)s) AS open
    ) consultation
"""


def consultation_params(joining: Iterable[UUID] = ()) -> dict[str, Any]:
    return {
        "joining": list(joining),
        "reply_limit": REPLY_LIMIT,
        "direct_reply_limit": DIRECT_REPLY_LIMIT,
        "loop_replies": LOOP_REPLIES,
        "loop_window": LOOP_WINDOW_SECONDS,
    }


# The one judgement of whether a recipient in a batch may be claimed again, for pending, claim, finish and the
# pending gauge. Evaluates only attempts that included `r.message_id` (`017_delivery_attempt_messages.sql`), so a
# narrowed retry that settles or exhausts one subset never strands an omitted sibling that later becomes eligible
# again. `retry.refusal` is NULL when `r.delivery_batch_id` is NULL or the recipient may be claimed again.
# Joins on `r` (`r.delivery_batch_id`, `r.message_id`).
MEMBER_RETRY = """
    LEFT JOIN LATERAL (
        SELECT last.ordinal AS last_ordinal,
               last.message_ids AS last_message_ids,
               CASE
                   WHEN (last.outcome IN ('failed', 'deferred')) IS NOT TRUE THEN 'DELIVERY_CLOSED'
                   WHEN %(counted_limit)s <= (
                       SELECT count(*) FROM agent_chat.delivery_attempts a
                       WHERE a.batch_id = wanted.batch_id
                         AND wanted.message_id = ANY(a.message_ids)
                         AND NOT (a.outcome = 'deferred' AND a.reason = ANY(%(uncounted_reasons)s::text[]))
                   ) THEN 'DELIVERY_EXHAUSTED'
                   WHEN clock_timestamp() < last.completed_at + make_interval(
                       secs => (%(backoff)s::integer[])[LEAST(last.ordinal, cardinality(%(backoff)s::integer[]))]
                   ) THEN 'DELIVERY_BACKOFF'
               END AS refusal
        FROM (VALUES (r.delivery_batch_id, r.message_id)) AS wanted(batch_id, message_id)
        LEFT JOIN LATERAL (
            SELECT a.ordinal, a.outcome, a.completed_at, a.message_ids
            FROM agent_chat.delivery_attempts a
            WHERE a.batch_id = wanted.batch_id
              AND wanted.message_id = ANY(a.message_ids)
            ORDER BY a.ordinal DESC LIMIT 1
        ) last ON true
        WHERE wanted.batch_id IS NOT NULL
    ) retry ON true
"""

_RETRY_REFUSAL_PRIORITY = ("DELIVERY_CLOSED", "DELIVERY_EXHAUSTED", "DELIVERY_BACKOFF")


def retry_params() -> dict[str, Any]:
    return {
        "uncounted_reasons": sorted(UNCOUNTED_DEFERRALS),
        "counted_limit": COUNTED_ATTEMPT_LIMIT,
        "backoff": list(BACKOFF_SECONDS),
    }


def consultations(
    db: Connection[dict[str, Any]], threads: Iterable[UUID], joining: Iterable[UUID] = ()
) -> dict[UUID, dict[str, Any]]:
    """`direct` and `open` per thread; reads only, so the caller's locks and the event clock keep it current."""
    rows = db.execute(
        "SELECT t.id, thread_class.direct, consultation.open FROM agent_chat.threads t"
        + CONSULTATION
        + "WHERE t.id = ANY(%(threads)s::uuid[])",
        {**consultation_params(joining), "threads": list(threads)},
    ).fetchall()
    return {row["id"]: row for row in rows}


def _budget(db: Connection[dict[str, Any]], session: UUID) -> tuple[dict[str, Any], dict[str, int]]:
    rows = db.execute(
        """
        SELECT a.allowance,
               count(*) FILTER (WHERE a.session_id = %(session)s) AS used,
               min(a.admitted_at) FILTER (WHERE a.session_id = %(session)s)
                   + make_interval(secs => %(window)s) AS next_release_at,
               count(*) AS principal_used
        FROM agent_chat.delivery_attempts a
        JOIN agent_chat.sessions s ON s.id = a.session_id
        WHERE s.principal_id = (SELECT principal_id FROM agent_chat.sessions WHERE id = %(session)s)
          AND a.admitted_at > clock_timestamp() - make_interval(secs => %(window)s)
        GROUP BY a.allowance
        """,
        {"session": session, "window": WAKE_WINDOW_SECONDS},
    ).fetchall()
    used = {row["allowance"]: row for row in rows}
    principal_used = {row["allowance"]: row["principal_used"] for row in rows}

    def allowance(name: str, limit: int, reply_limit: int) -> dict[str, Any]:
        row = used.get(name, {"used": 0, "next_release_at": None})
        return {
            "limit": limit,
            "used": row["used"],
            "remaining": max(0, limit - row["used"]),
            "next_release_at": row["next_release_at"],
            "reply_limit": reply_limit,
        }

    return (
        {
            **allowance("other", WAKE_LIMIT, REPLY_LIMIT),
            "direct": allowance("direct", DIRECT_WAKE_LIMIT, DIRECT_REPLY_LIMIT),
        },
        principal_used,
    )


def budget(db: Connection[dict[str, Any]], session: UUID) -> dict[str, Any]:
    """Admissions are never refunded. Writers hold the exclusive event clock; read callers hold the instance lock.

    The top level is the allowance of threads that are not direct, unchanged for older readers; `direct` nests the
    separate allowance of direct 1:1 threads in the same shape.
    """
    return _budget(db, session)[0]


# Shared eligibility joins and predicates for `pending()` and `_any_omitted_still_eligible()`.
# Expects params: `consultation_params()`, `principal`, `session`, and `max_age`.
_ELIGIBLE_RECIPIENTS = (
    """
    FROM agent_chat.recipients r JOIN agent_chat.messages m ON m.id = r.message_id
    JOIN agent_chat.threads t ON t.id = m.thread_id
    JOIN agent_chat.events e ON e.message_id = m.id AND e.kind = 'message'
    JOIN agent_chat.memberships member ON member.room_id = m.room_id AND member.session_id = r.session_id
    JOIN agent_chat.principal_rooms grant_row ON grant_row.room_id = m.room_id
                                             AND grant_row.principal_id = %(principal)s
    """
    + CONSULTATION
    + """
    WHERE r.session_id = %(session)s AND m.kind IN ('question', 'consultation', 'reply')
      AND m.body IS NOT NULL AND m.expires_at > clock_timestamp() AND consultation.open
      -- IS DISTINCT FROM keeps operator messages (sender_session_id IS NULL) eligible.
      AND m.sender_session_id IS DISTINCT FROM r.session_id
      AND r.handed_at IS NULL AND r.acknowledged_at IS NULL AND r.replying_message_id IS NULL
      AND r.uncertainty_reason IS NULL
      AND r.stored_at > clock_timestamp() - make_interval(secs => %(max_age)s)
    """
)


def pending(db: Connection[dict[str, Any]], actor: Actor) -> dict[str, Any]:
    """Read candidates, not a reservation or receipt; never advance a history cursor."""
    with db.transaction():
        lock_agent(db, actor, read=True)
        assert actor.session_id is not None
        response = {"session_id": actor.session_id, "instance_id": actor.instance_id, "messages": []}
        allowances, principal_used = _budget(db, actor.session_id)
        open_other = (
            allowances["remaining"] > 0 and principal_used.get("other", 0) < MAX_WAKES_PER_PRINCIPAL_HOUR
        )
        open_direct = (
            allowances["direct"]["remaining"] > 0
            and principal_used.get("direct", 0) < MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR
        )
        if _blocked(db, actor) or not (open_other or open_direct):
            # Lease expiry can pass during the budget or blocked checks; refuse a stale instance consistently.
            require_live(db, actor)
            return response
        # A candidate whose allowance is spent is dropped before the limit, so it never starves the other class.
        # A retry batch is charged as a whole: to `direct` only when every member's thread is direct now.
        rows = db.execute(
            """
            WITH eligible AS MATERIALIZED (
                SELECT r.message_id, r.delivery_batch_id, e.position, octet_length(m.body) AS body_bytes,
                       thread_class.direct
            """
            + _ELIGIBLE_RECIPIENTS
            + """
            ), claimable AS MATERIALIZED (
                SELECT r.message_id, r.delivery_batch_id, r.position, r.body_bytes, r.direct
                FROM eligible AS r
            """
            + MEMBER_RETRY
            + """
                WHERE r.delivery_batch_id IS NULL OR retry.refusal IS NULL
            )
            SELECT claimable.message_id, claimable.body_bytes, claimable.direct,
                   batch.message_ids AS batch_message_ids, batch.sizes AS batch_sizes
            FROM claimable
            LEFT JOIN agent_chat.delivery_batches b ON b.id = claimable.delivery_batch_id
            LEFT JOIN LATERAL (
                SELECT array_agg(x.message_id ORDER BY ord) AS message_ids,
                       jsonb_object_agg(x.message_id::text, x.body_bytes) AS sizes,
                       bool_and(x.direct) AS direct
                FROM unnest(b.message_ids) WITH ORDINALITY AS item(id, ord)
                JOIN claimable x ON x.message_id = item.id
            ) batch ON true
            WHERE NOT EXISTS (
                SELECT 1 FROM agent_chat.delivery_attempts a JOIN agent_chat.instances i ON i.id = a.instance_id
                WHERE a.session_id = %(session)s AND a.outcome IS NULL AND a.expires_at > clock_timestamp()
                  AND i.ended_at IS NULL AND i.heartbeat_at > clock_timestamp() - make_interval(secs => %(lease)s)
            ) AND CASE WHEN COALESCE(batch.direct, claimable.direct) THEN %(open_direct)s ELSE %(open_other)s END
            AND (claimable.delivery_batch_id IS NULL OR batch.message_ids IS NOT NULL)
            ORDER BY claimable.position LIMIT 16
            """,
            {
                **consultation_params(),
                **retry_params(),
                "principal": actor.principal_id,
                "session": actor.session_id,
                "open_direct": open_direct,
                "open_other": open_other,
                "lease": LEASE_SECONDS,
                "max_age": DELIVERY_MAX_AGE_SECONDS,
            },
        ).fetchall()
        ids: list[UUID] = []
        sizes: dict[str, int] = {}
        retry = False
        direct = None
        for row in rows:
            if row["batch_message_ids"] is not None:
                if not ids:
                    ids = row["batch_message_ids"]
                    retry = True
                    # Every member of a retry subset is in `claimable` (the JOIN above), so it has a size.
                    sizes = {str(item): row["batch_sizes"][str(item)] for item in ids}
                break  # never mix or split an existing batch
            # A new batch never mixes allowances: the first candidate's class decides it.
            if direct is None:
                direct = row["direct"]
            elif row["direct"] != direct:
                continue
            ids.append(row["message_id"])
            sizes[str(row["message_id"])] = row["body_bytes"]
        if ids:
            # Lock selected grants; recheck lease, retention, eligibility and age after those waits.
            # Without the event clock, a concurrent prune or revocation can remove a candidate between selection
            # and authorization; drop the batch rather than surfacing NOT_FOUND or MESSAGE_EXPIRED on a poll.
            try:
                checked = _recipient_state(db, actor, _targets(db, actor, tuple(ids)))
            except ChatError as error:
                if error.code in ("NOT_FOUND", "MESSAGE_EXPIRED"):
                    ids = []
                else:
                    raise
            else:
                if any(
                    row["too_old"]
                    or any(
                        row[field] is not None
                        for field in ("handed_at", "acknowledged_at", "replying_message_id", "uncertainty_reason")
                    )
                    for row in checked
                ):
                    ids = []  # never split a batch; the next poll no longer selects the old or settled item
        response["messages"] = ids
        if ids:
            # Read-only sizing for the adapter's packing; an empty answer carries nothing more.
            response["sizes"] = sizes
            response["retry"] = retry
        # Fence against time-based lease expiry between authorization and candidate selection while locks are held.
        require_live(db, actor)
        return response


def _blocked(db: Connection[dict[str, Any]], actor: Actor) -> bool:
    state = db.execute(
        """SELECT s.muted, i.stopped, i.plan_mode, i.native_state FROM agent_chat.sessions s
        JOIN agent_chat.instances i ON i.session_id = s.id WHERE i.id = %s""",
        (actor.instance_id,),
    ).fetchone()
    assert state is not None
    return bool(state["muted"] or state["stopped"] or state["plan_mode"] or state["native_state"] == "unknown")


def _targets(db: Connection[dict[str, Any]], actor: Actor, ids: tuple[UUID, ...]) -> list[dict[str, Any]]:
    # Resolve ownership before disclosing message existence. Writers hold the exclusive event clock;
    # clockless `pending` reads handle concurrent expiry or revocation at the caller. Every caller holds
    # `lock_agent` in this transaction, which locks the shared or exclusive instance row it needs.
    rows = db.execute(
        """
        SELECT m.*, r.delivery_batch_id, r.handed_at, r.acknowledged_at, r.replying_message_id,
               r.uncertainty_reason, e.position
        FROM agent_chat.messages m JOIN agent_chat.recipients r ON r.message_id = m.id
        LEFT JOIN agent_chat.events e ON e.message_id = m.id AND e.kind = 'message'
        WHERE m.id = ANY(%s::uuid[]) AND r.session_id = %s ORDER BY e.position, m.id
    """,
        (list(ids), actor.session_id),
    ).fetchall()
    if len(rows) != len(ids):
        raise ChatError("NOT_FOUND")
    # One statement locks the grants of every room and one the memberships, then the lease is rechecked: those
    # locks can block without changing any row.
    authorize_message_rooms(db, actor, {row["room_id"] for row in rows}, agent_locked=True)
    _require_retained(db, ids)
    return rows


def _require_retained(db: Connection[dict[str, Any]], ids: tuple[UUID, ...]) -> None:
    expired = db.execute(
        "SELECT 1 FROM agent_chat.messages WHERE id = ANY(%s::uuid[]) "
        "AND (body IS NULL OR expires_at <= clock_timestamp()) LIMIT 1",
        (list(ids),),
    ).fetchone()
    if expired is not None:
        raise ChatError("MESSAGE_EXPIRED")


def _recipient_state(db: Connection[dict[str, Any]], actor: Actor, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Eligibility and age are read again after lock waits and settlement, so neither decision can be stale.
    fresh = {
        row["message_id"]: row
        for row in db.execute(
            """
            SELECT message_id, delivery_batch_id, handed_at, acknowledged_at, replying_message_id, uncertainty_reason,
                   stored_at <= clock_timestamp() - make_interval(secs => %s) AS too_old
            FROM agent_chat.recipients WHERE session_id = %s AND message_id = ANY(%s::uuid[])
        """,
            (DELIVERY_MAX_AGE_SECONDS, actor.session_id, [row["id"] for row in rows]),
        ).fetchall()
    }
    for row in rows:
        current = fresh.get(row["id"])
        if current is None:
            raise ChatError("MESSAGE_EXPIRED")
        row.update({key: value for key, value in current.items() if key != "message_id"})
    return rows


def _append_receipts(db: Connection[dict[str, Any]], changed: list[dict[str, Any]]) -> None:
    """One `receipt` event per changed recipient entry, in the order given, in one statement."""
    items = [(row["room_id"], "receipt", row["message_id"], row["session_id"], None) for row in changed]
    events.append_many(db, items)


def _finish(
    db: Connection[dict[str, Any]], attempt: dict[str, Any], outcome: str, reason: str | None
) -> dict[str, Any]:
    updated = db.execute(
        """
        UPDATE agent_chat.delivery_attempts SET outcome = %s, reason = %s, completed_at = clock_timestamp()
        WHERE id = %s AND outcome IS NULL RETURNING *
    """,
        (outcome, reason, attempt["id"]),
    ).fetchone()
    assert updated is not None
    retry_batch = attempt["batch_id"] if outcome in ("failed", "deferred") else None
    changed = db.execute(
        """
        UPDATE agent_chat.recipients recipient SET
            handed_at = CASE WHEN %(outcome)s = 'handed' THEN COALESCE(recipient.handed_at, %(completed_at)s)
                             ELSE recipient.handed_at END,
            uncertainty_reason = CASE
                WHEN %(outcome)s = 'uncertain' THEN COALESCE(recipient.uncertainty_reason, %(reason)s)
                WHEN %(outcome)s IN ('failed', 'deferred') AND retry.refusal = 'DELIVERY_EXHAUSTED'
                    AND recipient.handed_at IS NULL AND recipient.acknowledged_at IS NULL
                    AND recipient.replying_message_id IS NULL
                    AND recipient.stored_at > clock_timestamp() - make_interval(secs => %(max_age)s)
                    THEN COALESCE(recipient.uncertainty_reason, 'delivery_exhausted')
                ELSE recipient.uncertainty_reason
            END
        FROM (
            SELECT %(batch)s::uuid AS delivery_batch_id, mid AS message_id
            FROM unnest(%(messages)s::uuid[]) AS member(mid)
        ) AS r
        JOIN agent_chat.messages m ON m.id = r.message_id
        """
        + MEMBER_RETRY
        + """
        WHERE recipient.message_id = r.message_id AND recipient.session_id = %(session)s
          AND m.body IS NOT NULL AND m.expires_at > clock_timestamp()
        RETURNING recipient.message_id, recipient.session_id, m.room_id
    """,
        {
            **retry_params(),
            "batch": retry_batch,
            "outcome": outcome,
            "completed_at": updated["completed_at"],
            "reason": reason,
            "max_age": DELIVERY_MAX_AGE_SECONDS,
            "session": attempt["session_id"],
            "messages": list(attempt["message_ids"]),
        },
    ).fetchall()
    _append_receipts(db, changed)
    if outcome == "handed":
        # RETURNING lists every retained member of the batch whatever the outcome; only a handoff is a receipt.
        receipts.record(db, "handed", [(row["message_id"], row["session_id"]) for row in changed])
    return updated


def reconcile(
    db: Connection[dict[str, Any]], limit: int = 100, session: UUID | None = None, instance_id: UUID | None = None
) -> int:
    """Caller holds clock first. Expired reservations are terminal, never reclaimed.

    Return the number settled so a bounded maintenance loop can count this work as progress.
    """
    rows = db.execute(
        """
        SELECT a.* FROM agent_chat.delivery_attempts a JOIN agent_chat.instances i ON i.id = a.instance_id
        WHERE a.outcome IS NULL AND (a.expires_at <= clock_timestamp() OR i.ended_at IS NOT NULL)
          AND (%s::uuid IS NULL OR a.session_id = %s)
          AND (%s::uuid IS NULL OR a.instance_id = %s)
        ORDER BY a.expires_at, a.id LIMIT %s
    """,
        (session, session, instance_id, instance_id, limit),
    ).fetchall()
    for row in rows:
        _finish(db, row, "uncertain", "claim_expired")
    return len(rows)


def expire_undelivered(db: Connection[dict[str, Any]], limit: int = 100, session: UUID | None = None) -> int:
    """Caller holds clock first. Settle items past the age limit that no open attempt still covers."""
    changed = db.execute(
        """
        WITH due AS (
            SELECT r.message_id, r.session_id FROM agent_chat.recipients r
            JOIN agent_chat.messages m ON m.id = r.message_id
            WHERE m.kind IN ('question', 'consultation', 'reply')
              AND m.body IS NOT NULL AND m.expires_at > clock_timestamp()
              AND m.sender_session_id IS DISTINCT FROM r.session_id
              AND r.handed_at IS NULL AND r.acknowledged_at IS NULL AND r.replying_message_id IS NULL
              AND r.uncertainty_reason IS NULL
              AND r.stored_at <= clock_timestamp() - make_interval(secs => %(max_age)s)
              AND (%(session)s::uuid IS NULL OR r.session_id = %(session)s)
              AND NOT EXISTS (SELECT 1 FROM agent_chat.delivery_attempts a
                              WHERE a.batch_id = r.delivery_batch_id AND a.outcome IS NULL
                                AND r.message_id = ANY(a.message_ids))
            ORDER BY r.stored_at, r.message_id, r.session_id LIMIT %(limit)s FOR UPDATE OF r
        )
        UPDATE agent_chat.recipients r SET uncertainty_reason = 'expired_undelivered'
        FROM due JOIN agent_chat.messages m ON m.id = due.message_id
        WHERE r.message_id = due.message_id AND r.session_id = due.session_id
        RETURNING r.message_id, r.session_id, m.room_id
    """,
        {"max_age": DELIVERY_MAX_AGE_SECONDS, "session": session, "limit": limit},
    ).fetchall()
    _append_receipts(db, changed)
    return len(changed)


def _view(attempt: dict[str, Any]) -> dict[str, Any]:
    return {
        key: attempt[key]
        for key in (
            "id",
            "batch_id",
            "instance_id",
            "ordinal",
            "admitted_at",
            "expires_at",
            "outcome",
            "reason",
            "completed_at",
        )
    }


def _any_omitted_still_eligible(db: Connection[dict[str, Any]], actor: Actor, omitted: list[UUID]) -> bool:
    """Whether any omitted member of a retry batch is still eligible for delivery."""
    return (
        db.execute(
            "SELECT 1 " + _ELIGIBLE_RECIPIENTS + " AND r.message_id = ANY(%(omitted)s::uuid[]) LIMIT 1",
            {
                **consultation_params(),
                "principal": actor.principal_id,
                "session": actor.session_id,
                "omitted": omitted,
                "max_age": DELIVERY_MAX_AGE_SECONDS,
            },
        ).fetchone()
        is not None
    )


def _claim(
    db: Connection[dict[str, Any]], actor: Actor, key: UUID, request: DeliveryClaim, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    previous = db.execute(
        "SELECT * FROM agent_chat.delivery_attempts WHERE session_id = %s AND request_key = %s",
        (actor.session_id, key),
    ).fetchone()
    if previous is not None:
        require_live(db, actor)
        if tuple(previous["message_ids"]) != request.messages:
            raise ChatError("IDEMPOTENCY_CONFLICT")
        if previous["instance_id"] != actor.instance_id:
            raise ChatError("STALE_INSTANCE")
        return {"dispatch": False, "attempt": _view(previous), "messages": []}
    if _blocked(db, actor):
        raise ChatError("DELIVERY_BLOCKED")
    if (
        db.execute(
            "SELECT 1 FROM agent_chat.delivery_attempts WHERE session_id = %s AND outcome IS NULL", (actor.session_id,)
        ).fetchone()
        is not None
    ):
        raise ChatError("DELIVERY_IN_FLIGHT")
    batches = {row["delivery_batch_id"] for row in rows}
    ordinal = 1
    if batches != {None}:
        if len(batches) != 1:
            raise ChatError("DELIVERY_BATCH_CONFLICT")
        batch_id = next(iter(batches))
        batch = db.execute(
            """
            SELECT b.message_ids,
                   (SELECT max(a.ordinal) FROM agent_chat.delivery_attempts a WHERE a.batch_id = b.id) AS last_ordinal
            FROM agent_chat.delivery_batches b
            WHERE b.id = %(batch)s
            """,
            {"batch": batch_id},
        ).fetchone()
        # A recipient naming a batch that is gone is a stored inconsistency, not a caller error: refuse it
        # with the same code as a mismatched batch instead of letting an AssertionError become INTERNAL_ERROR.
        if batch is None:
            raise ChatError("DELIVERY_BATCH_CONFLICT")
        batch_ids = batch["message_ids"]
        req_set = set(request.messages)
        batch_set = set(batch_ids)
        if not req_set.issubset(batch_set):
            raise ChatError("DELIVERY_BATCH_CONFLICT")
        member_rows = db.execute(
            """
            SELECT r.message_id, retry.refusal, retry.last_message_ids
            FROM (
                SELECT %(batch)s::uuid AS delivery_batch_id, mid AS message_id
                FROM unnest(%(messages)s::uuid[]) AS member(mid)
            ) AS r
            """
            + MEMBER_RETRY,
            {**retry_params(), "batch": batch_id, "messages": list(batch_ids)},
        ).fetchall()
        refusals = {row["message_id"]: row["refusal"] for row in member_rows}
        last_message_ids = {row["message_id"]: row["last_message_ids"] for row in member_rows}
        req_refusals = {refusals[mid] for mid in request.messages}
        req_refusal = next((code for code in _RETRY_REFUSAL_PRIORITY if code in req_refusals), None)
        if req_set != batch_set:
            if req_refusal in ("DELIVERY_EXHAUSTED", "DELIVERY_CLOSED"):
                if not all(
                    set(last_message_ids[mid] or ()) == req_set
                    for mid in request.messages
                    if refusals[mid] == req_refusal
                ):
                    raise ChatError("DELIVERY_BATCH_CONFLICT")
            else:
                omitted = [mid for mid in batch_ids if mid not in req_set]
                required_omitted = [
                    mid
                    for mid in omitted
                    if refusals[mid] is None
                    or (req_refusal == "DELIVERY_BACKOFF" and refusals[mid] == "DELIVERY_BACKOFF")
                ]
                if required_omitted and _any_omitted_still_eligible(db, actor, required_omitted):
                    raise ChatError("DELIVERY_BATCH_CONFLICT")
        # A batch with no attempt has nothing to continue; retention keeps one alive only while it has attempts,
        # so its DELIVERY_CLOSED is defence in depth rather than an assertion that would surface as INTERNAL_ERROR.
        if req_refusal is not None:
            raise ChatError(req_refusal)
        assert batch["last_ordinal"] is not None
        ordinal = batch["last_ordinal"] + 1
    else:
        batch_id = uuid4()
    if any(
        row["kind"] not in ("question", "consultation", "reply")
        or row["position"] is None
        or row["too_old"]
        or (actor.session_id is not None and row["sender_session_id"] == actor.session_id)
        or any(
            row[field] is not None
            for field in ("handed_at", "acknowledged_at", "replying_message_id", "uncertainty_reason")
        )
        for row in rows
    ):
        raise ChatError("DELIVERY_INELIGIBLE")
    # The exclusive event clock already orders this read after every publication; it takes no row lock.
    threads = consultations(db, {row["thread_id"] for row in rows})
    if not all(thread["open"] for thread in threads.values()):
        raise ChatError("CONSULTATION_LIMIT")
    # Charged to `direct` only when every message is in a direct thread; a mixed set is charged to `other`.
    allowance = "direct" if all(thread["direct"] for thread in threads.values()) else "other"
    assert actor.session_id is not None
    allowances, principal_used = _budget(db, actor.session_id)
    if (allowances["direct"] if allowance == "direct" else allowances)["remaining"] == 0:
        raise ChatError("WAKE_LIMIT")
    principal_cap = MAX_DIRECT_WAKES_PER_PRINCIPAL_HOUR if allowance == "direct" else MAX_WAKES_PER_PRINCIPAL_HOUR
    if principal_used.get(allowance, 0) >= principal_cap:
        raise ChatError("WAKE_LIMIT")
    if ordinal == 1:
        db.execute(
            "INSERT INTO agent_chat.delivery_batches VALUES (%s, %s, %s)",
            (batch_id, actor.session_id, list(request.messages)),
        )
        db.execute(
            "UPDATE agent_chat.recipients SET delivery_batch_id = %s WHERE session_id = %s "
            "AND message_id = ANY(%s::uuid[])",
            (batch_id, actor.session_id, list(request.messages)),
        )
    attempt = db.execute(
        """
        WITH instant AS MATERIALIZED (SELECT clock_timestamp() AS now)
        INSERT INTO agent_chat.delivery_attempts(id, batch_id, session_id, instance_id, request_key,
                                                ordinal, admitted_at, expires_at, allowance, message_ids)
        SELECT %s, %s, %s, i.id, %s, %s, instant.now,
               LEAST(instant.now + interval '30 seconds', i.heartbeat_at + make_interval(secs => %s)), %s, %s::uuid[]
        FROM agent_chat.instances i CROSS JOIN instant WHERE i.id = %s AND i.ended_at IS NULL
          AND i.heartbeat_at > instant.now - make_interval(secs => %s)
          AND NOT EXISTS (
              SELECT 1 FROM agent_chat.recipients r
              WHERE r.session_id = %s AND r.message_id = ANY(%s::uuid[])
                AND r.stored_at <= instant.now - make_interval(secs => %s)
          )
        RETURNING *
    """,
        (
            uuid4(),
            batch_id,
            actor.session_id,
            key,
            ordinal,
            LEASE_SECONDS,
            allowance,
            list(request.messages),
            actor.instance_id,
            LEASE_SECONDS,
            actor.session_id,
            list(request.messages),
            DELIVERY_MAX_AGE_SECONDS,
        ),
    ).fetchone()
    if attempt is None:
        require_live(db, actor)
        raise ChatError("DELIVERY_INELIGIBLE")
    messages = []
    for row in rows:
        content = {key: row[key] for key in ("id", "room_id", "thread_id", "reply_to", "body", "kind", "created_at")}
        content["history_after"] = str(row["position"] - 1)
        content["sender"] = {"principal_id": row["sender_principal_id"], "session_id": row["sender_session_id"]}
        if row["sender_role"] is not None:  # the stored stamp, only when set, as in `feed.message_view`
            content["sender"]["role"] = row["sender_role"]
        messages.append(content)
    events.append_many(db, [(row["room_id"], "receipt", row["id"], actor.session_id, None) for row in rows])
    return {"dispatch": True, "attempt": _view(attempt), "messages": messages}


class _LateAdmission(Exception):
    """A claim's admission ended past its request deadline; `claim` rolls back only the admission."""


def claim(db: Connection[dict[str, Any]], actor: Actor, key: UUID, request: DeliveryClaim) -> dict[str, Any]:
    with db.transaction():
        events.lock(db)
        lock_agent(db, actor)
        try:
            rows = _targets(db, actor, request.messages)
            reconcile(db, session=actor.session_id)
            expire_undelivered(db, session=actor.session_id)
            rows = _recipient_state(db, actor, rows)
            # A refusal rolls back only this admission, not expiry reconciliation.
            with db.transaction():
                granted = _claim(db, actor, key, request, rows)
                # Issue #177: an admission that ends past the request deadline is refused after its last statement,
                # so it records no attempt. One that passes the check records its attempt even when its commit,
                # response and transit outlast the client: the accepted limit in `REQUEST_MARGIN_SECONDS`. The
                # reconciliation and expiry above are true whenever they commit, and they stay.
                if deadline_spent(db):
                    raise _LateAdmission
                return granted
        except _LateAdmission:
            # Past the deadline nothing more is asked of the database: running the clean-up again could wait on a
            # lock the first pass did not reach and, refused there, roll back the work this transaction keeps.
            error = ChatError("DATABASE_UNAVAILABLE")
        except ChatError as caught:
            _refusal_sweep(db, actor)
            error = caught
    raise error


def _refusal_sweep(db: Connection[dict[str, Any]], actor: Actor) -> None:
    """Settle, after a refusal, what became due during the call, such as a reservation that expired while it waited.

    The sweep runs in its own savepoint. When it cannot get a lock in time, only the sweep rolls back: the call keeps
    the reconciliation and expiry it already did and answers with its refusal (issue #186). The error is absorbed only
    when the savepoint did roll back and the transaction can still commit. A failure of the savepoint's own release
    leaves the transaction failed, and its COMMIT would silently discard the earlier work, so that error propagates.
    """
    try:
        with db.transaction():
            reconcile(db, session=actor.session_id)
            expire_undelivered(db, session=actor.session_id)
    except (LockNotAvailable, QueryCanceled, DeadlockDetected):
        if db.info.transaction_status != TransactionStatus.INTRANS:
            raise


def result(db: Connection[dict[str, Any]], actor: Actor, attempt_id: UUID, request: DeliveryResult) -> dict[str, Any]:
    with db.transaction():
        events.lock(db)
        lock_agent(db, actor)
        try:
            attempt = db.execute(
                "SELECT * FROM agent_chat.delivery_attempts WHERE id = %s AND session_id = %s AND instance_id = %s",
                (attempt_id, actor.session_id, actor.instance_id),
            ).fetchone()
            if attempt is None:
                raise ChatError("NOT_FOUND")
            ids = tuple(attempt["message_ids"])
            _targets(db, actor, ids)
            # Keep expiry committed even if grant waits leave a late result refused.
            reconcile(db, session=actor.session_id)
            expire_undelivered(db, session=actor.session_id)
            current = db.execute("SELECT * FROM agent_chat.delivery_attempts WHERE id = %s", (attempt_id,)).fetchone()
            assert current is not None
            if current["outcome"] is not None:
                require_live(db, actor)
                if (current["outcome"], current["reason"]) != (request.outcome, request.reason):
                    raise ChatError("DELIVERY_CLOSED")
                return _view(current)
            # A refusal rolls back only this settlement, not expiry reconciliation.
            with db.transaction():
                settled = _finish(db, current, request.outcome, request.reason)
                # Its receipt's foreign-key checks can wait on row locks, such as the sender's session row.
                # Recheck lease, retention and reservation after that wait.
                require_live(db, actor)
                _require_retained(db, ids)
                reserved = db.execute(
                    "SELECT expires_at > clock_timestamp() AS reserved "
                    "FROM agent_chat.delivery_attempts WHERE id = %s",
                    (attempt_id,),
                ).fetchone()
                assert reserved is not None
                if not reserved["reserved"]:
                    raise ChatError("DELIVERY_CLOSED")
                return _view(settled)
        except ChatError as caught:
            _refusal_sweep(db, actor)
            error = caught
    raise error
