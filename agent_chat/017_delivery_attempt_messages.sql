-- Record per-attempt message membership and backfill already-exhausted young delivery batches.
-- Storing `message_ids` on `delivery_attempts` keeps `delivery_batches.message_ids` and
-- `recipients.delivery_batch_id` immutable so receipt delivery history and claim idempotency
-- replay stay intact when later retries narrow around ineligible siblings.

-- Take the event clock before altering delivery tables or backfilling receipts to match
-- the runtime clock-first lock order (`events.py`).
SELECT 1 FROM agent_chat.event_clock WHERE singleton FOR UPDATE;

ALTER TABLE agent_chat.delivery_attempts ADD COLUMN message_ids uuid[];

UPDATE agent_chat.delivery_attempts a
SET message_ids = b.message_ids
FROM agent_chat.delivery_batches b
WHERE b.id = a.batch_id AND a.message_ids IS NULL;

ALTER TABLE agent_chat.delivery_attempts
    ALTER COLUMN message_ids SET NOT NULL,
    ADD CONSTRAINT delivery_attempts_message_ids_check
        CHECK (cardinality(message_ids) BETWEEN 1 AND 16);

-- Backfill young (<24h) eligible recipients whose batch already reached three counted attempts
-- before immediate exhaustion marking existed, and append receipt events on the event clock.
WITH exhausted AS (
    UPDATE agent_chat.recipients r
    SET uncertainty_reason = 'delivery_exhausted'
    FROM agent_chat.messages m,
         agent_chat.delivery_batches b
    CROSS JOIN LATERAL agent_chat.delivery_retry(
        b.id,
        clock_timestamp(),
        ARRAY['busy', 'muted', 'plan', 'stopped']::text[],
        3,
        ARRAY[1, 5, 30, 120, 300, 900]::integer[]
    ) retry
    WHERE m.id = r.message_id
      AND r.delivery_batch_id = b.id
      AND retry.refusal = 'DELIVERY_EXHAUSTED'
      AND m.kind IN ('question', 'consultation', 'reply')
      AND m.body IS NOT NULL
      AND m.expires_at > clock_timestamp()
      AND r.handed_at IS NULL
      AND r.acknowledged_at IS NULL
      AND r.replying_message_id IS NULL
      AND r.uncertainty_reason IS NULL
      AND r.stored_at > clock_timestamp() - interval '86400 seconds'
    RETURNING r.message_id, r.session_id, m.room_id
), numbered AS (
    SELECT row_number() OVER (ORDER BY room_id, message_id, session_id) AS ord,
           room_id, message_id, session_id
    FROM exhausted
), counted AS (
    SELECT count(*) AS n FROM numbered
), clock AS (
    UPDATE agent_chat.event_clock
    SET position = position + (SELECT n FROM counted)
    WHERE singleton AND (SELECT n FROM counted) > 0
    RETURNING position - (SELECT n FROM counted) AS base
)
INSERT INTO agent_chat.events(position, room_id, kind, message_id, session_id)
SELECT clock.base + numbered.ord, numbered.room_id, 'receipt', numbered.message_id, numbered.session_id
FROM clock CROSS JOIN numbered
ORDER BY numbered.ord;
