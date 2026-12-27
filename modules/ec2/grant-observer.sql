-- After finalize, before first checkpoint and activation, as a DBA with grant authority in all seven databases.
-- Provision a dedicated, unprivileged hydra_observer login separately. Only
-- grant the reads required by modules/hydra/observe.sh, never future tables.
\set ON_ERROR_STOP on
-- The EC2 installer passes fleet_database only in a single-database owner
-- transaction. In DBA mode each file instead visits all its targets.
\if :{?fleet_database}
  -- Require exactly one known target before granting even CONNECT.
  SELECT kind = 'source' AS fleet_source, kind = 'ledger' AS fleet_ledger,
         kind = 'journal' AS fleet_journal, kind = 'managed' AS fleet_managed,
         kind IN ('ledger', 'managed') AS fleet_balances
  FROM (VALUES ('source_a','source'), ('source_b','source'),
               ('ledger_a','ledger'), ('ledger_b','ledger'),
               ('journal_a','journal'), ('journal_b','journal'),
               ('managed','managed')) AS targets(db, kind)
  WHERE db = current_database() AND db = :'fleet_database'
  \gset
  GRANT CONNECT ON DATABASE :"fleet_database" TO hydra_observer;
\else
  GRANT CONNECT ON DATABASE managed, source_a, source_b, ledger_a, ledger_b,
    journal_a, journal_b TO hydra_observer;
  \set fleet_managed on
\endif

SELECT $ddl$
GRANT USAGE ON SCHEMA hydra_jobset_run_registry TO hydra_observer;
GRANT SELECT ON hydra_jobset_run_registry.queue_origin,
  hydra_jobset_run_registry.allocation TO hydra_observer;
$ddl$ AS source_grants, $ddl$
GRANT USAGE ON SCHEMA hydra_resource_reserved TO hydra_observer;
GRANT SELECT ON hydra_resource_reserved.pool, hydra_resource_reserved.trigger_cursor,
  hydra_resource_reserved.report_policy TO hydra_observer;
$ddl$ AS ledger_grants, $ddl$
GRANT USAGE ON SCHEMA hydra_evaluation_journal TO hydra_observer;
GRANT SELECT ON hydra_evaluation_journal.authority TO hydra_observer;
$ddl$ AS journal_grants \gset

-- Opaque progress facts only. Never grant access to trigger, descriptor,
-- report, or result bytes. A fact, once visible, must survive settlement:
-- include release and retirement as *additional* facts rather than hashing
-- a mutable row. Use explicit byte encodings independent of bytea_output.
-- The owner must have read authority; do not transfer ownership to observer.
SELECT $ddl$
  CREATE SCHEMA fleet_evidence;
  REVOKE ALL ON SCHEMA fleet_evidence FROM PUBLIC;
  GRANT USAGE ON SCHEMA fleet_evidence TO hydra_observer;
  CREATE VIEW fleet_evidence.progress WITH (security_barrier=true) AS
  SELECT encode(sha256(convert_to(fact::text,'UTF8')), 'hex') AS digest FROM (
$ddl$ AS begin_view, $ddl$
  ) AS evidence(fact);
  GRANT SELECT ON fleet_evidence.progress TO hydra_observer
$ddl$ AS end_view \gset

SELECT $ddl$
  SELECT jsonb_build_array('run', invocation, encode(scope,'hex'), encode(trigger_id,'hex'),
    encode(submission,'hex'), encode(binding,'hex')) FROM hydra_jobset_run_registry.runs
$ddl$ AS source_facts, $ddl$
  SELECT jsonb_build_array('attempt', invocation, number, encode(source,'hex'), prelaunch)
    FROM hydra_evaluation_journal.attempts
  UNION ALL SELECT jsonb_build_array('outcome', invocation, number, next_ordinal, encode(outcome,'hex'))
    FROM hydra_evaluation_journal.attempts WHERE outcome IS NOT NULL
  UNION ALL SELECT jsonb_build_array('journal', invocation, number, ordinal, encode(report,'hex'))
    FROM hydra_evaluation_journal.reports
$ddl$ AS journal_facts, $ddl$
  SELECT jsonb_build_array('reserved', request_id, generation)
    FROM hydra_resource_reserved.recoverable_requests WHERE state <> 'unknown'
  UNION ALL SELECT jsonb_build_array('enrollment', scope, request_id, generation, operation,
    encode(evidence,'hex')) FROM hydra_resource_reserved.proposal_enrollment
  UNION ALL
$ddl$ AS reservation_facts, $ddl$
  UNION ALL SELECT jsonb_build_array('released', request_id, generation, operation)
    FROM hydra_resource_reserved.slot_grants WHERE NOT held
$ddl$ AS releases, $ddl$
  SELECT jsonb_build_array('report', request_id, generation, operation, ordinal,
    encode(name,'hex'), encode(report,'hex')) FROM hydra_resource_reserved.report_rows
  UNION ALL SELECT jsonb_build_array('successor', request_id, generation, predecessor, successor, encode(evidence,'hex'))
    FROM hydra_resource_reserved.report_successors
  UNION ALL SELECT jsonb_build_array('ticket', request_id, generation, encode(ticket,'hex'))
    FROM hydra_resource_reserved.successor_selection
  UNION ALL SELECT jsonb_build_array('delivery', request_id, generation, child)
    FROM hydra_resource_reserved.successor_delivery
  UNION ALL SELECT jsonb_build_array('evaluation', request_id, generation, operation, assignment,
    claimant, expected, encode(descriptor,'hex'), charges) FROM hydra_resource_reserved.recoverable_grants
    JOIN hydra_resource_reserved.slot_grants USING (request_id,generation,operation)
$ddl$ AS evaluations, $ddl$
  UNION ALL SELECT jsonb_build_array('result', request_id, generation, winning_operation, state)
    FROM hydra_resource_reserved.recoverable_requests WHERE state IN ('succeeded','failed','cancelled')
  UNION ALL SELECT jsonb_build_array('terminal', request_id, generation, operation, total, encode(outcome,'hex'))
    FROM hydra_resource_reserved.report_cursor WHERE total IS NOT NULL
$ddl$ AS ledger_facts, $ddl$
  SELECT jsonb_build_array('child', request_id, invocation, attempt, ordinal,
    encode(name,'hex'), encode(selection,'hex'), encode(evidence,'hex'))
    FROM hydra_realization_registration.bindings
  UNION ALL SELECT jsonb_build_array('grant', request_id, generation, operation, claimant, expected,
    encode(descriptor,'hex'), assignment, charges) FROM hydra_resource_reserved.recoverable_grants
    JOIN hydra_resource_reserved.slot_grants USING (request_id,generation,operation)
$ddl$ AS realizations, $ddl$
  UNION ALL SELECT jsonb_build_array('claim', request_id, generation, assignment,
    encode(boundary,'hex'), encode(occurrence,'hex'), encode(instance,'hex'))
    FROM hydra_resource_reserved.launches WHERE boundary IS NOT NULL
  UNION ALL SELECT jsonb_build_array('retirement', request_id, generation, assignment, state)
    FROM hydra_resource_reserved.launches WHERE state <> 'claimed'
  UNION ALL SELECT jsonb_build_array('quiet', request_id, generation, assignment, encode(quiet_evidence,'hex'))
    FROM hydra_resource_reserved.launches WHERE quiet_evidence IS NOT NULL
  UNION ALL SELECT jsonb_build_array('result', request_id, generation, winning_operation, state,
    encode(success_reference,'hex')) FROM hydra_resource_reserved.recoverable_requests
    WHERE state IN ('succeeded','failed','cancelled')
$ddl$ AS managed_facts \gset

\if :{?fleet_database}
  \if :fleet_source
    :source_grants :begin_view :source_facts :end_view;
  \elif :fleet_ledger
    :ledger_grants :begin_view :reservation_facts :evaluations :releases :ledger_facts :end_view;
  \elif :fleet_journal
    :journal_grants :begin_view :journal_facts :end_view;
  \endif
\else
  \connect source_a
  :source_grants :begin_view :source_facts :end_view;
  \connect source_b
  :source_grants :begin_view :source_facts :end_view;
  \connect ledger_a
  :ledger_grants :begin_view :reservation_facts :evaluations :releases :ledger_facts :end_view;
  \connect ledger_b
  :ledger_grants :begin_view :reservation_facts :evaluations :releases :ledger_facts :end_view;
  \connect journal_a
  :journal_grants :begin_view :journal_facts :end_view;
  \connect journal_b
  :journal_grants :begin_view :journal_facts :end_view;
  \connect managed
\endif

\if :fleet_managed
GRANT USAGE ON SCHEMA hydra_jobset_run_registry, hydra_resource_reserved,
  hydra_executor_directory TO hydra_observer;
GRANT SELECT ON hydra_jobset_run_registry.queue_origin, hydra_resource_reserved.pool,
  hydra_resource_reserved.warm_fleet, hydra_resource_reserved.warm_workers,
  hydra_executor_directory.pin TO hydra_observer;
:begin_view :reservation_facts :realizations :releases :managed_facts :end_view;

-- Route values can change at a *newer* revision. Withdrawing a role
-- increments its revision and leaves the row in place; never forget it.
CREATE VIEW fleet_evidence.directory WITH (security_barrier=true) AS
  SELECT encode(sha256(convert_to(jsonb_build_array(claimant, encode(journal,'hex'))::text,
                                  'UTF8')), 'hex') AS identity,
         revision::text AS revision,
         encode(sha256(convert_to(jsonb_build_array(encode(worker,'hex'), encode(host,'hex'),
                                                  port, draining)::text, 'UTF8')), 'hex') AS digest
  FROM hydra_executor_directory.roles;
GRANT SELECT ON fleet_evidence.directory TO hydra_observer;
\endif
