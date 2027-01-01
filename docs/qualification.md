# Release qualification

**Candidate only.** This checklist is not evidence or deployment approval. Each [sample](../README.md#choose-a-recipe) requires the common gates, its guests and its own **live** provider drills. Claim all nine only with nine passes on the same candidate. Qualify optional routes, delivery modes and custom workloads separately.

| Profile · required [x86_64 KVM guests](testing.md#grouped-aws-guest-checks) | AWS | Azure | Google Cloud |
| --- | --- | --- | --- |
| `self-managed` · `systemd-fleet` + `grouped-patroni` | [EC2 HA](../examples/nixos-ha/README.md) | [Azure VMs](../examples/azure/fleet/nixos-ha.tfvars.json) | [Compute Engine](../examples/gcp/fleet/nixos-ha.tfvars.json) |
| `managed-vm` · `systemd-fleet` | [RDS + SQS/Lambda](../examples/managed-ec2/README.md) | [Flexible Server + Service Bus](../examples/azure/fleet/managed.tfvars.json) | [Cloud SQL + Pub/Sub](../examples/gcp/fleet/managed.tfvars.json) |
| `kubernetes` · `eks-fleet-k3s` | [EKS + RDS](../examples/eks-fleet/README.md) | [AKS + Flexible Server](../examples/azure/fleet/kubernetes.tfvars.json) | [GKE Standard + Cloud SQL](../examples/gcp/fleet/kubernetes.tfvars.json) |

## First reference trial

Start with a [pinned catalog](consumer.md) on a fresh `managed-vm` site, then a separate `kubernetes` site. Verify the [private site manifest](releases.md#private-site-manifest), native plans, [local build and catalog guest](testing.md#catalog-qualification) and matching profile guests first. Record the inputs, expected `.drv` and output paths and independently expected bytes on the **target** system. Do not reuse evaluation or output paths from a different architecture. A native [ARM catalog drill](testing.md#native-catalog-guests) can exercise the same service code, but cannot replace the required x86_64 runs. Qualify the other cells separately; neither the stock demo nor a second profile inherits the result.

| Stage | What a pass establishes | What it leaves open |
| --- | --- | --- |
| Independent flake and OpenTofu caller | Locked inputs, site policy, evaluated package and infrastructure bindings | Realized image contents, live provider grants |
| Local Nix and Iets | Exact selection, signing and fresh-store recovery using local keys | Execution authority, native cloud storage |
| PostgreSQL and gateway | Durable handles, replay, journal delivery and independent progress | Pending work is **not** a successful build or release |
| Catalog systemd guest | Actual SSH installation, managed execution, original actor, publication and receiver | Provider IAM, managed failover and costs |
| Hosted profile | Only the exact live configuration and lifecycle drills that passed | Other providers, profiles and upgrades |

## Before live work

- Verify the candidate manifest signature and artifact digests. Run [local, mocked, native and locked Hydra checks](testing.md) and applicable guests. Record derivations, peak resources and whether built, reused or substituted. None establishes live IAM or failover.
- Follow [EC2](ec2.md), [EKS](../examples/eks-fleet/README.md) or [Azure/Google](cloud-fleet.md) on a disposable private site with independent fresh `registration-v2` state. Require operator, DBA and budget approval of exact plans. Separately authorize activation, destructive drills, restore, cutover and teardown. Fence clients, retries and consumers except the approved test path. Revoke temporary bootstrap access even on failure.
- Set numeric limits for recovery time, backlog, return to idle and spend. Price peak quantities × regional rates × duration including surge, replicas, supervisors, receiver, stopped disks, managed services, networking, logs and retained storage. Check quotas and [connection headroom](architecture.md#where-the-state-lives) on failover. Assign alert threshold, stop time and cleanup owner. On breach or uncertainty, fence and escalate; never auto-destroy.

## Live acceptance

1. **Non-destructive checks.** Compare resources, zones, private routes, TLS writer, split logins and effective grants with independent records. Before dispatch verify VM pins and admissions or cluster images, release ownership and worker checkpoints. Missing or altered witnesses must block work.
2. **Controlled writes.** Require denial of worker journal access, observer writes, reader uploads and cluster node-identity fallback. Record intents before VM canary or cluster smoke with cold recovery on both lanes. Require one registration per intent, exact lookup (200), documented identical retry (202, replayed, same epoch/run) and changed-force conflict without extra work. Never reissue setup, a burst or an uncertain write; reconcile against originals.
3. **Pass criteria after canary and every drill.** Require successful evaluation, one build per lane matching the retained ordered selection and exact expected derivation and output names (`ci.job/out` only for stock; `release.artifact/out` and `catalog-manual` / `catalog-index` in the [consumer](consumer.md)), distinct realization requests, exact winner and actor. Independently recover both signed outputs cold; match path, NAR hash/size and closure digest. Use [EC2](../examples/ec2-receiver/README.md#evidence-checks) or [Azure/Google](cloud-recovery.md) wrong-key controls on VMs, [restricted reader](cloud-reader.md) on clusters. Under fence reconcile every intent across seven databases: complete delivery, zero `unfinished`, `held` and `unpaired` balances, no progress regression. Follow the [VM](ec2.md#release-audit) or [cluster](../examples/eks-fleet/README.md#verify-settlement) audit.

## Destructive drills and retirement

Verify independent backups first. Record accepted work on both lanes. Inject one approved loss at a time. Measure recovery and verify old results and separately authorized new work. Require no lost commits or duplicate launches per grant. A timeout or missing Pod never proves termination; retain charges absent independent evidence for the exact actor.

| Profile | Required live observation |
| --- | --- |
| `self-managed` | Lose a controller; verify peer lookup. Exercise [Patroni promotion](ec2.md#grouped-patroni-routing): one TLS writer, named synchronous standby caught up, unchanged journals, former primary rejoins as replica. Workers stay on. |
| `managed-vm` | Promote managed DB; recheck writer. Lose elected [supervisor](ec2.md#managed-capacity); require takeover without duplicate power writes, cold start with fresh boot/invocation, safe return to warm floor. |
| `kubernetes` | Promote managed DB; recheck writer. Exercise coordinator, builder and service-zone loss separately. Check survivor capacity, [HPA and release continuity](testing.md#cluster-verification), stable Deployment UIDs, fresh Pod actors and scale from zero back to idle within pool caps. Never bypass disruption budgets. |

- **Provider paths.** Verify private publication, credential renewal and cold reads after publisher loss on S3, [Blob](../examples/azure/fleet/store.md) or [Cloud Storage](../examples/gcp/fleet/store.md); include [upload conflicts](cloud-fleet.md#prepare-the-signed-cache) on Azure/Google. Only then test approved private ingress where configured. Require both lanes ready and denial of untrusted TLS, unauthorized callers, unsupported paths and foreign histories (enforce externally on Kubernetes).
- **Managed VM delivery.** Drill [SQS](../examples/managed-ec2/README.md#check-queue-delivery) or [polling delivery](cloud-delivery.md): mixed batch, lost reply, quarantine and authorized dead-letter recovery. Confirm durable delivery before HTTP retry; reconcile both backlogs.
- **Lifecycle.** Rehearse [backup, isolated restore, upgrade, rollback limits and credential/key rotation](lifecycle.md). Match restored history to original witnesses. Verify old signed outputs, denial of retired access and acceptance under new trust. For unsupported transitions require refusal before mutation, not conversion.
- **Teardown.** Fence, drain, repeat acceptance and archive before reviewing destruction in the original states. Revoke access. Reconcile provider inventory and actual bills against estimates including add-ons, snapshots and object versions. Require zero unexplained resources or costs; document owner, expiry and rate for each retention exception.

## Restore freshness control

On a separately approved, isolated fixture, preserve two consistent backups of the **same** fleet: one before the test pair and one after both registrations and their selected children. Keep all seven databases together. Retain the newer authenticated [progress floor](ec2.md#progress-floor) independently of **both** backups. Restore one at a time in a fenced environment with no production routes, automation or publishing rights. Never start an old writer alongside the original.

1. Compare the older restore using the restricted observer. Check that the original installation and both roster scopes still match; otherwise the test did not isolate freshness. The newer progress witness must **reject** the older restore. Keep the original witness byte-for-byte; never regenerate it from this copy.
2. Repeat with the matching restore, rechecking both journal authorities, all retained facts, directory revisions and the original handles via exact lookup. A changed `force` lookup must conflict, not register new work. If dispatch was withheld, require two selected pending requests and refusal of settlement. Don't mistake zero worker charges for successful delivery.
3. Separately verify the fully settled backup, retained objects, access restrictions and cold recovery per the [lifecycle runbook](lifecycle.md). An observer match does not establish physical quiescence, backup completeness or authority to resume. Retain independent recovery times and point-in-time evidence for each provider.

## Private review record

Keep one signed off-host report per cell. No credentials, plans, state, raw logs or key material. Reference separately protected originals by authenticated digest.

- **Header:** trial ID, provider/profile, account reference, region/zones, UTC window, operators and approvals; manifest digest, recipes commit, lock digest, Hydra revision, tool/provider versions, nonsecret configuration and image/closure/chart digests.
- **Per gate:** expected limit, measured result and timing, pass/fail/not run, reason and evidence references. Bind to original owner, histories, roster, intents, admissions, VM/disk/invocation or namespace/writer/Deployment/Pod UIDs, actor, progress witnesses and recovery receipts. Include billing reconciliation and independent reviewer decision. Never reconstruct originals from live names.

Failed, unrun, stale or over-limit gates block promotion. [Automatic readmission](ec2.md#termination-evidence) may lack full actor evidence; [loss checks](cloud-identities.md#read-only-loss-preflight) don't authorize replacement. Respect the [support boundary](support.md).
