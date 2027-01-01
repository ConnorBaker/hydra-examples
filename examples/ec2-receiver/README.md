# Verify both EC2 canaries on a cold receiver

**Custom project?** Follow the [site handoff](../../docs/consumer.md#site-handoff). Run the export and package commands in the clean, locked consumer checkout, not the OpenTofu caller or Recipes root. Use its `vm` app for `fleet`, `lib.mkReceiver` for export and matching `cloud-recover` package. Do not use a stock receiver for a site-bound record.

For grouped Azure or GCE VMs, use [cloud recovery](../../docs/cloud-recovery.md). Only the database grants, pair export and evidence checks below are shared.

Keep ingress fenced. Do this after the [grouped EC2 canary](../../docs/ec2.md), before cutover, on **one additional, independent machine**. The canary proves replay and settlement, not that a new store can recover either output from S3. This is an operator procedure for an authorized fresh deployment, not another infrastructure root or evidence of an AWS run.

## Arrange access before installing the fleet

- Provision a dedicated x86_64 Linux Nitro instance with IMDSv2 required, new encrypted storage, a fresh local `/nix/store` and Nix database and Nix flakes. The reader package supplies Python and the pinned issuer. Budget for the instance, disk and reads. No shared store, restored worker disk, staging or artifact signing key, installer state or operator credentials. Exclude concurrent users, builds and GC during recovery. Verify the instance, host key, account, region, volume and role independently. Its DMI `board_asset_tag` must report its instance ID.
- Give **only this instance** a separate cache reader role equivalent to [reader_policy](../../modules/terraform/binary-cache/main.tf): `s3:GetBucketLocation` and `s3:ListBucket` on the installed bucket, `s3:GetObject` on its objects. Review effective permissions, including resource policies: no write, delete or publisher access. Allow private S3 access over HTTPS.
- Authorize private TCP 5432 from this receiver to the writer only. **Managed EC2:** use the RDS writer name and verified RDS CA bundle. **NixOS HA:** set [the independent receiver address](../nixos-ha/README.md#independent-receiver) before provisioning. Check `receiver_ipv4` against the independently verified instance address, the `/32` `hydra_receiver` rule on each Patroni member and the separate network authorization. Pin `writer.hydra.internal` on the receiver to the independently checked current primary's private IP; verify the writer certificate against the deployment CA. Stop on promotion or route uncertainty. The stock roots do **not** create this machine, its security-group rules, login or grants. Do not insert a receiver into the application inventory or reuse controller access.

### Restricted database login

Have the authorized DBA provision a new, unprivileged role with a unique random password via an authenticated private `psql -X -v ON_ERROR_STOP=1` session on the verified primary. Keep login disabled through grant review. No memberships, journal access or administrative privileges. Do not re-enable a retired bootstrap login.

```text
CREATE ROLE hydra_receiver NOLOGIN NOINHERIT;
ALTER ROLE hydra_receiver SET default_transaction_read_only = on;
SET password_encryption = 'scram-sha-256';
\password hydra_receiver
```

After installation and canary, review [the receiver grants](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/postgres/grant-grouped-receiver.sql) with each schema owner. They expose sensitive raw installation history. From the locked checkout, obtain `grants=$(nix build --no-link --print-out-paths .#receiver-grants)` and run `psql -Xw -1 -d DATABASE -f "$grants"` as the authorized owner in each of `source_a`, `ledger_a`, `source_b`, `ledger_b` and `managed` against the verified writer. Each commits separately. Do not grant by schema prefix: other schemas can contain private observer views. Never grant access to future objects, capacity journals or evaluator journals.

Check effective privileges and primary/TLS identity independently before use. Require SELECT and no write, schema creation, role assumption or privileged function access. A read-only transaction default is not authorization. Stop on partial grants, warnings or uncertainty. Only after review may the DBA enable `ALTER ROLE hydra_receiver LOGIN;`. Verify the five permitted connections and denial of journal access as the actual receiver.

## Export the exact pair on the provisioner

Use the same clean, reviewed Git revision and lock on both machines. Keep the verified database forward open and other writers and supervisors fenced. In the original Bash session with `fleet`, `private`, `file` and `state` from the installation guide, set `RECEIVER_ID` to the independently verified instance ID. Require intact original intent and handles. The repeated `fleet canary` must replay those same forced triggers through every controller. Never substitute a recent run or new nonce. Back up the new checkpoint after replay. In the **site** checkout replace the `receiver = …;` line below with `receiver = recipes.lib.mkReceiver;` (`recipes` there refers to the local flake).

```sh
set -eo pipefail
umask 077
export RECEIVER_ID="${RECEIVER_ID:?}" DEPLOYMENT="${file:?}" STATE="${state:?}"
for f in "$STATE"/canary{,-a,-b,-complete}.json; do test -s "$f"; done
fleet canary
fleet verify-settled
bundle=$(mktemp -d "${private:?}/receiver.XXXXXXXX")
nix eval --no-update-lock-file --impure --json --expr '
  let
    recipes = builtins.getFlake ("git+file://" + toString ./.);
    read = path: builtins.fromJSON (builtins.readFile path);
    state = builtins.getEnv "STATE";
    deployment = read (builtins.getEnv "DEPLOYMENT");
    receiver = if deployment ? provider then recipes.lib.mkCloudReceiver else recipes.lib.mkEc2Receiver;
  in receiver {
    inherit deployment;
    completed = read (state + "/completed.json");
    keys = read (state + "/public.json");
    instanceId = builtins.getEnv "RECEIVER_ID";
  }' >"$bundle/profiles.json"
cp "$STATE"/canary{,-a,-b,-complete}.json "$bundle/"
(cd "$bundle" && sha256sum profiles.json canary{,-a,-b,-complete}.json)
```

For a site require `profiles.json` → `workload` to equal the authenticated `lib.identity.workload` and `completed.json` → `record.bindings.workload` (stock omits this field). Match the installed project, ordered selection, CPU limits and both source identities, not just job labels. Compare both profiles' `trustedPublicKey` with the independently retained **artifact public key**, not a staging key. Verify writer, region, bucket, `wireHistory`, IDs, epochs and paths against the installation and canary. Transfer **only these five files** in a private bundle over an authenticated channel. Azure and GCE readers also need the separately verified public deployment output, outside this bundle. Verify their hashes from an independent record. Never copy the operator directory.

The receiver checks both saved handles against the completion record and the [fixed lane allocation](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/model/spec.nix) in each profile. A durable epoch is the string `2` followed by the canonical unsigned decimal value of 16 random bytes. Parent run IDs are integers 1–1000 for lane `a` and 1001–2000 for `b`, regardless of project or shared evaluation. These checks cannot authenticate a plausible but altered pair: the issuer looks up the trigger, not the saved epoch and run ID. Keep the provisioner replay and independent transfer checks.

## Recover once on the receiver

As root in the original locked checkout (not the bundle), prepare the packaged reader and pinned issuer before installing any credentials. Use the **consumer** checkout for a custom site and the Recipes checkout for the stock workload. Use a clean administrative environment. Do not enable the fleet cache as a substituter.

```sh
set -eo pipefail
umask 077
reader=$(nix build --no-update-lock-file --no-link --print-out-paths .#cloud-recover)
test -x "$reader/bin/cloud-recover"
mkdir -m 0700 /run/hydra-fleet
```

Deliver just `ca.pem` and `pgpass` to that directory through a separate secure channel, root-owned regular files mode 0600. Use five libpq lines `WRITER:5432:DATABASE:hydra_receiver:PASSWORD` with the exact writer name and databases above; escape `:` and `\` per libpq. Keep secrets out of arguments, Git, Nix and logs. The [adapter](recover.py) creates the receiver's own `pg.conf` using `verify-full`, primary-only sessions and this password file. S3 uses the instance profile.

Set `bundle` to the absolute receiver-side directory. Stop on any error; a partial file is not evidence.

```sh
evidence=$(mktemp "${bundle:?}/evidence.XXXXXXXX")
"$reader/bin/cloud-recover" "$bundle" >"$evidence"
cat "$evidence"
```

### Evidence checks

Require exit zero and both lanes. For each original `triggerId`, the [adapter](recover.py) invokes `hydra-managed-warm-issuer-postgres --recover-published-from-cache PROFILE TRIGGER_ID` with that lane's profile. This checks the installed group, winning result and signed closure. Each successful issuer invocation must return exactly one JSON receipt on stdout. The adapter emits one combined report; match `instanceId`, `canary` and both `recovery` entries with independent evidence. The two published realization request IDs must be distinct; the shared registry allocates them independently of parent run IDs. Decode each `receipt.reference` JSON string and compare `key` (`published-HISTORY-REQUEST-GENERATION-ASSIGNMENT`) to the original `wireHistory` and winning realization. Preserve IDs as decimal strings. The canary requires generation zero, **not** assignment zero.

Both outputs must start absent. An unrelated key **under the right name** must fail as untrusted for that exact path, leaving it absent. The real key must return `confirmed` with the expected `path`, `narHash`, `narSize` and `closureSha256`. The stock sample requires the exact local file (`a` or `b` plus newline). For a custom site the adapter re-hashes the actual output tree against the confirmed NAR hash after import and every replay; compare the exact selected paths and project-specific bytes independently (manual and JSON index in the catalog template). The wrong key must still fail after retention. The real key must then return the same receipt, including reference, NAR and closure digest, with only status changed to `skipped`. That replay verifies retention, **not** another cold import.

This adapter verifies the original forced canaries **only**. For later ingress trials, require independent signed recovery of those exact triggers using the pinned issuer, verified lane profiles for a new cold reader and the same evidence checks; never edit or reuse canary records to stand in for different work.

Secure the bundle, evidence, instance and access checks off-host. Recheck `fleet verify-settled` on the provisioner before continuing the EC2 guide. On failure keep traffic fenced, preserve disks and evidence and reconcile; use another authorized fresh receiver for a new cold trial. Never reset the registry or delete store paths to make a pass. Retire temporary access, login, instance and volumes only after approval and retention review.
