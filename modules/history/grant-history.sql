-- Optional, on the two retiring demo registries after grant-observer.sql.
-- Do not expose raw trigger IDs, bindings, or the arguments of a restart.
-- A non-Boolean submission is deliberately ineligible for this cutover.
\set ON_ERROR_STOP on
SELECT $ddl$
  CREATE OR REPLACE VIEW fleet_evidence.history WITH (security_barrier=true) AS
    SELECT invocation AS id, encode(sha256(trigger_id),'hex') AS token,
           CASE submission WHEN convert_to('true','UTF8') THEN true
                           WHEN convert_to('false','UTF8') THEN false END AS force,
           convert_from(scope,'UTF8')::jsonb AS jobset,
           convert_from(binding,'UTF8')::jsonb #>> '{producer,historyEpoch}' AS epoch,
           encode(sha256(convert_to(jsonb_build_array('run', invocation, encode(scope,'hex'),
             encode(trigger_id,'hex'), encode(submission,'hex'), encode(binding,'hex'))::text,
             'UTF8')),'hex') AS fact
      FROM hydra_jobset_run_registry.runs;
  GRANT SELECT ON fleet_evidence.history TO hydra_observer
$ddl$ AS history_view \gset
\connect source_a
:history_view;
\connect source_b
:history_view;

-- Match each exact GET to the winning result validated by delivery format 7.
-- Expose only digests of the two paths, never the native receipt itself.
\connect managed
CREATE OR REPLACE VIEW fleet_evidence.history WITH (security_barrier=true) AS
  SELECT b.invocation AS id,
         encode(sha256(convert_to(native #>> '{result,derivationPath}', 'UTF8')), 'hex') AS drv,
         encode(sha256(convert_to(native #>> '{result,path}', 'UTF8')), 'hex') AS output
    FROM hydra_realization_registration.bindings b
    JOIN hydra_resource_reserved.recoverable_requests r USING (request_id)
    CROSS JOIN LATERAL (SELECT convert_from(r.success_reference, 'UTF8')::jsonb AS native) receipt
   WHERE r.generation = 0 AND r.state = 'succeeded';
GRANT SELECT ON fleet_evidence.history TO hydra_observer;
