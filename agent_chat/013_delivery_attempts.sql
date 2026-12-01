-- Retry of a delivery batch: a deferral because the session was not ready does not use one of its attempts (issue #202).
-- The function below is the one definition of whether a batch may be claimed again. Pending, claim and the pending
-- gauge all call it. models.py owns the numbers and the reasons.

-- The CHECK of 001, which PostgreSQL named, allowed three attempts. `ordinal` stays the running number of the attempt
-- in its batch, so it now grows past the limit of attempts that count. That limit is computed, not stored.
ALTER TABLE agent_chat.delivery_attempts DROP CONSTRAINT delivery_attempts_ordinal_check,
    ADD CONSTRAINT delivery_ordinal CHECK (ordinal >= 1);

-- One row for any batch, also for one with no attempt.
-- `last_ordinal`: the ordinal of its last attempt; NULL when it has none.
-- `refusal`: why a claim that continues the batch is refused at `as_of`, or NULL when it may be claimed.
--   DELIVERY_CLOSED: the batch has no attempt, or its last attempt is open or ended other than failed or deferred.
--   DELIVERY_EXHAUSTED: `counted_limit` of its attempts count. An attempt counts unless it was deferred with one of
--     `uncounted_reasons`. An uncounted attempt does not reset the count.
--   DELIVERY_BACKOFF: the delay after the last attempt is not over. The delay after attempt n, counted or not, is
--     element n of `backoff_seconds`, and the last element for every later attempt.
CREATE FUNCTION agent_chat.delivery_retry(
    batch uuid, as_of timestamptz, uncounted_reasons text[], counted_limit integer, backoff_seconds integer[]
) RETURNS TABLE (last_ordinal integer, refusal text)
LANGUAGE sql STABLE ROWS 1 AS $$
    SELECT last.ordinal, CASE
        WHEN (last.outcome IN ('failed', 'deferred')) IS NOT TRUE THEN 'DELIVERY_CLOSED'
        WHEN counted_limit <= (
            SELECT count(*) FROM agent_chat.delivery_attempts a
            WHERE a.batch_id = batch AND NOT (a.outcome = 'deferred' AND a.reason = ANY(uncounted_reasons))
        ) THEN 'DELIVERY_EXHAUSTED'
        WHEN as_of < last.completed_at + make_interval(
            secs => backoff_seconds[LEAST(last.ordinal, cardinality(backoff_seconds))]
        ) THEN 'DELIVERY_BACKOFF'
    END
    FROM (VALUES (batch)) AS wanted(id) LEFT JOIN LATERAL (
        SELECT a.ordinal, a.outcome, a.completed_at FROM agent_chat.delivery_attempts a
        WHERE a.batch_id = wanted.id ORDER BY a.ordinal DESC LIMIT 1
    ) last ON true
$$;
