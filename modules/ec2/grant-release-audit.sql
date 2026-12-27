-- Optional second DBA step after grant-observer.sql. Expose only aggregate
-- counts; never allow the deployment operator to release a reservation.
\set ON_ERROR_STOP on
SELECT $ddl$
  CREATE VIEW fleet_evidence.balances WITH (security_barrier=true) AS
    SELECT (SELECT count(*) FROM hydra_resource_reserved.recoverable_requests
            WHERE state NOT IN ('succeeded','failed','cancelled')) AS unfinished,
           count(*) FILTER (WHERE s.held) AS held,
           count(*) FILTER (WHERE g.operation IS NULL OR s.operation IS NULL) AS unpaired
    FROM hydra_resource_reserved.recoverable_grants g
    FULL JOIN hydra_resource_reserved.slot_grants s USING (request_id, generation, operation);
  GRANT SELECT ON fleet_evidence.balances TO hydra_observer
$ddl$ AS balances \gset
\if :{?fleet_database}
  \if :fleet_balances
    :balances;
  \endif
\else
  \connect managed
  :balances;
  \connect ledger_a
  :balances;
  \connect ledger_b
  :balances;
\endif
