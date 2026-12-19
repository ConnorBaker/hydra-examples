\getenv app_password HYDRA_APP_PASSWORD
SELECT pg_advisory_lock(71564370);
SELECT format('CREATE ROLE hydra LOGIN PASSWORD %L', :'app_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'hydra')
\gexec
GRANT hydra TO hydra_admin WITH INHERIT TRUE, SET TRUE;
SELECT 'CREATE DATABASE hydra OWNER hydra'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'hydra')
\gexec
REVOKE ALL ON DATABASE hydra FROM PUBLIC;
REVOKE INHERIT OPTION FOR hydra FROM hydra_admin;
REVOKE SET OPTION FOR hydra FROM hydra_admin;
SELECT pg_advisory_unlock(71564370);
