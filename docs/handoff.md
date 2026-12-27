# Maintainer handoff: AWS deployment recipes

**Development checkpoint, not a deployment release.** The results below apply to [recipes `7bac239`](https://github.com/ConnorBaker/hydra-examples/tree/7bac239ae487f60619dd53de544a6da5e33b6727) with [Hydra `ce70b077b`](https://github.com/ConnorBaker/hydra/tree/ce70b077bea732e5d4a6668d5edbeb52f2855bae). All three recipes use the same published Hydra input. No sibling checkout, patches or input overrides are required.

## Resume on another machine

1. Start with a clean clone and the [local checks](testing.md#start-locally). To reproduce this checkpoint, check out `7bac239` before testing. Keep the lock file unchanged.
2. Follow [reproducible acceptance](testing.md#reproducible-acceptance) to prepare the Nix inputs, provider mirror and a new private evidence directory. This summary is not a reusable receipt. Run `accept inventory` first. Exit 75 means deferred, not passed.
3. Before release, run the [fleet drills](testing.md#fleet-drills) on a suitable KVM builder, including the [full shared rosters](testing.md#full-shared-application-rosters). Verify both jobsets, exact replay, settlement and independent signed recovery through writer, supervisor and worker loss. Live AWS tests require separate approval. Never apply a fresh recipe to [existing state](support.md#if-you-already-operate-a-fleet).

## What passed at this checkpoint

| Scope | Result |
| --- | --- |
| Local tests | 361 unit tests across 14 suites |
| Repeated Nix inventory | Three platforms evaluated; 10 frozen deployment profiles and five configuration projections matched |
| Non-VM acceptance | 70 receipts verified before and after publication: 64 checks, two images, gateway and listener-drain PostgreSQL probes, one inventory and one plan run |
| OpenTofu mock cases within that plan run | 96 passed: 23 NixOS HA, 15 managed EC2, 25 EKS, 17 DNS and 16 shared EC2 module cases |

The 70 receipts include 11 previously registered outputs with matching evidence. No VM or live deployment ran for this revision. An earlier Patroni pass had a different derivation. The 40 experimental [budget variants](testing.md#shared-budget-trial) were outside this scope.

## What to simplify next

Keep provider identity, infrastructure ownership and independent termination evidence here. Move protocol decisions into [Hydra’s supported interfaces and native tests](upstream.md). Remove local code only after demonstrating equivalent behavior on a published pin.

- **Assignment inspection:** Keep the [strict reader](../examples/eks-fleet/inspect-assignment.sh) until a bounded, read-only command rejects ambiguous generations and detects changed registrations.
- **Capacity and recovery:** Request one snapshot covering all generations, held charges and the whole worker directory. Preserve [least-privilege observations](../modules/ec2/grant-observer.sql), database identity checks and explicit continuation after uncertain writes. An unreachable worker is not proof of termination.
- **Kubernetes:** Helm values configure cluster add-ons. Keep the [worker renderer](../modules/eks/builders.nix) until the upstream chart preserves publication settings, signing mounts, immutable configuration and placement. Only Hydra’s scaler should control live worker replicas.
