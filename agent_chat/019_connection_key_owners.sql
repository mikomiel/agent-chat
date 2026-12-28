-- Materialize distinct (connection_key_hash, principal_id) pairs so historical key-ownership checks stay O(1)
-- regardless of how many historical instance rows one principal accumulates.
CREATE TABLE agent_chat.connection_key_owners (
    connection_key_hash text NOT NULL CHECK (connection_key_hash ~ '^[0-9a-f]{64}$'),
    principal_id uuid NOT NULL REFERENCES agent_chat.principals(id),
    PRIMARY KEY (connection_key_hash, principal_id)
);

CREATE FUNCTION agent_chat.record_connection_key_owner() RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    INSERT INTO agent_chat.connection_key_owners (connection_key_hash, principal_id)
    SELECT NEW.connection_key_hash, s.principal_id
    FROM agent_chat.sessions s
    WHERE s.id = NEW.session_id
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$;

-- Install the trigger before backfilling so concurrent writers wait on the table lock and fire the trigger after commit.
CREATE TRIGGER instances_record_connection_key_owner
    AFTER INSERT OR UPDATE OF connection_key_hash, session_id ON agent_chat.instances
    FOR EACH ROW
    WHEN (NEW.connection_key_hash IS NOT NULL)
    EXECUTE FUNCTION agent_chat.record_connection_key_owner();

INSERT INTO agent_chat.connection_key_owners (connection_key_hash, principal_id)
SELECT DISTINCT i.connection_key_hash, s.principal_id
FROM agent_chat.instances i
JOIN agent_chat.sessions s ON s.id = i.session_id
WHERE i.connection_key_hash IS NOT NULL
ON CONFLICT DO NOTHING;
