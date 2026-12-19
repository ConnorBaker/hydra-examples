\getenv control_pw HYDRA_CONTROL_PASSWORD
\getenv worker_pw HYDRA_WORKER_PASSWORD
\getenv eval_a_pw HYDRA_EVAL_A_PASSWORD
\getenv eval_b_pw HYDRA_EVAL_B_PASSWORD
SELECT pg_advisory_lock(71564371);
SELECT 'CREATE ROLE hydra_managed_owner NOLOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hydra_managed_owner')
\gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', r, pw)
FROM (VALUES
  ('hydra_control', :'control_pw'),
  ('hydra_worker', :'worker_pw'),
  ('hydra_eval_a', :'eval_a_pw'),
  ('hydra_eval_b', :'eval_b_pw')
) AS t(r, pw)
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r)
\gexec
GRANT hydra_managed_owner TO hydra_control, hydra_worker;
GRANT hydra_control, hydra_worker, hydra_managed_owner, hydra_eval_a, hydra_eval_b TO hydra_admin WITH INHERIT TRUE, SET TRUE;
SELECT format('CREATE DATABASE %I OWNER %I', db, owner)
FROM (VALUES
  ('source_a', 'hydra_control'),
  ('ledger_a', 'hydra_control'),
  ('source_b', 'hydra_control'),
  ('ledger_b', 'hydra_control'),
  ('managed', 'hydra_managed_owner'),
  ('journal_a', 'hydra_eval_a'),
  ('journal_b', 'hydra_eval_b')
) AS t(db, owner)
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = db)
\gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', db)
FROM unnest(ARRAY['source_a', 'ledger_a', 'source_b', 'ledger_b', 'managed', 'journal_a', 'journal_b']) AS db
\gexec
SELECT pg_advisory_unlock(71564371);
\connect managed
SET ROLE hydra_control;
ALTER DEFAULT PRIVILEGES GRANT ALL ON SCHEMAS TO hydra_managed_owner;
ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO hydra_managed_owner;
ALTER DEFAULT PRIVILEGES GRANT ALL ON SEQUENCES TO hydra_managed_owner;
ALTER DEFAULT PRIVILEGES GRANT ALL ON FUNCTIONS TO hydra_managed_owner;
RESET ROLE;
SET ROLE hydra_worker;
ALTER DEFAULT PRIVILEGES GRANT ALL ON SCHEMAS TO hydra_managed_owner;
ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO hydra_managed_owner;
ALTER DEFAULT PRIVILEGES GRANT ALL ON SEQUENCES TO hydra_managed_owner;
ALTER DEFAULT PRIVILEGES GRANT ALL ON FUNCTIONS TO hydra_managed_owner;
RESET ROLE;
\connect postgres
REVOKE INHERIT OPTION FOR hydra_control, hydra_worker, hydra_managed_owner, hydra_eval_a, hydra_eval_b FROM hydra_admin;
REVOKE SET OPTION FOR hydra_control, hydra_worker, hydra_managed_owner, hydra_eval_a, hydra_eval_b FROM hydra_admin;
