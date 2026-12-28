-- Index all non-null connection_key_hash rows (live and ended) so historical digest checks stay index-backed without altering 015.
CREATE INDEX instances_connection_key_all
    ON agent_chat.instances(connection_key_hash)
    WHERE connection_key_hash IS NOT NULL;
