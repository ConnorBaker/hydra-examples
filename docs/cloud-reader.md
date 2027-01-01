# A separate recovery login for EKS, AKS and GKE

**After `install` and before any cold read**, provision this reader once. It is required for `smoke --image` and `recover-cache` on [EKS](../examples/eks-fleet/README.md), [AKS and GKE](cloud-fleet.md). EKS `smoke` without an image does not start a reader. Keep ingress fenced. This separately authorized step also enables standalone `recover-cache`. For VMs use [VM recovery](cloud-recovery.md).

The [pinned](support.md) `hydra-managed-warm-issuer-postgres --recover-published-from-cache` reads sensitive raw history through the installed [service references](../examples/eks-fleet/config.nix). The `hydra-cache-reader` service account authorizes object reads, not database access. Never give the issuer controller or observer credentials or a signing key.

## DBA and schema owners: private writer only

On the trusted private admin host, match the deployment’s `writer` to `bindings.writer` in `fleet-receipts.json` and independent records. Verify private DNS from host and cluster. Set `writer` to that hostname, `ca` to the absolute path of the verified installation `ca.pem` and `dba` as follows:

| Cluster | Writer and trust | `dba` |
|---|---|---|
| [EKS](../examples/eks-fleet/README.md) | RDS writer FQDN and verified RDS CA bundle; use an approved private network path | authorized RDS administrator (`hydra_admin` in the sample) |
| [AKS](../examples/azure/fleet/kube.md) | [Flexible Server](../examples/azure/fleet/db.md) returned FQDN, Azure root bundle; confirm `PUBLIC` cannot create in `public` | `fleetdba` |
| [GKE](../examples/gcp/fleet/kube.md) | [Cloud SQL](../examples/gcp/fleet/db.md) `PRIVATE_SERVICES_ACCESS` instance DNS name without trailing dot, global and regional shared CA bundle | `postgres` |

Use Bash and PostgreSQL 18 `psql` in the reviewed Recipes checkout (stock) or the original locked [consumer checkout](consumer.md#site-handoff) for a custom workload. Both export the pinned `receiver-grants` package. Never use an IP, alias, public endpoint, retired temporary login or Cloud SQL users API (it can grant admin membership). Disable tracing and recording; keep passwords out of arguments, logs, Git, Nix and OpenTofu.

```bash
set -euo pipefail
umask 077
owner=(env -i PATH="$PATH" PGHOST="${writer:?}" PGPORT=5432 PGSSLMODE=verify-full
       PGSSLROOTCERT="${ca:?}" PGTARGETSESSIONATTRS=read-write psql -X -W -v ON_ERROR_STOP=1)
"${owner[@]}" -U "${dba:?}" -d postgres
```

Check `\conninfo` and require `SELECT pg_is_in_recovery();` to return false. Create a **new** role as in the [restricted login procedure](../examples/ec2-receiver/README.md#restricted-database-login), but leave login disabled until grants are checked. Use a unique vaulted random password (64 lowercase hex characters) at the prompt.

```text
CREATE ROLE hydra_receiver NOLOGIN NOINHERIT;
ALTER ROLE hydra_receiver SET default_transaction_read_only = on;
SET password_encryption = 'scram-sha-256';
\password hydra_receiver
\q
```

Have the authorized owner review [the shared grants](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/deploy/postgres/grant-grouped-receiver.sql). Confirm `hydra_control` owns both sources and ledgers and inherits `hydra_managed_owner` on `managed` as [bootstrapped](https://github.com/ConnorBaker/hydra/blob/c5bde5aaa8b426bc448d0f76707c2df1098610bc/deploy/postgres/bootstrap-grouped.sql). Supply its password only at the prompt here.

```bash
grants=$(nix build --no-update-lock-file --no-link --print-out-paths .#receiver-grants) || exit 1
for db in source_a ledger_a source_b ledger_b managed; do
  "${owner[@]}" -U hydra_control -1 -d "$db" -f "$grants"
done
```

Each database commits separately. Stop on warnings, missing expected schemas, uncertain replies or partial grants. Check **effective** privileges including `PUBLIC`: of seven fleet databases, only these five, and only CONNECT, USAGE on the listed schemas and SELECT on existing tables. Require no write, schema creation, role membership or assumption, admin rights, privileged functions, private observer views, evaluator or capacity journals, or future-object grants. A read-only default does not enforce this. Do not broaden grants to fix a failure. Only after review, reconnect as the same DBA on `postgres`, recheck the writer and run `ALTER ROLE hydra_receiver LOGIN;`.

## Operator: create one immutable Secret

On the verified private operator host prepare a new directory `reader` (absolute path, mode `0700`, outside Git) containing only two regular files, mode `0600`: `ca.pem` (the same verified bundle) and `pg_service.conf`. Do **not** copy another Secret. Repeat the stanza below once per database (`source_a`, `ledger_a`, `source_b`, `ledger_b`, `managed`), changing section and `dbname` together. Substitute the exact hostname and receiver password without quotes. No passfile or other mount is available.

```ini
[source_a]
host=WRITER
port=5432
user=hydra_receiver
password=RECEIVER_PASSWORD
dbname=source_a
sslmode=verify-full
sslrootcert=/run/hydra/postgres/ca.pem
target_session_attrs=primary
options=-c default_transaction_read_only=on
```

Independently review all five entries and match both receipts’ PostgreSQL `serviceFile` to `/run/hydra/postgres/pg_service.conf`. Test all five locally, overriding only the Pod CA path (use a simple path without spaces or quoting characters). Require TLS, the correct database, `hydra_receiver`, primary (`f`), read-only (`on`) and no journal CONNECT (`f`, `f`). Use `primary`, not `read-write`, for a read-only session on the writer.

```bash
set -euo pipefail
umask 077
conf="${reader:?}/pg_service.conf"
ca="$reader/ca.pem"
for db in source_a ledger_a source_b ledger_b managed; do
  env -i PATH="$PATH" PGSERVICEFILE="$conf" psql -Xw -v ON_ERROR_STOP=1 \
    -d "service=$db sslrootcert=$ca" -c '\conninfo' \
    -c "SELECT current_database(), current_user, pg_is_in_recovery(), current_setting('transaction_read_only'),
               has_database_privilege('journal_a','CONNECT'), has_database_privilege('journal_b','CONNECT');"
done
```

Export the private `KUBECONFIG`. Set `context`, `state` (private installer directory) and `deployment` (path to the original OpenTofu output: `$fleet/aws.json` on EKS or `$record/deployment.json` on AKS/GKE). On EKS use `context=$cluster` and `state=$fleet`. Verify the account, cluster, namespace UID, writer and the exact original version 2 receipt file independently, including `bindings.workload` against the approved `lib.identity.workload` (both workload fields absent for stock). Exclude concurrent namespace and Secret changes. The following checks compare the local records; they do not authenticate them. Require Secret encryption at rest, restrict Pod creation, exec and Secret access, and exclude Secret bodies from logs. Create only; never overwrite.

```bash
set -euo pipefail
umask 077
k=(kubectl --context "${context:?}" -n hydra-fleet)
server=$("${k[@]}" config view --minify -o jsonpath='{.clusters[0].cluster.server}')
cmp "${state:?}/database.started" "$state/database.complete"
jq -e --arg server "${server:?}" --slurpfile pin "$state/database.complete" \
    --slurpfile record "$state/fleet-receipts.json" '
  ($pin | length) == 1 and ($record | length) == 1 and $record[0].version == 2 and
  ($record[0].bindings | {cluster,endpoint,writer}) == {cluster,endpoint,writer} and
  ($pin[0] | {cluster,endpoint,writer}) == {cluster,endpoint,writer} and
  ($pin[0] | has("workload")) == ($record[0].bindings | has("workload")) and
  $pin[0].workload == $record[0].bindings.workload and
  $pin[0].namespace == "hydra-fleet" and
  (if .provider == null then (.rds_admin_secret_arn != null and .cache == null)
   else (.provider == "azure" or .provider == "gcp") and .profile == "kubernetes" and .ingress == false end) and
  all((.endpoint,$server); test("^https://[a-zA-Z0-9.-]+(:443)?\\z")) and
  (.endpoint | rtrimstr(":443")) == ($server | rtrimstr(":443"))' "${deployment:?}" >/dev/null
kubectl --context "$context" get namespace hydra-fleet -o json |
  jq -es --slurpfile pin "$state/database.complete" '
    length == 1 and ($pin | length) == 1 and .[0].status.phase == "Active" and
    .[0].metadata.deletionTimestamp == null and (.[0].metadata.uid | type == "string" and length > 0) and
    .[0].metadata.uid == $pin[0].uid' >/dev/null
test ! -e "$state/receiver.uid" && test ! -L "$state/receiver.uid" || exit 1
uid=$("${k[@]}" create secret generic hydra-postgres-receiver --dry-run=client -o json \
  --from-file="pg_service.conf=$conf" --from-file="ca.pem=$ca" |
  jq '.immutable = true' | "${k[@]}" create -f - -o jsonpath='{.metadata.uid}')
[[ $uid =~ ^[a-zA-Z0-9-]+$ ]]
"${k[@]}" get secret hydra-postgres-receiver -o json |
  jq -e --arg uid "$uid" --rawfile pg "$conf" --rawfile ca "$ca" '
    .metadata.uid == $uid and .metadata.deletionTimestamp == null and
    .immutable == true and .type == "Opaque" and
    .data == {"pg_service.conf": ($pg | @base64), "ca.pem": ($ca | @base64)}' >/dev/null
(set -C; printf '%s\n' "$uid" > "$state/receiver.uid")
```

Retain `receiver.uid` in the installer backup, along with the Secret UID and verified inputs privately. The pin is from **creation**, not a later lookup by name. Require a successful, byte-exact readback before use. The [operator](../scripts/deploy-eks-fleet.sh) checks UID, immutability, type and field names; it does not validate the password or grants. After an ambiguous create or failed readback stop and reconcile independently; do not retry, overwrite or reconstruct the pin. The [root helper](../examples/eks-fleet/helper.sh) must mount this Secret read-only at `/run/hydra/postgres` (mode `0400`, no `fsGroup`), not in the [object-cache sidecar](../modules/eks/cloud-cache.nix). Stop on any mismatch. `smoke` submits real work. Require cold confirmation for both original triggers and [separate settlement evidence](../examples/eks-fleet/README.md#verify-settlement) before cutover. Never resubmit `smoke` to repair missing recovery evidence.
