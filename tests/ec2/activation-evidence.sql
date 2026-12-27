-- Experiment only. After grant-capacity.sql, as its owner, never the supervisor.
-- The mutable capacity row is not the admission archive. Closing a gate or
-- recycling a slot must not replace or remove an earlier invocation's proof.
CREATE TABLE fleet_capacity.openings (
    invocation text PRIMARY KEY CHECK (invocation ~ '^[0-9a-f]{32}$'),
    evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'
        AND (evidence #>> '{proof,invocation}') IS NOT DISTINCT FROM invocation)
);
REVOKE ALL ON fleet_capacity.openings FROM PUBLIC, hydra_managed_owner, hydra_capacity;
GRANT SELECT, INSERT ON fleet_capacity.openings TO hydra_capacity;
