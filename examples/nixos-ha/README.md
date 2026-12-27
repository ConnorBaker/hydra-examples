# NixOS HA (Patroni + etcd + internal ALB)

Use this recipe to operate PostgreSQL, evaluator journals and persistent builders on NixOS without Kubernetes. The [fresh example](example.tfvars) runs **twelve EC2 machines**: three Patroni/etcd members, three controllers behind an internal HTTPS ALB, four evaluator listeners and two independent workers publishing signed closures to private S3.

Choose 2–32 always-on workers **before** provisioning. There is no stop/start supervisor. Budget for all twelve sample machines even when idle, 776 GiB of application gp3 storage and three 32 GiB database roots, plus NAT, ALB, cache, traffic, logs, backups and a separate recovery machine. [Controller standby](../../docs/ec2.md#controller-health) saves polling, not instance charges.

## Fresh installation

Use the [grouped EC2 runbook](../../docs/ec2.md) with `profile=nixos-ha`. Use new infrastructure and state; see the [support policy](../../docs/support.md) for historical operations. Stop on any discrepancy; provider actions require separate authorization.

1. Choose the [receiver address](#independent-receiver) before provisioning. [Review the plan and inventory](../../docs/ec2.md#plan-and-inventory). Leave `fleet_history` unset so the ALB has no targets. Independently verify the AMI, account, host keys and database volumes.
2. [Install the roles](../../docs/ec2.md#trusted-boot-and-database-access) with separate database transport and PKI material. Bring up all three Patroni members for quorum. Require [one primary, a different synchronous standby and a verified writer route](../../docs/ec2.md#grouped-patroni-routing) before bootstrap. On interruption preserve receipts and follow the [retry rules](../../docs/ec2.md#action-order-and-retry-rules).
3. [Register all workers and run the canary](../../docs/ec2.md#registration-and-canary). Both `demo/a` and `demo/b` start on the [shared primary evaluator pool](../../docs/architecture.md#routing-by-attempt-not-jobset). Require exact replay through each controller, [settlement](../../docs/ec2.md#release-audit) and both signed outputs on a [separate cold receiver](../../examples/ec2-receiver/README.md).
4. Compare `fleet_history` with the `wireHistory` in the verified admissions and `canary-complete.json` **before** approving the second plan. OpenTofu checks the format, not the installed value. [Open ingress](../../docs/ec2.md#opening-ingress) only after they match. Verify private TLS, readiness and a history-qualified request before admitting clients.
5. Preserve the [progress floor and backups](../../docs/ec2.md#backups-and-restore). After a writer change recheck quorum, the named synchronous peer, routing and exact prior results; a new connection does not resolve an uncertain commit. Before [retirement](../../docs/ec2.md#retiring-a-grouped-deployment), fence submissions, drain, verify settlement and retain the required database volumes and evidence.

On an authorized disposable installation, rehearse writer loss with work on both lanes. Check the same handles, successful delivery, release and independent signed recovery after promotion. [Local drills](../../docs/testing.md) do not certify hosted failover. A surviving listener can read committed reports, not resume an abandoned producer.

## Independent receiver

For [cold recovery](../ec2-receiver/README.md), set `receiver_ipv4` in the private `deployment.tfvars` before the first plan (for example, `receiver_ipv4 = "10.42.1.200"` if available). Use one dedicated, canonical address in `10.42.0.0/24`, `10.42.1.0/24` or `10.42.2.0/24`, excluding `.0`–`.3`, `.255`, the reserved `10.42.0.99` and all deployed host addresses. The plan **does not reserve the address**. Provision the receiver separately and verify exclusive ownership, instance and volume identity, host key and reader privileges independently before installing the database hosts. Stop on an address conflict.

Omitting the setting (or leaving it null) omits `deployment.receiver_ipv4` and adds no receiver access. When set, it adds only a [Patroni HBA rule](../../modules/nixos/patroni.nix) on each member: TLS and SCRAM for `hydra_receiver` from that `/32` to `source_a`, `source_b`, `ledger_a`, `ledger_b` and `managed`. It does not change `deployment.nodes`, provision a login, grant privileges or open the network. Arrange explicit private security-group and firewall access from that receiver to the verified writer on TCP 5432 only. Follow the receiver guide for independent writer verification, database grants and read-only cache access. An IP address does not prove identity.
