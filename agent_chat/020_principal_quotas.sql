-- Index rolling-hour per-principal message counts and store per-principal control toggles outside the events table.
CREATE INDEX IF NOT EXISTS messages_principal_created_idx
    ON agent_chat.messages (sender_principal_id, created_at);

CREATE TABLE IF NOT EXISTS agent_chat.principal_toggle_ledger (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    principal_id uuid NOT NULL REFERENCES agent_chat.principals(id) ON DELETE CASCADE,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS principal_toggle_ledger_idx
    ON agent_chat.principal_toggle_ledger (principal_id, occurred_at);

CREATE INDEX IF NOT EXISTS principal_toggle_ledger_occurred_idx
    ON agent_chat.principal_toggle_ledger (occurred_at, id);
