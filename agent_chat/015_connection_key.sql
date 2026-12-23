-- Connection key (issue #126): the digest of a static bearer that one harness process sends for all its sessions.
-- Several live instances of one principal may share it, so it is not unique. The mapping ends with the instance.
ALTER TABLE agent_chat.instances
    ADD COLUMN connection_key_hash text CHECK (connection_key_hash ~ '^[0-9a-f]{64}$');
CREATE INDEX instances_connection_key ON agent_chat.instances(connection_key_hash) WHERE ended_at IS NULL;
