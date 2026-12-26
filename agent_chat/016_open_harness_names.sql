-- Open harness names: an agent's harness is any short lowercase name, not one of the seven that 014 listed. A name
-- grants nothing; a principal still needs an operator-created credential. Only the harness rule changes; the shape is
-- 014's. agent_chat.contract.HARNESS_PATTERN holds the same pattern.
ALTER TABLE agent_chat.principals DROP CONSTRAINT principal_shape,
    ADD CONSTRAINT principal_shape CHECK (
        (kind IN ('operator', 'viewer') AND host IS NULL AND harness IS NULL AND producer IS NULL)
     OR (kind = 'agent' AND host IS NOT NULL AND harness IS NOT NULL
         AND harness ~ '^[a-z][a-z0-9-]{0,31}$'
         AND producer IS NULL)
     OR (kind = 'producer' AND harness IS NULL AND host IS NOT NULL AND producer IS NOT NULL
         AND host ~ '^[a-z0-9][a-z0-9-]{0,62}$' AND producer ~ '^[a-z0-9][a-z0-9-]{0,62}$'));
