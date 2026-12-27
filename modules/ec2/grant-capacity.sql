-- Apply after grant-observer.sql on a fresh managed group as the owner.
-- One statement sees both demand and the entire directory at a single snapshot.
-- A closed gate still has a directory row; inspection alone cannot prove its route.
\set ON_ERROR_STOP on
\if :{?fleet_database}
  SELECT true AS capacity_target WHERE current_database() = 'managed' AND :'fleet_database' = 'managed' \gset
\else
  \connect managed
\endif
CREATE VIEW fleet_evidence.capacity WITH (security_barrier=true) AS
  SELECT (SELECT count(*) FROM hydra_realization_registration.bindings) AS selected,
         (SELECT count(*) FROM hydra_realization_registration.bindings b
          LEFT JOIN hydra_resource_reserved.recoverable_requests r USING (request_id)
          WHERE r.state IS NULL OR r.state NOT IN ('succeeded','failed','cancelled')) AS pending,
         (SELECT count(*) FROM hydra_resource_reserved.slot_grants WHERE held) AS charged,
         (SELECT coalesce(json_agg(json_build_array(claimant::text, revision::text,
                    convert_from(worker,'UTF8'),convert_from(host,'UTF8'),port,draining)
                    ORDER BY claimant), '[]'::json)
          FROM hydra_executor_directory.roles) AS routes;
GRANT SELECT ON fleet_evidence.capacity TO hydra_observer;

-- Bootstrap gives hydra_managed_owner default privileges on application
-- objects. In particular, do NOT let hydra_worker rewrite a power intent.
GRANT CONNECT ON DATABASE managed TO hydra_capacity;
CREATE SCHEMA fleet_capacity;
REVOKE ALL ON SCHEMA fleet_capacity FROM PUBLIC, hydra_managed_owner;
CREATE TABLE fleet_capacity.current (
    singleton boolean PRIMARY KEY CHECK (singleton),
    version bigint NOT NULL CHECK (version > 0),
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object')
);
REVOKE ALL ON fleet_capacity.current FROM PUBLIC, hydra_managed_owner;
GRANT USAGE ON SCHEMA fleet_capacity TO hydra_capacity;
GRANT SELECT, INSERT, UPDATE (version, document) ON fleet_capacity.current TO hydra_capacity;
