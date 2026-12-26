# Upgrade a grouped history without rewriting it

For the two `demo` lanes the supported upgrade is a **drain, archive and fresh start**. `registration-v1` and `registration-v2` are different histories, not a database schema rename. Both may assign run `1` or `1001`. Never match a historical URL by numeric run ID alone.

The [upstream contract](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/docs/manual/HydraDocs/Deployment/Autoscaling.lean#L600) requires a fresh installation. [The two direct translation controls](testing.md#postgresql-and-protocol-checks) pass only when the incompatible visits are refused read-only and original-client recovery succeeds. Do not copy or edit old scopes, registration streams, evaluator journals, authority bindings or cursors. EKS receipt-file version 2 and native result version 2 are unrelated to the registration stream.

The [shared evaluation layout](architecture.md#routing-by-attempt-not-jobset) is independent of registration protocol version. Keep the original routing when reading a history: an older paired installation can have jobset B's initial attempts in `journal_b`, whereas `shared-v1` requires them in `journal_a`. Neither a backup restore nor a change of client permits reclassifying those attempts. This procedure is not an in-place conversion of a paired fleet to shared routing.

## What changes and what stays put

A **history** is the durable record of which requests this installation accepted, what its evaluators reported and selected, which worker was authorized to build each selection, and the results and charges that survived. A **registration stream** defines how clients record and resume those requests. The v2 client cannot take over a v1 roster just because the database names look the same. A new installation has a different identity (`wireHistory`); this is not the Hydra Git revision.

| Situation | Action |
| --- | --- |
| Fresh grouped deployment | Start on v2. There is no old history to upgrade. |
| Restart, scale or recover machines in the same group | Keep the same databases, receipts and history. Recheck changed worker identities. Do not archive or renumber work. |
| Old single-host `demo/hello` | Retain its old endpoints, cache and retry handling separately. This tool does **not** import it into `demo/a` or `demo/b`. |
| Eligible grouped v1 → v2 | Fence, drain, freeze, pair the old installation with an unused new one, seal and verify below. Never rewrite old entries. |

Example: an old `demo/a` caller lost the response to `build_42`. Its archived receipt says run 1, epoch X. A different request in the new group can also be run 1, epoch Y. An exact retry of `build_42` gets X from the archive, **without starting another build**. A changed force flag is a conflict. A new request needs a new qualified ID. An unrecognized delayed message is not a new request. Keep the original private artifacts and public verification keys separately: the archive is not a cache backup.

## Before switching

1. Independently fence **every** writer to the old gateway, including direct calls, queue consumers, redrive and operator tools. Retain ingress messages and the original retry IDs. Keep the old services available to finish admitted work. Do not redirect a queue to the new gateway.
2. Drain with the original v1 clients. For the tested `d289fb774` clients this includes separate successor settlement and predecessor retirement where applicable. Retain the actual termination or journal evidence. A missing ticket, failed or incomplete request, unknown registration, pending selection, unpaired grant, nonzero balance or unmatched child blocks the handover. Do not clear a charge manually. The older `7b3457aec` → `d289fb774` [within-v1 control](testing.md#additional-comparisons) is not a general-purpose migration of old installations.
3. Stop old scheduling, polling and workers. Keep a read-only route to the **original** gateway for exact historical GETs. Back up the databases, signed cache, trusted public keys, original operator records and matching client images. Verify the original installation with its matching installer. Independently verify artifact recovery before retiring the old worker plane. The archive contains run responses, not NARs.
4. Provision the group on v2 with the existing fresh installer, separate databases, operator state, routes and journal authorities. Keep clients, schedulers, registration and workers disabled. Verify both installations and independently retain their latest checkpoints while no writers can advance either group. Do not copy a v1 receipt into the new state directory.
   - **Grouped EC2 target:** stop after `finalize`, observer installation (`fleet grants` on fresh EC2) and the initial `checkpoint`, before `first-start`, `activate`, the canary or worker registration. For EC2 use the [fresh group pause point](ec2.md#registration-and-canary). See [action order](ec2.md#action-order-and-retry-rules).
   - **New EKS target:** after the separate bootstrap use [install with `--stop-after-roster`](../examples/eks-fleet/README.md#reinstall-upgrade-and-restore). This creates credentials and the witnessed roster but stops before normal workloads. Keep the target and its operator state separate from the retiring group. Do not run an ordinary install first and then try to undo activation.

If a producer died with an open journal, check [H12](upstream.md#h12-evaluator-progress) before planning downtime. A successful child, `transferred` or `recovered` is not a seal. Preserve the original state and stop; neither an outage nor an ambiguous Start authorizes a second registration.

## When v1 has no selection ticket

A sealed assignment-1 successor may lack the requested job, either with the same prefix (`missing selected output`) or with a changed prefix and **no matching job**. Use the [original-stream procedure](https://github.com/ConnorBaker/hydra/blob/57fd6fd54a3a5f9caa45639606a4cc288ccefe61/docs/manual/HydraDocs/Deployment/Evaluators.lean#L182), not v2 settlement:

1. Keep the original client, installation, evaluator journals, request and both grants. Verify the transfer, seal, absence of a ticket **and** absence of a child or realization claim. A changed prefix **with** the job present, a missing journal or an orphan delivery needs investigation; never infer non-delivery from a failed visit.
2. Independently prove that assignment 0 is quiescent or externally terminated. On the original client use `--retire-grouped-predecessor` with the [appropriate proof](architecture.md#evaluation-recovery-and-release). Preserve its immutable evidence and repeat only the identical operation after an uncertain reply. An unreachable journal or a timeout is not proof.
3. Account for assignment 1 as consumed legacy evaluator capacity. Finish delivered realizations on the original stream, allowing for that hold. Keep the original history isolated with its outstanding obligation when retiring the group. Do not manufacture a ticket, change the stream or edit ledger or journal rows.

**Check the ledger even if the gateway reports `failed`.** In both original v1 cases the gateway could show `pending` while [checking retained reports](https://github.com/ConnorBaker/hydra/blob/d289fb7744b1b96fd493f43f8458244e10880e95/packages/gateways/web/implementations/gateway/HydraWeb/Jobsets/Remote/Journal.lean#L132-L184). Once checked, the journal reported `succeeded`, the run reported `failed` (`Some selected outputs have no accepted admission`) and there were no builds. Operation 4 was still pending and charged. The [original gateway verdict](https://github.com/ConnorBaker/hydra/blob/d289fb7744b1b96fd493f43f8458244e10880e95/packages/gateways/web/implementations/gateway/HydraWeb/Jobsets/DurableEvaluator.lean#L283-L302) is not a release receipt.

**Stop here for this history.** Retiring a group with a retained hold is not a successful `verify-released`, `verify-settled` or `seal`. Preserve its original read and retry path separately. Do not replay these messages on a fresh v2 group. The [two v1 tests](../tests/fleet/postgres/v1_disposition.py) require one unfinished evaluation, one remaining evaluator hold, zero realization holds and no archive. Compare the [fresh v2 controls](../tests/fleet/postgres/parallel_journal.py): a missing job can settle without becoming a successful build.

## Handover inputs

From the repository root use Bash. Set `$old` and `$new` to absolute paths of two separate private directories owned by the operator (0700, files 0600). Use only trusted backups and independently verified database routes. Keep secrets and archive files **outside** this checkout. Do not use `path:.` on a working tree with local secrets.

- In each directory supply `observer.conf`, a libpq service file with seven sections named `source_a`, `source_b`, `ledger_a`, `ledger_b`, `journal_a`, `journal_b`, `managed`. Each must point to the corresponding database of that group, with explicit `host`, `port`, `dbname`, `user=hydra_observer`, appropriate authentication and verified TLS on TCP. Use absolute paths. The tool does not inherit PG environment variables or the default password file.
- The database owners (`fleet grants` for fresh grouped EC2) or an authorized DBA must have installed the [seven-database observer and audits](ec2.md#release-audit) on both sides, including the predecessor retirement view and delivery format 7. The old group additionally needs [grant-history.sql](../modules/history/grant-history.sql) on both source databases and `managed`. This adds only observer views: hashes of trigger IDs, winning paths and retained facts, plus the scope, request flag, invocation and epoch. Never run provisioning or attempt to create missing history. The observer cannot cure a failed drain.
- **Grouped EC2 operator:** supply the original `completed.json` and latest `progress.json` after a final [checkpoint](ec2.md#progress-floor). Use `verify-settled` on the original compatible installation. The handover tool neither creates nor advances a static checkpoint. These are not the fixed `demo/hello` deployments.
- **EKS:** supply the exact `fleet-receipts.json`, `fleet-roster.started` and `fleet-roster.complete` bytes from the [witnessed installation](../examples/eks-fleet/installation.sh). Do not mix those files with static checkpoints. Independently check the original installer, worker identities and backup completeness first. No adoption of a pre-witness roster. EKS does not retain the static progress file: use `checkpoint-eks` **once against an independently verified frozen backup** of each EKS group. Keep the resulting `eks-floor.json` off-host; use the corresponding observer file for the actual frozen group at seal time. A checkpoint taken after losing data cannot detect that loss. Never regenerate a missing floor from the database under examination.

Run `checkpoint-eks` only on the side or sides using EKS. It checks the proposed floor **before** create-only publication, including complete delivery. An accepted trigger may have no ledger row yet, so zero balances alone do not suffice. If this check refuses an incomplete drain and no floor was published, finish the original work, freeze and independently back up again, then retry. If a floor already exists or publication was uncertain, preserve it and investigate; do not delete and regenerate it.

```sh
# EKS inputs only. Run from this checkout; use private paths outside the repo.
history_tool() { nix run --offline --no-write-lock-file .#upgrade-history -- "$@"; }
history_tool checkpoint-eks "$old" registration-v1 || exit 1
history_tool checkpoint-eks "$new" registration-v2 || exit 1
```

## Seal and verify before opening traffic

Set `$private` to a **separate** private archive directory (0700). Use `umask 077`. `$port` is a local loopback port already pinned to the original v1 gateway. The tool sends only exact historical GETs, without redirects. It cannot establish endpoint ownership, quiesce traffic, or supply a consistent distributed snapshot. Hold both fences across both commands.

```sh
history_tool() { nix run --offline --no-write-lock-file .#upgrade-history -- "$@"; }
archive="$private/handover.json"
digest=$(history_tool seal "$archive" "$old" "$new" "$port") || exit 1
# Keep this digest independently of the archive, in authenticated operator state.
wire=$(history_tool verify "$archive" "$digest" "$old" "$new" "$port") || exit 1
```

`seal` checks the two stream bindings, disjoint identities, unchanged roster and exact progress, empty target, zero accounting obligations, successful settlement and archived results. It matches each old `demo/a` and `demo/b` registration to an exact `(epoch, runId)` GET and compares both derivation and output to the winning native result. It rechecks the histories before atomically publishing a **create-only** file. An error produces no authorization to switch traffic. If publication was interrupted, retain the file and reconcile the recorded digest independently. Never replace an uncertain archive. Treat the file as sensitive: it includes historical API responses. The SHA-256 digest detects changes; it is not a signature.

`verify` repeats these preconditions, including the archived GETs. It prints the target's `wireHistory`, not a URL. Match that identity against the independently pinned target before enabling writers. Only after verification and the independent backups, while external traffic remains fenced, resume the grouped EC2 activation sequence or repeat the same EKS install **without** `--stop-after-roster`. Check the live identity and routing policy again before allowing traffic. Once activation or v2 work changes the floor, `verify` is expected to refuse; keep using `read` and `route` against the retained archive and independently stored digest.

## Route retries and new work

```sh
# The -- is essential: an opaque original ID can itself be e.g. --help.
history_tool route "$archive" "$digest" a -- "$original_trigger" true
history_tool read "$archive" "$digest" a "$old_epoch" "$old_run_id"
# Only for a genuinely new request. Persist nonce and force before sending.
history_tool route "$archive" "$digest" a -- "v2-$wire-$nonce" false
```

- **Old token:** return the archived v1 receipt and epoch. Never POST to either gateway. Serve its run with `read` by lane, epoch and run ID, not `.latest`. A changed `force`, wrong handle, unknown unqualified ID, wrong target prefix or damaged archive fails closed. Only ordinary Boolean triggers are supported, not linked restarts.
- **New work:** reserve the namespace `v2-<64 lowercase wire hex digits>-<1–32 letters, digits, underscores or hyphens>` exclusively for new producers. Never prefix a delayed old message. A v2 route returns the exact relative path, body and required `wireHistory`. Forward that body only to the matching new gateway; on lost acknowledgement replay it unchanged. Record the new epoch before reading by run ID. Unknown old messages and DLQs require reconciliation on the original stream.
- **EC2 enforcement:** the [grouped ingress and Lambda](ec2.md#opening-ingress) reject unqualified and wrong-history writes. They do not carry a copy of the archive. Route old retries and legacy queues separately, **before** sending anything to the new deployment.
- **EKS enforcement is external.** The [EKS proxy](../examples/eks-fleet/manifests.nix) forwards TCP without validating history. Neither the ALB nor `--stop-after-roster` supplies an archive router. Keep writers fenced until all paths, including direct gateway access, enforce the decision above. The [EKS smoke command](../examples/eks-fleet/smoke.py) creates unqualified IDs; do not use it as a handover canary. Use a persisted qualified request through the enforcing route. Verify the [OpenTofu workspace and operator state](../examples/eks-fleet/README.md#provision-and-install) independently for each installation.
- **Integration boundary:** the command returns a routing decision. It does not deploy an ingress, edit Lambda, forward a request or intercept direct callers. A real switch must enforce this rule on **all** paths, including replay and rollback. Keep original databases, gateway configuration, signed cache and archive isolated. Before any new writes, abort by keeping the new group closed. After any uncertain or accepted v2 write, preserve both histories and reconcile both before changing routes. Never roll a writer back over newer work.

## Reproduce the local check

```sh
nix build --offline --builders '' --max-jobs 1 --cores 1 --no-link -L \
  .#checks.x86_64-linux.{history-upgrade,history-upgrade-shared,legacy-unmatched,legacy-conflict,parallel-unmatched,parallel-conflict}
```

`history-upgrade` retains the paired routing control. `history-upgrade-shared` starts with the same paired v1 archive but provisions shared routing on the independent v2 installation. It requires invocation `1001` of `demo/b` to appear beside `1` in the new primary, with no attempt on the recovery journal. Neither test modifies a live installation's routing.

The [driver](../tests/fleet/postgres/history.py) uses two real PostgreSQL 18 installations, pinned clients and synthetic [producer and worker results](../tests/fleet/History.lean). Require distinct epochs and outputs for reused numbers, preserved v1 rows and no forwarding of old retries. Drop both new acknowledgements and replay: six v2 POSTs must produce two registrations. Refuse zero-balance undelivered registrations **before** publishing an EKS floor. Also refuse stale or altered evidence, nonempty targets, changed force, unknown old IDs, the wrong prefix and foreign epochs. EKS uses file witnesses here, not a cluster. Test real builds and signed recovery [separately](testing.md#fleet-drills).
