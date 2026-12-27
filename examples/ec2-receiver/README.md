# Verify both EC2 canaries on a cold receiver

Keep ingress fenced. Do this after the [grouped EC2 canary](../../docs/ec2.md), before cutover, on **one additional, independent machine**. The canary proves replay and settlement, not that a new store can recover either output from S3. This is an operator procedure for an authorized fresh deployment, not another infrastructure root or evidence of an AWS run.

## Arrange access before installing the fleet

- Provision a dedicated x86_64 Linux Nitro instance with IMDSv2 required, new encrypted storage, a fresh local `/nix/store` and Nix database, Nix flakes and Python 3.11+. Budget for the instance, disk and reads. No shared store, restored worker disk, staging or artifact signing key, installer state or operator credentials. Exclude concurrent users, builds and GC during recovery. Verify the instance, host key, account, region, volume and role independently. Its DMI `board_asset_tag` must report its instance ID.
- Give **only this instance** a separate cache reader role equivalent to [reader_policy](../../modules/terraform/binary-cache/main.tf): `s3:GetBucketLocation` and `s3:ListBucket` on the installed bucket, `s3:GetObject` on its objects. Review effective permissions, including resource policies: no write, delete or publisher access. Allow private S3 access over HTTPS.
- Authorize private TCP 5432 from this receiver to the writer only. **Managed EC2:** use the RDS writer name and verified RDS CA bundle. **NixOS HA:** set [the independent receiver address](../nixos-ha/README.md#independent-receiver) before provisioning. Check `receiver_ipv4` against the independently verified instance address, the `/32` `hydra_receiver` rule on each Patroni member and the separate network authorization. Pin `writer.hydra.internal` on the receiver to the independently checked current primary's private IP; verify the writer certificate against the deployment CA. Stop on promotion or route uncertainty. The stock roots do **not** create this machine, its security-group rules, login or grants. Do not insert a receiver into the application inventory or reuse controller access.

Have the authorized DBA provision a new, unprivileged login with a unique random password via an authenticated private `psql -X -v ON_ERROR_STOP=1` session. No memberships, journal access or administrative privileges. Do not re-enable a retired bootstrap login.

```text
CREATE ROLE hydra_receiver LOGIN NOINHERIT;
ALTER ROLE hydra_receiver SET default_transaction_read_only = on;
SET password_encryption = 'scram-sha-256';
\password hydra_receiver
```

After installation and canary, as the authorized owners, run the following in **each** of `source_a`, `ledger_a`, `source_b`, `ledger_b`, `managed` with the same error handling. Review the matched schemas first: this permits reading sensitive raw demo history. Grant only on existing Hydra objects, not future tables, observer views, capacity journals or evaluator journals.

```text
SELECT format('GRANT CONNECT ON DATABASE %I TO hydra_receiver', current_database()) \gexec
SELECT format('GRANT USAGE ON SCHEMA %I TO hydra_receiver; GRANT SELECT ON ALL TABLES IN SCHEMA %I TO hydra_receiver', nspname, nspname)
FROM pg_namespace WHERE starts_with(nspname, 'hydra_') \gexec
```

Check effective privileges and primary/TLS identity independently before use. Require SELECT and no write, schema creation, role assumption or privileged function access. A read-only transaction default is not authorization. Stop on partial grants, warnings or uncertainty.

## Export the exact pair on the provisioner

Use the same clean, reviewed Git revision and lock on both machines. In the original Bash session from the EC2 guide, set `RECEIVER_ID` to the independently verified instance ID. Require intact original intent and handles. The repeated `fleet canary` must replay those same forced triggers through every controller. Never substitute a recent run or new nonce.

```sh
set -eo pipefail
umask 077
export RECEIVER_ID="${RECEIVER_ID:?}" DEPLOYMENT="${file:?}" STATE="${state:?}"
for f in "$STATE"/canary{,-a,-b,-complete}.json; do test -s "$f"; done
fleet canary
fleet verify-settled
bundle=$(mktemp -d "${private:?}/receiver.XXXXXXXX")
nix eval --impure --json --expr '
  let
    recipes = builtins.getFlake ("git+file://" + toString ./.);
    read = path: builtins.fromJSON (builtins.readFile path);
    state = builtins.getEnv "STATE";
  in recipes.lib.mkEc2Receiver {
    deployment = read (builtins.getEnv "DEPLOYMENT");
    completed = read (state + "/completed.json");
    keys = read (state + "/public.json");
    instanceId = builtins.getEnv "RECEIVER_ID";
  }' >"$bundle/profiles.json"
cp "$STATE"/canary{,-a,-b,-complete}.json "$bundle/"
(cd "$bundle" && sha256sum profiles.json canary{,-a,-b,-complete}.json)
```

Compare both profiles' `trustedPublicKey` with the independently retained **artifact public key**, not a staging key. Verify writer, region, bucket, `wireHistory`, IDs, epochs and paths against the installation and canary. Transfer **only these five files** in a private bundle over an authenticated channel. Verify their hashes from an independent record. Never copy the operator directory.

The receiver checks both saved handles against the completion record and the [fixed demo allocation](../../modules/hydra/demo.nix) in each profile. A durable epoch is the string `2` followed by the canonical unsigned decimal value of 16 random bytes. Parent run IDs are integers 1–1000 for `demo/a` and 1001–2000 for `demo/b`, even with shared evaluation. These checks cannot authenticate a plausible but altered pair: the issuer looks up the trigger, not the saved epoch and run ID. Keep the provisioner replay and independent transfer checks.

## Recover once on the receiver

As root in the trusted recipes checkout (not the bundle), prepare the pinned wrapped issuer before installing any credentials. Use a clean administrative environment. Do not enable the fleet cache as a substituter.

```sh
set -eo pipefail
umask 077
issuer=$(nix build --no-link --print-out-paths --impure --expr '
  (builtins.getFlake ("git+file://" + toString ./.)).inputs.hydra.packages.x86_64-linux.hydra-managed-warm-issuer-postgres')
test -x "$issuer/bin/hydra-managed-warm-issuer-postgres"
mkdir -m 0700 /run/hydra-fleet
```

Deliver just `ca.pem` and `pgpass` to that directory through a separate secure channel, root-owned regular files mode 0600. Use five libpq lines `WRITER:5432:DATABASE:hydra_receiver:PASSWORD` with the exact writer name and databases above; escape `:` and `\` per libpq. Keep secrets out of arguments, Git, Nix and logs. The [adapter](recover.py) creates the receiver's own `pg.conf` using `verify-full`, primary-only sessions and this password file. S3 uses the instance profile.

Set `bundle` to the absolute receiver-side directory. Stop on any error; a partial file is not evidence.

```sh
evidence=$(mktemp "${bundle:?}/evidence.XXXXXXXX")
PATH="$issuer/bin:$PATH" PYTHONPATH="$PWD/modules/hydra" \
  python3 -B examples/ec2-receiver/recover.py "$bundle" >"$evidence"
cat "$evidence"
```

Require exit zero and both lanes. For each original `triggerId`, `hydra-managed-warm-issuer-postgres --recover-published-from-cache` checks the installed group, winning result and signed closure. Each successful invocation must return exactly one JSON receipt on stdout. The two published realization request IDs must be distinct; the shared registry allocates them independently of parent run IDs. This demo requires generation zero, **not** assignment zero.

Both outputs must start absent. An unrelated key **under the right name** must fail as untrusted for that exact path, leaving it absent. The real key must return `confirmed` and yield the exact local file (`a` or `b` plus newline). The wrong key must still fail after retention. The real key must then return the same receipt, including reference, NAR and closure digest, with only status changed to `skipped`. That replay verifies retention, **not** another cold import.

Secure the bundle, evidence, instance and access checks off-host. Recheck `fleet verify-settled` on the provisioner before continuing the EC2 guide. On failure keep traffic fenced, preserve disks and evidence and reconcile; use another authorized fresh receiver for a new cold trial. Never reset the registry or delete store paths to make a pass. Retire temporary access, login, instance and volumes only after approval and retention review.
