# Support and compatibility

**Hydra Recipes is unreleased. All nine deployments are candidates, not supported for production. Do not deploy this checkout.** Observe the [launch-pool version boundary](upstream.md#known-compatibility-constraint-at-this-pin). See the [release policy and license](releases.md), [changelog](../CHANGELOG.md) and [private security reporting policy](../SECURITY.md).

## What these recipes support

The [nine grouped recipes](../README.md#choose-a-recipe) target **new grouped `registration-v2` installations** with two jobsets, PostgreSQL and signed output recovery. These names describe the operating models. Keep the profile values in the linked sample inputs. Omitted options need not default to the sample settings.

| Profile | Operating model | AWS | Azure | Google Cloud |
| --- | --- | --- | --- | --- |
| `self-managed` | NixOS VMs, Patroni/etcd, always-on workers | [EC2](../examples/nixos-ha/example.tfvars.json) | [Azure VMs](../examples/azure/fleet/nixos-ha.tfvars.json) | [Compute Engine](../examples/gcp/fleet/nixos-ha.tfvars.json) |
| `managed-vm` | Managed PostgreSQL, elected VM capacity supervisors, gated queue delivery | [RDS](../examples/managed-ec2/example.tfvars.json) | [Flexible Server](../examples/azure/fleet/managed.tfvars.json) | [Cloud SQL](../examples/gcp/fleet/managed.tfvars.json) |
| `kubernetes` | Managed PostgreSQL, service and builder Pods | [EKS](../examples/eks-fleet/example.tfvars.json) | [AKS](../examples/azure/fleet/kubernetes.tfvars.json) | [GKE Standard](../examples/gcp/fleet/kubernetes.tfvars.json) |

The independent receiver, network, DNS and delivery roots are add-ons, not additional Hydra installations. Status applies to the **exact Recipes version, lock, provider, profile and documented configuration**. No other version, provider, variant or add-on inherits a result.

| Status | Meaning |
| --- | --- |
| Candidate | For evaluation and qualification only. No deployment or maintenance commitment. |
| Supported | Explicitly approved in a release after [qualification](qualification.md). Maintainers accept defect reports and review fixes within the listed scope. |
| Deprecated | No new installations. The deprecation notice specifies remaining maintenance, alternatives and when support ends. |
| Retired | No maintenance or qualification. Archived material is for existing operators only. |

Support is for the recipes, not operation of your fleet. There is no service-level agreement (SLA), response deadline, uptime guarantee or automatic backport.

## Operator responsibilities

The [flake](../flake.nix) and [lock](../flake.lock) pin [public Hydra](https://github.com/ConnorBaker/hydra/tree/56441ee330387873ec0cc9cd9ee85a71bd30229d) directly. Start with [local checks](testing.md). Use the same locked Hydra services for hosts, images and tests. Never mix binaries from different trials or substitute a neighboring checkout, override, patch or unpublished build.

- **Plan a fresh site.** Obtain separate authorization for live operations, costs and drills. Verify provider identity, quotas, placement, network policy and backups. Start with distinct infrastructure and state, empty application databases, new journal identities, new storage and an empty operator directory. Do not reuse state across profiles or providers. Set routing, worker slots, history bindings and access policy before installation.
- **Control access.** Use filtered private routes and trusted clients only. Public submission and untrusted multi-tenant builds are out of scope. Server TLS and source filters do not authenticate a submitter. Keep ingress, retries and queue consumption fenced through verification. Do not bypass route or history checks.
- **Split credentials.** Revoke temporary bootstrap access even on failure. Keep control, worker, per-journal, observer and reader logins separate. Verify effective provider grants, not just role names. Distinguish input staging keys from output signing keys. Never pool logins on application hosts or put private keys or passwords in Git, Nix inputs, command lines or logs.
- **Keep independent evidence.** Retain encrypted off-host backups of the exact release or commit, lock, deployment inputs, original intents, receipts and latest progress witnesses. Preserve and verify the original owner, actor and worker admission; VM and disk identities; role-specific image digests; and namespace, writer Pod and worker Deployment UIDs as applicable.
- **Gate traffic.** Validate [managed services and identities](cloud-fleet.md#release-gates) live. Verify worker admission, exact trigger lookup on both lanes, delivery, settlement and [independent signed recovery](architecture.md#what-counts-as-recovery) before opening traffic. Use a cold reader with read-only access and the pinned public key, never the signer. Monitor costs, health and outstanding work thereafter.

## Recovery boundaries

Changing the public interface does not grant permission to change persisted data. Follow the [lifecycle guidance](lifecycle.md) and the original platform runbook. Never replay an uncertain writer. Use only the documented retry path for an exact request against its original history.

- **Restart or restore** preserves the original installation. Match the software, configuration, journal identities, receipts, signing policy, inventory and independent progress witnesses. Recheck pending work and power operations before allowing writes. A connection loss is not proof that a write failed.
- **Kubernetes installation and submission** require the original version 2 installation file and bootstrap and roster witnesses. Never convert older evidence. This is distinct from the shared model’s version 1 record on VMs, and from the `registration-v2` stream. Read-only artifact recovery is not permission for new work.
- **Changing routing, roster identity or registration history** is not a restart. Do not rebind a saved receipt to the new configuration or use a fresh setup to repair missing evidence. Stop on a mismatch. There is no automatic adoption, conversion or two-binary upgrade guarantee.
- **Retirement** of a fleet needs separate authorization. Stop submissions, retries and redrive, account for outstanding work, verify delivery, settlement and signed recovery, and preserve backups and witnesses before reviewing teardown. Follow the [EC2](ec2.md#retiring-a-grouped-deployment), [EKS](../examples/eks-fleet/README.md) or [Azure and Google Cloud](cloud-fleet.md#release-gates) procedure for that installation. A fresh checkout must not be applied to an old infrastructure state.

**This is not an in-place transition from kubectl-managed service objects.** Keep older state directories on their original operator release. Do not synthesize missing image bindings, Pod UIDs, VM owner or roster seals from live state. Keep previous installations on their original revision, including the exact evaluator executable and checkpoint paths. Do not use Helm ownership adoption, change the evaluator selection or rewrite role or worker pins.

## If you already operate a fleet

Use the exact release and operator records that created it. The [last two-input tree](https://github.com/ConnorBaker/hydra-recipes/tree/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a) preserves the former procedures; it is not a replacement for your own version or records.

| Existing system | What to preserve |
| --- | --- |
| Introductory Azure and Google greetings | Retired. See the [last four small deployments](https://github.com/ConnorBaker/hydra-recipes/blob/8be9848ef05f165979675009f0f65220a46334cf/docs/portable.md) or [Hydra's upstream two-host example](https://github.com/ConnorBaker/hydra/tree/56441ee330387873ec0cc9cd9ee85a71bd30229d/examples/two-hosts). Do not apply a grouped plan to those states. |
| Fixed EC2 `demo/hello` | Its original execution host, variables, tools, credentials and state. See the archived [HA](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/examples/nixos-ha/README.md) and [managed](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/examples/managed-ec2/README.md) instructions. An absent or null grouped layout is not a request to create a new fleet. |
| Grouped `registration-v1` | The old clients, histories and retry routing. See the [archived drain, archive and handover procedure](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/docs/history-upgrade.md). Do not match by numeric run ID or replay a prior intent into a fresh installation. This procedure never imported fixed EC2. |
| Existing paired or shared `registration-v2` | Keep the original ordered physical authorities, routes, policy, databases and fleet. The sample's shared listener setting does not migrate paired histories. |

The [archived plan](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/PLAN.md) and [progress ledger](https://github.com/ConnorBaker/hydra-recipes/blob/c7cba24b64bffaaa7a0b16032aa4b074829c1d4a/WIP.md) record the earlier scope and evidence, not current invocations or a release sign-off. This decision retires development-version comparisons, fixed installation targets and scheduler source instrumentation from active recipes. It does not convert deferred or failing historical checks into passes. In particular, a retained strict H14 comparison receipt that checked only the candidate library on reuse is insufficient evidence for **both** binaries. This does not establish that the original run failed.

## Before adding an interface

Hydra owns the [grouped deployment model, roster writer, service roles, images and chart](architecture.md#what-the-platforms-share) as well as protocol decisions and native regressions. The recipes own provider infrastructure, site-specific settings, credential transport and independent platform evidence. If safety requires a new protocol guarantee, take the counterexample upstream and wait for a published interface. Check Hydra’s [phase and service mapping](https://github.com/ConnorBaker/hydra/blob/56441ee330387873ec0cc9cd9ee85a71bd30229d/deploy/grouped/observe.sh) against the published inspection contract at each pin change. Do not query private Hydra tables from deployment code. Use existing Hydra commands and ecosystem tools first. For a new controller, renderer, private schema dependency or compatibility path, record the existing alternative, the missing behavior, its owner, a counterexample and when to remove it. See the [maintainer map](upstream.md).

Do not extract private Lean source, edit it in a derivation or add another project revision for comparison. Test the packaged application at the recipe boundary. Keep independent failure tests: a mocked plan does not run Hydra, a successful retry does not establish the outcome of an earlier writer, and a published output does not prove release of charges.
