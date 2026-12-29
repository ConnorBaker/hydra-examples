# Cloud SQL bootstrap (managed VMs and Kubernetes only)

Before provisioning, enable the Cloud SQL Admin, Service Networking and Cloud DNS APIs. Reserve a free regional `/24` in the existing [private services access](https://docs.cloud.google.com/sql/docs/postgres/configure-private-services-access) allocation. Cloud SQL [implicitly admits RFC1918 sources](https://docs.cloud.google.com/sql/docs/postgres/authorize-networks): use an isolated VPC and enforce egress policy **before** creation. Only the trusted admin `/32`, application clients and, during approved VM recovery only, the independent `receiver_ipv4` `/32` should reach the database on TCP 5432. No `authorized_networks` list can enforce that restriction for you.

## Verify the writer

From the private admin host, set `project` and `instance` from the reviewed site (`instance` is `db-` followed by the site name), `writer` to the deployment writer, and `ca` to the absolute path of the independently verified PEM bundle. Combine Google's [global and region-specific shared CA bundles](https://docs.cloud.google.com/sql/docs/postgres/manage-ssl-instance); distribute that same trust file to all clients. Monitor expiry even with automatic rotation at maintenance.

```bash
gcloud sql instances describe "$instance" --project="$project" \
  --format='yaml(name,region,state,dnsNames,ipAddresses,settings.ipConfiguration)'
getent ahostsv4 "$writer"
```

Require `RUNNABLE`, only a private IP, the intended VPC, encrypted connections and shared CA. Match `writer` to the `PRIVATE_SERVICES_ACCESS` / `INSTANCE` entry of [`dnsNames`](https://docs.cloud.google.com/sql/docs/postgres/configure-ssl-instance) without its trailing dot. The private Cloud DNS zone maps just that hostname to the private IP. Check the same resolution on VMs or in Pods. Require `sslmode=verify-full` on every connection. Never substitute the IP, an alias or `verify-ca`.

## One-time DBA steps

On a **fresh, empty** instance only, set a vaulted password for the [default DBA](https://docs.cloud.google.com/sql/docs/postgres/users); never put either password in OpenTofu, command arguments or logs.

```bash
gcloud sql users set-password postgres --instance="$instance" --project="$project" --prompt-for-password
env -i PATH="$PATH" PGHOST="$writer" PGPORT=5432 PGSSLMODE=verify-full PGSSLROOTCERT="$ca" \
  psql -X -W -v ON_ERROR_STOP=1 -U postgres -d postgres
```

Check `\conninfo` and require `SELECT pg_is_in_recovery();` to return false. Create a short-lived login in `psql`, **not** via the Cloud SQL users API (which can grant `cloudsqlsuperuser`). Prompt with a separate random password.

```sql
CREATE ROLE hydra_admin NOLOGIN CREATEDB CREATEROLE;
\password hydra_admin
SELECT format('ALTER ROLE hydra_admin LOGIN VALID UNTIL %L', now() + interval '30 minutes') \gexec
```

Use the temporary login, never `postgres`, and the verified CA for the profile's bootstrap. Keep password files mode 0600 without trailing newlines. Run it once as `hydra_admin` on `postgres`; [shared SQL](https://github.com/ConnorBaker/hydra/blob/67d9c6f4e08e9884d8e7da48c15219b19cf3e32a/deploy/postgres/bootstrap-grouped.sql) creates all seven databases and separates application logins. **Even on failure**, stop the installer, revoke temporary access as `postgres` (`ALTER ROLE hydra_admin NOLOGIN NOCREATEDB NOCREATEROLE PASSWORD NULL;`), check no `hydra_admin` sessions remain and remove the temporary password. Reconcile partial writes; never bootstrap over a restore.

## Operations

Budget for both zones, SSD growth from 30 to 100 GB, DNS and backups. Monitor free space, zone placement and backup success; OpenTofu ignores post-creation disk size and preferred zone changes. Test restoration in isolation (eight automated backups, seven days of transaction logs); after failover reverify DNS, TLS, writer and pending writes. Retirement requires separate approval: set both `deletion_protection` and `deletion_protection_enabled` false and apply only those changes before reviewing destruction. Retained backups and the 30-day final backup still incur charges.
