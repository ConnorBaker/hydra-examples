# Grouped fleet lifecycle

**Candidate runbook, not deployment approval.** For all [nine recipes](../README.md#choose-a-recipe), repair the original installation on its original release or build an independent fleet for **new work only**. [No mixed revisions, in-place upgrades, migration or rebinding](support.md).

## Offline change review

For a **custom site**, keep the approved recipe inputs as `baseline` at installation. Compare them with a proposal **before applying a plan, installing software or delivering credentials**; never reconstruct the baseline from live state or the new checkout. Older installations and stock samples without these identities stay on their original procedures.

```nix
{ recipes, baseline, site, evidence }:
recipes.lib.reviewChange {
  inherit baseline;
  proposal = {
    inherit (site) identity;
    provider = "aws";
    profile = "kubernetes";
    inherit (evidence) release lock infrastructure credentialGenerations trustGenerations;
    roles = { inherit (evidence) control worker; };
  };
}
```

Both records require exactly the fields shown. Use the **entire** `site.identity` from the corresponding clean, pinned evaluation or its retained JSON value. This includes `schema = 1`, `recipesRevision` and `hydraRevision` (40 lowercase hex digits each) and `workload` version 1. The [same policy as the site factory](../modules/hydra/policy.nix) checks the [consumer constraints](consumer.md#define-the-workload), including ordered selection, distinct job labels, positive integer CPU limits, `PROJECT-LABEL` names, lane-specific `site-a.nix` and `site-b.nix` store paths and the `hydra-fleet-jobs` root. A saved path is not a deployment input or a backup of the bytes.

Use [support matrix](support.md#what-these-recipes-support) profile names and providers `aws`, `azure`, `gcp`. Each evidence reference is a nonzero `sha256:` digest (64 lowercase hex digits). First authenticate the referenced records independently and recompute the digests over their exact bytes. Use only references safe to disclose, never credentials, hashes of secrets, plans, state or operator files.

| Evidence | Required binding |
| --- | --- |
| `release`, `lock` | Verified [release manifest](releases.md#before-publication) and Recipes `flake.lock`, respectively. Cross-check revisions, builds, provenance and scope. |
| `roles` | Distinct digests keyed by **exact** role. Kubernetes: published `control`, `worker` images and, on Azure/Google only, `cache`. VMs: approved per-role build inventories for `control`, `evaluator`, `worker` and either `database` (`self-managed`) or `supervisor` (`managed-vm`). Include every host generation and closure. |
| `infrastructure` | Approved **immutable** nonsecret site inputs and permitted commissioning/withdrawal plan, including consumer sources and lock, provider and placement, backend reference, topology, capacities, routes, access policy, image locations, chart and any add-ons. |
| `credentialGenerations`, `trustGenerations` | Distinct nonsecret inventories: credential generation IDs by role, and public trust pins by purpose and owner (including each staging key and the artifact key). Verify distinct key **names and bytes**, not just different inventory digests. Never hash key material or passwords to make generation IDs. |

**Staged activation is not a software change.** Fix the approved commissioning and withdrawal actions in `infrastructure`, not the current on/off switches or the history that only exists after setup. Seal generated pins at their original creation boundary. For [AWS VM ingress](ec2.md#opening-ingress) or [native activation](tofu-cloud.md), check that the only plan delta is the approved phase. Pass `activation = { retained = original; requested = proposed; };` alongside `baseline` and `proposal`. Each side needs exactly:

- `history`: the 64 lowercase hex digits of the independently sealed `wireHistory`.
- `route`: a `sha256:` digest of the exact approved private destination, project, physical lane routes, sender and receiver identities, history enforcement and access policy.

Compare the request with the actual plan. With `activation` the checker requires matching evidence, **no** changed recipe inputs and the checker’s exact Recipes revision, lock digest and locked Hydra revision. Use the original clean, pinned Recipes input, never a dirty checkout. A history or route match cannot carry an upgrade or new key into service. Without `activation` there is **no commissioning check**. For withdrawal retain the original evidence and check only documented disabling actions.

The [pure comparison](../modules/hydra/maintenance.nix) rejects incomplete records. It returns `changed` (sorted top-level field names only) and a `classification`:

- `unchanged-recipe-inputs`: these inputs match, nothing more.
- `fresh-fleet-required`: **no in-place change**, even for a downgrade or a single changed digest. For an intended change, review [side-by-side installation](#maintenance-window-upgrade-and-rollback-boundary) for **new work only**.

**Neither result authorizes operations.** The comparison cannot authenticate either input, validate inventory contents, establish source validity or check live state, freshness or quiescence. Two matching foreign records can compare equal. Verify the exact consumer and Recipes commits and locks, Hydra pin and release scope independently. Missing evidence, malformed data, unexplained drift or a role swap means stop and investigate. Never use a match to replay, restore, migrate or roll back.

### Rehearse with the catalog

From the clean [consumer checkout](consumer.md#local-preflight) with preloaded locked inputs, evaluate the real identity with **synthetic** evidence. No installer, provider or credentials. The copy here tests JSON round-tripping, not independent retention.

```bash
nix eval --offline --no-update-lock-file --impure --json --expr '
  let
    catalog = builtins.getFlake ("git+file://" + toString ./.);
    recipes = catalog.inputs.recipes;
    digest = s: "sha256:${builtins.hashString "sha256" s}";
    row = {
      inherit (catalog.lib) identity;
      provider = "aws"; profile = "kubernetes";
      lock = digest (builtins.readFile (recipes.outPath + "/flake.lock"));
      release = digest "release"; infrastructure = digest "site";
      roles = { control = digest "control"; worker = digest "worker"; };
      credentialGenerations = digest "logins"; trustGenerations = digest "pins";
    };
    review = proposal: activation: recipes.lib.reviewChange {
      baseline = builtins.fromJSON (builtins.toJSON row);
      inherit proposal activation;
    };
    phase = { history = builtins.hashString "sha256" "fleet"; route = digest "route"; };
    activation = { retained = phase; requested = phase; };
    rotated = row // { trustGenerations = digest "other pins"; };
    stale = recipes.inputs.nixpkgs.lib.recursiveUpdate row { identity.workload.jobs.a.label = "other"; };
  in {
    same = review row activation;
    change = review rotated null;
    activateChange = (builtins.tryEval (review rotated activation)).success;
    staleName = (builtins.tryEval (review stale null)).success;
  }'
```

Require `same` unchanged, `change` fresh with only `trustGenerations` listed, and **both** flags false. The stale label conflicts with `catalog-manual`. The [contract checks](../tests/maintenance.nix) also exercise the nine role sets, lane paths, CPU and selection, swapped roles and conflicting history or route. None tests live rotation.

## Before a change

1. **Authorize.** Name one operator. Agree with service, DBA and security owners on the installation, window, abort criteria, recovery objectives, retention and budget. Verify account and backend. Approve live drills, cutover and destruction separately.
2. **Fence first.** Block submissions, retries, redrive and competing administration, including internal paths. DNS isn't a fence. Stop consumers; reconcile in-flight messages and dead letters. Drain accepted work, resolve pending power changes and quiesce writers, starts, publishers and supervisors. Verify producer quiescence independently. **On loss or compromise isolate immediately.**
3. **Back up independently.** Preserve exact operator files, original owners, actors, admissions, intents, receipts and progress witnesses at each boundary. Save [all seven databases](architecture.md#where-the-state-lives), roles and grants at a consistent quiescent point. Retain staging inputs, versioned artifacts, commit, lock, role builds, image provenance, infrastructure inputs and state, routes, ordered authorities, keys and the records below. Encrypt off-site under separate control. Keep secrets out of audit records, Git, Nix, plans and logs.

## Repair and capacity matrix

| Profile | Preserve and verify | Same-release repair | Installed capacity |
| --- | --- | --- | --- |
| **self-managed** (`nixos-ha`) | VM owner, inventory, image, instance, disk and SSH pins; preparation, completion, roster, [progress floor](ec2.md#progress-floor) and admissions. Patroni/etcd state, PKI, base backup and WAL. | Verify [one primary and caught-up synchronous standby](ec2.md#grouped-patroni-routing). Never force promotion. Service host replacement requires completed installation, separate approval and unchanged owner, provider, trust and history. | Always-on slots. Choose [VM counts](ec2.md#choose-the-layout) before provisioning. Larger machines don't add slots or evaluation units. |
| **managed-vm** (`managed-ec2` / `managed`) | Same application VM records, managed DB backup chain, capacity journal, both supervisors' version/digest witnesses and queue receipts. | Preserve all capacity bindings, including controller pins. For supervisor loss only, [reseed from a verified replica](ec2.md#decisions-and-recovery) after settlement with supervisors stopped. Never reset tracking. | Elected stop/start of original workers. Verify new boot and invocation, gate and directory on return. No disk substitution. |
| **kubernetes** (EKS / AKS / GKE) | Managed DB backups, cluster, namespace UID, exact v2 file, bootstrap and roster intents, images, writer Pod UIDs and completions, Helm history, immutable Secrets, [reader UID](cloud-reader.md) and worker **Deployment** UIDs. | [Completed reinstall](../examples/eks-fleet/README.md#staged-bootstrap): original namespace, witnesses, digests, keys and staging. Scaler repair needs [original workers and checkpoint](../examples/eks-fleet/README.md#receipts-and-worker-checkpoints). No adoption or Helm rollback. | Hydra activates slots; node autoscalers supply hosts. Only configured HPAs scale services. No manual worker scaling, evaluator scale-in or forced drain. Check [EKS](../examples/eks-fleet/README.md#service-capacity) or [AKS/GKE](cloud-scaling.md) headroom. |

**Restore drill:** Restore in isolation without application, queue, power or publication access. Record backup IDs, restore point and elapsed time. Compare lineage, TLS writer, effective grants, all seven restricted observer reports and object versions and bytes against the retained cut. Match both lane receipts, common history, ordered journal authorities, roster and exact winning references. Verify the newest independent progress and capacity witnesses **before** advancing anything; a stale cut or missing witness blocks restart. Seven reads are not atomic; matching files cannot detect joint rollback. A clone is not a replacement writer.

**Service recovery:** Never bootstrap over a restore or refresh pins from live state. Repair can start writers: exclude former writers, recheck the TLS writer and reconcile outstanding effects first. For both VM profiles boot matching generations before [controller, service or full reinstall](ec2.md#backups-and-restore). None admits replacement workers. Keep submissions fenced even if controllers must return to finish work.

**Expansion:** Different slots, pools, routing, limits or profile require [side-by-side replacement](#maintenance-window-upgrade-and-rollback-boundary). Reject conflicting plans **before apply**; installer refusal cannot undo host replacement.

## Lost replies and suspect actors

- **Unknown effect:** stop writes. Use [exact lookup](architecture.md#follow-one-request) with original history, lane, trigger and `force`; compare epoch and run ID. Never rerun a burst. Compare queue and installer receipts. Reconcile pending power intents against provider records, gate and live actor; never retry on timeout. Continue only a proven [VM](ec2.md#action-order-and-retry-rules) or [Pod](../examples/eks-fleet/README.md#staged-bootstrap) installation prefix as documented. Never replay uncertain writes or synthesize evidence.
- **Lost worker:** retain the charge. Require independent termination proof for the exact assignment, claimant and actor (systemd invocation or Pod UID, not Deployment UID). A timeout, stopped VM or missing Pod is insufficient. [EC2](ec2.md#termination-evidence) and [Azure/GCE](cloud-identities.md#read-only-loss-preflight) preflights need positive admission evidence captured **before dispatch**, not guaranteed by automatic readmission. [Inspection](../examples/eks-fleet/README.md#inspect-an-assignment) doesn't retire grants. Evaluators need separate [producer and release evidence](architecture.md#evaluation-recovery-and-release).
- **Compromise:** isolate affected components from a clean control point. Revoke exposed access and sessions; preserve logs and object versions. Check control and DB state against independent records. For worker or signer exposure quarantine outputs since last known good and notify consumers; a suspect signature cannot clear them. Without verified continuity stay fenced; use fresh trust on a separate fleet.

## Security maintenance and key changes

Track advisories, certificate expiry and support deadlines for OS, cluster, DB, images and dependencies. Schedule early; [AKS](../examples/azure/fleet/kube.md) requires operator patch planning and [GKE](../examples/gcp/fleet/kube.md) can evict despite disruption budgets. If a patch changes pinned software or requires a blocked drain, plan replacement, not a rolling update.

- Only for separately managed access **outside** the immutable bindings, follow the platform procedure, e.g. [Azure DBA rotation](../examples/azure/fleet/db.md#before-provisioning-flexible-server) or [private TLS renewal](cloud-ingress.md). Record the authorized version change. Verify the new login and effective grants or the new certificate on each endpoint, revoke superseded access and sessions and confirm denial. Withdraw temporary bootstrap access even on failure.
- Restore only trusted **original** credentials and keys. Bound credential, staging trust or artifact signing key changes require a fresh fleet with distinct secrets. Pin public keys independently per history; retire old publication access after drain but retain uncompromised verification keys. Never re-sign history or overwrite conflicting objects. Keep control, worker, each journal, observer, capacity and receiver logins separate. For a planned rotation rehearse old signed reads under the old public key, then require new signed reads under the new pin, denial of retired access and no cross-trust. Keep separate cold readers; never add both sets of keys to make verification pass.

## Before opening or reopening

**Before runtime activation on a new fleet**, preserve fresh setup and roster evidence independently. On VMs verify the [unused checkpoint](ec2.md#registration-and-canary) before first start. On Kubernetes use [the fresh `--stop-after-roster` pause](../examples/eks-fleet/README.md#staged-bootstrap) for a witnessed boundary before runtime activation. This pause **writes**; it is not a preflight or a restore tool. Compare original namespace, writer UIDs, exact receipts, unused history, release and key bindings before continuing. Keep all but the approved canary path closed.

**Before traffic**, check identities, placement, admissions, private routes and denial of unauthorized access. On a fresh fleet require both canaries and exact replay checks on confirmed triggers. Audit every intent for matching handle, selection, winning assignment, delivery and release ([VM](ec2.md#release-audit), [cluster](../examples/eks-fleet/README.md#verify-settlement)). Verify both signed outputs on cold readers with restricted DB and read-only cache access, never the signer. Match original trigger, exact winner, path, NAR hash and size and closure digest ([EC2](../examples/ec2-receiver/README.md), [Azure/GCE](cloud-recovery.md), [clusters](../examples/eks-fleet/README.md#cold-recovery)). Require [VM wrong-key rejection](../examples/ec2-receiver/README.md#evidence-checks) both cold and after retention. After repair use the original successful triggers for read-only recovery, not a new burst. Any gap blocks opening.

## Maintenance-window upgrade and rollback boundary

1. Budget for both fleets. Fence, audit and back up the old fleet. Follow [EC2](ec2.md), [EKS](../examples/eks-fleet/README.md) or [Azure/Google](cloud-fleet.md) fresh installation on a separately qualified release. Use distinct private endpoints, identities, operator directory, backend, infrastructure, empty databases, journals, cache and queues. No shared writers or imported state. Retain the old change review. Review the new installation against **its own** approved baseline and commissioning evidence with its own pinned checker.
2. After [verification](#before-opening-or-reopening) and approval route **only new intents** to the new history. Keep filtered private ingress; enforce caller and history policy externally on Kubernetes. Verify stale callers can't reach either submission path; DNS and private TLS alone don't enforce this. Enable only the new delivery path. Retain operator-only lookup and signed reads on the old release with submissions fenced. Never redirect old retries or queues.
3. **Before effects:** discard an unapplied proposal. Resume unchanged service only after checks and approval. **After any actual or possible persistent effect** (including setup, power requests, publication or registration), refuse rollback. Fence and reconcile there. Withdrawing access does not undo writes. No rewind, downgrade, traffic reversal or cross-history replay.

## Retirement and evidence

Repeat fencing, settlement, signed recovery and backup checks. Unresolved work, disputed evidence or required historical reads block teardown. Follow [EC2 retirement](ec2.md#retiring-a-grouped-deployment) or [EKS teardown](../examples/eks-fleet/README.md#teardown). On Azure and Google withdraw [delivery](cloud-delivery.md#retry-and-stop) and [private DNS and ingress](cloud-ingress.md#verify-publish-withdraw) before fleet removal. Approve each exact destruction plan in its original state. Check snapshots and deletion protections, including [Cloud SQL](../examples/gcp/fleet/db.md). Account for retained [Azure](../examples/azure/fleet/vm.md) and [GCE](../examples/gcp/fleet/vm.md) disks, object versions, registries, access revocations, retention owner and residual charges. Retire networks last.

Rehearse per provider and profile on approved disposable fleets. Record recovery time, recoverable point, costs, evidence and failures privately, including refusal on stale progress, wrong identity and ambiguous writes. Templates and [local checks](testing.md) do not certify live recovery. Sites own custody, fencing and provider evidence. Migration, mixed revisions, roster changes and authority transfer need a published [Hydra protocol and regressions](upstream.md), not a recipe workaround.
