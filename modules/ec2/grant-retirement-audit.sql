-- Required after both ledgers have the immutable predecessor-retirement
-- table. Repeatable on upgrade; never drop or rewrite a retained fact.
\set ON_ERROR_STOP on
SELECT $ddl$
  CREATE OR REPLACE VIEW fleet_evidence.retirements WITH (security_barrier=true) AS
    SELECT encode(sha256(convert_to(jsonb_build_array('retirement', request_id, generation,
      predecessor, successor, mode, encode(evidence,'hex'))::text, 'UTF8')), 'hex') AS digest
    FROM hydra_resource_reserved.predecessor_retirements;
  GRANT SELECT ON fleet_evidence.retirements TO hydra_observer
$ddl$ AS retirement_view \gset
\if :{?fleet_database}
  \if :fleet_ledger
    :retirement_view;
  \endif
\else
  \connect ledger_a
  :retirement_view;
  \connect ledger_b
  :retirement_view;
\endif
