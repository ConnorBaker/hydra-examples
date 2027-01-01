# Managed EC2 (RDS Multi-AZ + internal ALB + SQS/Lambda triggers)

Use this recipe for persistent, independently powered NixOS builders without running PostgreSQL or Kubernetes yourself. The [fresh example](example.tfvars.json) boots **nine NixOS machines**: three controllers behind an internal HTTPS ALB, four evaluator listeners and two workers, plus Multi-AZ RDS PostgreSQL 18, private S3 and SQS/Lambda. Budget separately for **two trusted capacity supervisors** in independent failure domains and a clean recovery machine. This is not ASG membership or Spot replacement.

Choose 2–32 worker slots **before** provisioning. The sample uses 776 GiB of application gp3 storage. With the supervisors running, `"warm_workers": 1` keeps one worker up when idle; `0` permits scale-to-zero. The seven controller/evaluator machines stay up and even stopped workers retain their EBS disks and charges. Include RDS, NAT, ALB, cache, queue, traffic and logs in the [plan review](../../docs/ec2.md#choose-the-layout).

## Fresh installation

Use the [grouped EC2 runbook](../../docs/ec2.md) with `profile=managed-ec2`. Do not reuse an installation, retry stream, queue or state. See the [support policy](../../docs/support.md) for historical operations. Stop on any discrepancy; provider actions require separate authorization.

1. [Plan and verify inventory](../../docs/ec2.md#plan-and-inventory) in a new backend/state. Keep `fleet_history` unset: no ALB targets or queue consumption. For a [site project](../../docs/consumer.md#site-handoff), forward [`hydra_project`](../../docs/tofu-aws.md#managed-ec2-project-binding) from the first plan and use the consumer’s `vm`, capacity module and cold reader. Verify the AMI, account, host keys and persistent disks independently.
2. [Install and bootstrap](../../docs/ec2.md#trusted-boot-and-database-access) through a verified writer forward. Check the RDS CA, writer and temporary login before writing. Preserve the original keys, receipts and progress. On interruption follow the [retry rules](../../docs/ec2.md#action-order-and-retry-rules).
3. [Register, capture admissions and track once](../../docs/ec2.md#registration-and-canary) with **all** workers running. Run the canary on the installed project’s `a` and `b` lanes (`demo` for stock); require exact replay, [settlement](../../docs/ec2.md#release-audit) and both signed outputs on a [separate cold receiver](../../examples/ec2-receiver/README.md).
4. Read the [readmission evidence gap](../../docs/ec2.md#termination-evidence) before enabling any cycling. [Seed both supervisors and check election](../../docs/ec2.md#starting-replicas) **before** opening traffic. Preserve independent capacity witnesses; follow [power recovery](../../docs/ec2.md#decisions-and-recovery) for a lost reply or supervisor.
5. [Open ingress](../../docs/ec2.md#opening-ingress) with a second reviewed plan and the verified `wireHistory`. Test HTTP and queue delivery separately before admitting clients. To stop, [fence, drain, audit and review retirement](../../docs/ec2.md#retiring-a-grouped-deployment).

For [separate qualification drills](../../docs/qualification.md) on an authorized disposable fleet, rehearse RDS promotion and supervisor loss separately. Require the surviving operator to reconcile any recorded change without repeating an uncertain write, then check both canary handles, settlement and cold recovery again.

## Check queue delivery

Before enabling the mapping, match the original queue and Lambda `JOBSETS` (`https://HOST/api/v1/jobsets/<project>`) to the verified installation. Expect `FLEET_HISTORY` to change from `inactive` to the exact `wireHistory`. Recheck after activation. Keep other producers and redrive fenced. Persist the installation, project, lane, caller ID and Boolean `force` **before** sending; neither project nor job label belongs in the message. For example, replace the placeholder with the installed 64 lowercase hex digits and use a unique suffix:

```text
{"lane":"b","triggerId":"v2-<wireHistory>-queue-canary-1","force":false}
```

The [grouped handler](grouped.py) sends only `triggerId` and `force` to the selected jobset. It rejects duplicate fields and requires a complete durable receipt within 16 KiB. Like the [direct client](../../modules/hydra/runner.py), it checks the epoch, the `replayed` flag and the lane’s run allocation (`a`: 1–1000, `b`: 1001–2000). It reports failed message IDs for retry. An SQS message ID is not a run ID. Exclude other senders and confirm Lambda delivery using [exact read-only lookup](../../docs/ec2.md#opening-ingress) on the original project and lane with the same body **without** `lane`. Only then test identical HTTP replay; otherwise HTTP could have created the run. Verify the original epoch, run ID and output, not the latest run.

[Queue policy](queue-policy.json): up to three messages per invocation, `maxReceiveCount = 5`. Keep malformed messages isolated. Reconcile conflicts against the original caller, history, lane and intent before redrive; never change the ID or force on a delivery error. Local [tests](../../docs/testing.md) do not verify hosted RDS, ALB, polling, partial batch retry or DLQ recovery.
