-- Only the election journal belongs to the deployment. Demand and directory
-- observation come from Hydra’s grouped inspector, never a second SQL read.
\set ON_ERROR_STOP on
SELECT true AS capacity_target WHERE current_database() = 'managed' AND :'fleet_database' = 'managed' \gset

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
