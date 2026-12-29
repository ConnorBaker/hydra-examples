# Azure PostgreSQL writer

`managed` and `kubernetes` use one private PostgreSQL 18 Flexible Server. `nixos-ha` creates none: use the Patroni writer `writer.hydra.internal`, the installation CA and the local primary proxy instead. Never switch profiles in place.

## Before provisioning Flexible Server

- Check General Purpose D2ds_v5 capacity in **both** zones. Supply an empty [delegated subnet](https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/concepts-networking-private) (`Microsoft.DBforPostgreSQL/flexibleServers`, /28 or larger) in the same VNet. Its existing NSG must restrict inbound TCP 5432 to the application subnet, admin `/32`, intra-subnet HA traffic and, during approved VM recovery only, the independent `receiver_ipv4` `/32`; deny other clients. Preserve service egress including Azure Storage for WAL archival. This root does not manage that NSG.
- Use OpenTofu **1.11+**. Have a secret manager inject `TF_VAR_db_password` for `fleetdba` at **both** plan and apply, including saved-plan apply. Generate 24–128 random visible ASCII characters using at least three of uppercase, lowercase, digits, symbols. Never put passwords in arguments, tfvars, logs or Git. The [ephemeral input and write-only argument](https://opentofu.org/docs/language/ephemerality/write-only-attributes/) keep it out of plan and state.
- To rotate, supply the replacement and increment the nonsecret top-level `db_password_version` (initially 1); retain that version on future plans.

## Verify and bootstrap once

Use the **returned server FQDN** as `writer`, not the private DNS alias or an IP. Azure DNS follows it into the VNet-linked zone; forward custom/admin DNS to the VNet resolver. Confirm private resolution from each client network.

Install a verified PEM bundle of the current [Azure roots](https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/security-tls) (DigiCert Global Root G2 and Microsoft RSA Root CA 2017) as `ca.pem` for the operator and applications. Never weaken `sslmode=verify-full`.

On the trusted private admin host, with `writer` and `ca` set to that FQDN and absolute PEM path, connect interactively:

```sh
env -i PATH="$PATH" PGSSLROOTCERT="$ca" PGSSLMODE=verify-full PGTARGETSESSIONATTRS=read-write \
  psql -X -W -h "$writer" -p 5432 -U fleetdba -d postgres -v ON_ERROR_STOP=1
```

Confirm `require_secure_transport=on` and separate primary/standby zones in Azure. Check `\conninfo`, `SELECT pg_is_in_recovery();` (false) and fresh state. Create the **separate** temporary login, using a new random password at the prompt. Complete bootstrap within one hour:

```sql
CREATE ROLE hydra_admin NOLOGIN CREATEDB CREATEROLE;
\password hydra_admin
SELECT now() + interval '1 hour' AS expiry \gset
ALTER ROLE hydra_admin LOGIN VALID UNTIL :'expiry';
```

Give only that temporary credential to the fleet bootstrap step. It connects as `hydra_admin` on `postgres`; the shared [bootstrap SQL](https://github.com/ConnorBaker/hydra/blob/d52739c93777eebab59ad249d904dd67cfc22eaf/deploy/postgres/bootstrap-grouped.sql) creates the seven databases and their roles. Never grant `azure_pg_admin` to these logins.

**Even on failure**, as `fleetdba` run `ALTER ROLE hydra_admin NOLOGIN NOCREATEDB NOCREATEROLE PASSWORD NULL;`, verify no sessions remain and remove the temporary credential. Reconcile partial state rather than retrying.

Before activation, as DBA run `REVOKE CREATE ON SCHEMA public FROM PUBLIC;` in each application database ([Azure owns the schema](https://learn.microsoft.com/en-us/azure/postgresql/security/security-access-control)). If needed, the database owner can temporarily grant only `CONNECT` to `fleetdba` for that step and revoke it immediately. Check application access and cross-database denials.

Zone failover changes the backend, not the FQDN. Reconnect and recheck the primary and pending writes; do not replay blindly. Monitor auto-growing 32 GiB storage, costs and [seven-day point-in-time recovery](https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/concepts-backup-restore). Prove restore to an isolated server and retain independent backups and witnesses before retirement.
