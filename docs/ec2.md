# Grouped EC2 installation and recovery

Use this runbook for a **new** [NixOS HA](../examples/nixos-ha/README.md) or [managed EC2](../examples/managed-ec2/README.md) installation. Both use the same [systemd roles](../modules/nixos/fleet.nix) for the fixed A/B demo, without Kubernetes. Check [release status](support.md) and [local tests](testing.md) first. These instructions are **not** evidence of a live deployment. Provider operations require authorization and incur costs.

| Task | Start here |
| --- | --- |
| Provision a new group | [Choose the layout](#choose-the-layout) → [plan](#plan-and-inventory) → [install](#trusted-boot-and-database-access) → [admit workers](#registration-and-canary) |
| Start normal service | [Cold recovery](#independent-cold-recovery) → [managed supervisors](#managed-capacity) if applicable → [open ingress](#opening-ingress) → [monitor controllers](#controller-health) |
| Interrupted operation | Keep ingress fenced. Check [installation retries](#action-order-and-retry-rules) or [power decisions](#decisions-and-recovery). |
| Maintenance or loss | [Backups and restore](#backups-and-restore) · [progress floor](#progress-floor) · [release audit](#release-audit) · [termination evidence](#termination-evidence) |
| Retire this group | [Fence, drain and retain evidence](#retiring-a-grouped-deployment). For historical operations see the [support policy](support.md); never use a fresh plan on existing infrastructure. |

## Choose the layout

Choose **before provisioning**. Use the full `static_fleet` object in the chosen example, not a null or omitted layout. Both example files set `"shared_evaluation": true` and use `registration-v2`. Both jobsets start on the primary pool; only authorized successors use the recovery pool. [Routing and limits](architecture.md#routing-by-attempt-not-jobset) explain why neither a replica nor a larger machine changes admission. Shared listeners do not pool the two jobsets’ evaluation limits. Never change a live installation's layout, endpoints, routing, placement or inventory via variables. A plan can destroy working hosts before the installer has a chance to refuse.

| `static_fleet` role | Fresh count | Supported at first provisioning | Behavior |
| --- | ---: | --- | --- |
| `control` | 3 | 2–4 | Two always-active control processes **per service** on different machines. All machines serve ingress and staging. Additional scheduling, planning and reconciliation processes can wait in standby. |
| `evaluator` | 4 | 2, 4, 6 or 8 | Half per journal. At two, there is no listener redundancy. Listener machines stay up. |
| `worker` | 2 | 2–32 | Independent EBS-backed stores. Always up on NixOS HA. Managed EC2 varies running capacity after installation. |

All nine application machines boot initially. The example roots request 776 GiB of encrypted gp3 application storage. [Layout limits](../modules/terraform/nixos-ec2/layout.tf) allow 32–1,024 GiB per machine, up to 44 application machines and 44 TiB. NixOS HA adds three 32 GiB Patroni/etcd hosts. Managed EC2 adds Multi-AZ RDS, queues and Lambda; budget separately for two operator hosts. In a 730-hour month, that is 8,760 EC2 instance-hours on NixOS HA, or 5,840–6,570 **application** instance-hours on managed EC2 with `"warm_workers": 1` and healthy supervisors. Price each machine type separately; include the independent receiver, ALB, NAT, S3, traffic and logs. Stopping a worker retains the disk and its cost. Grouped application roots are deleted on termination; Patroni roots are retained. A new disk is not the old slot.

### Network and trust

- Only controllers need evaluator access. In a replicated pool, odd hosts serve `journal_a` on TCP 20060, even hosts `journal_b` on 20061. For example, `evaluator1` and `evaluator3` share A across zones. Each [controller proxy](../modules/ec2/evaluator-pool.nix) binds those ports on loopback. In the two-listener layout both hosts use 20060 directly, without this proxy. Keep gRPC private: the TCP proxy passes cleartext HTTP/2 and journal identity is not authentication.
- The internal ALB checks `/api/v1/ready` on guarded port 8082. Keep the underlying gateway's 8080 private. Controllers reach workers on 20070. Workers use local HAProxy on 18081 for signed inputs from controllers on 8081. Only workers receive the artifact writer profile. Plan a separate read-only receiver and authorize its database and cache access independently. On NixOS HA [choose the receiver address](../examples/nixos-ha/README.md#independent-receiver) before the first plan.
- Application clients use PostgreSQL on 5432 with TLS name verification and SCRAM. Managed clients connect to RDS. On NixOS HA each client also has a [local writer proxy](../modules/nixos/grouped-writer.nix) checking Patroni on 8008. On workers the staging and writer frontends share HAProxy. There is no floating IP.

## Plan and inventory

Use Bash from the repository root, Nix flakes, OpenTofu, AWS CLI, private connectivity and a dedicated trusted provisioner. Stop at each failed command or unexplained observation. `nix develop` supplies tools; the `nix run` wrappers bundle their own dependencies. Use a new name, network, database group, cache, queues, private directory and isolated OpenTofu backend/state. Never point fresh commands at an existing installation. Review [the optional backend template](../backend.s3.tf.example) before `init`.

For an authorized installation, replace `private` with an **absolute path outside the checkout**. Verify the account, region, operator identity, workspace, NixOS AMI ID, SSH public key, private DNS name and ACM certificate. Add `"nixos_ami_id": "ami-…"` with the reviewed image ID to the JSON object. Leave `fleet_history` unset. Protect plan files like credentials. Do not continue from a partial install by choosing a new directory.

```sh
umask 077
set -eo pipefail
profile=managed-ec2                  # or nixos-ha
root="examples/$profile"
private=/private/new-group
[[ ! -e "$private" && ! -L "$private" ]] || exit 1
install -d -m 0700 "$private"
cp "$root/example.tfvars.json" "$private/deployment.tfvars.json"
"${EDITOR:-vi}" "$private/deployment.tfvars.json"
TF_VAR_ssh_public_key="$(cat ~/.ssh/id_ed25519.pub)"
export TF_VAR_ssh_public_key
tofu -chdir="$root" init
tofu -chdir="$root" workspace show
tofu -chdir="$root" plan -var-file="$private/deployment.tfvars.json" -out="$private/first.tfplan"
tofu -chdir="$root" show "$private/first.tfplan"
```

Only after reviewing the exact saved plan, authorizing the costs and independently fencing writers:

```sh
tofu -chdir="$root" apply "$private/first.tfplan" || exit 1
file="$private/deployment.json"
tofu -chdir="$root" output -json deployment >"$file" || exit 1
nix run .#deploy-ec2 -- "$profile" inventory "$file"
```

This is the `deployment` **value**, not an output envelope, a plan with unknown IDs or an inventory summary. The [inventory adapter](../modules/ec2/inventory.nix) checks membership, distinct instance and disk IDs, addresses, zones, pools, placements and slots. Verify the result independently against the actual account, AMI, addresses, AZs, instance IDs and root volumes. A matching descriptor isn't proof of a running process.

## Trusted boot and database access

Require an x86_64 NixOS image compatible with the target boot layout, EBS root, IMDSv2, a working SSM agent, private outbound connectivity and root key login over SSM. IAM alone does not set this up. No public SSH or trust on first use. Verify unique keys out of band and require persistence across a switch and stop/start.

The provisioner is trusted to supply the NixOS system. `fleet install NAME` streams the closure with `nix-store --export` and `nix-store --import` over pinned SSH. This is separate from verifying signed build outputs. Native `nix copy` over `ssh-ng` is not a drop-in replacement: the destination can reject unsigned, locally built system paths. Do not relax its signature policy or try another transport after an interrupted installation.

Use **one** installer and one private operator directory. In the steps below, file paths such as `known_hosts` and `inputs/ca.pem` are relative to `$state`, not the repository root. A local directory lock does not coordinate copies. Keep secrets, backups, plans and SSH material outside the checkout and Nix store. Use operator ownership, directories 0700, files 0600 and no symlinks. Back up private state independently at every boundary.

```sh
state="$private/operator"
install -d -m 0700 "$state"
fleet() { nix run .#deploy-ec2 -- "$profile" fleet "$file" "$state" "$@"; }
fleet credentials                    # exactly once in a new directory
```

1. Back up signing keys, `public.json`, application passwords and, for Patroni, PKI and bootstrap credentials. Supply `$state/identity` (protected unencrypted private key corresponding to `ssh_public_key`), `known_hosts` (one `INSTANCE_ID ssh-ed25519 BASE64` line per application machine) and `expected-account` (12 digits, no newline). For Patroni supply `database/identity` and `database/known_hosts` for the three database hosts only. Both client identities must match the deployment’s single `ssh_public_key`; the **host** keys must all be distinct.
2. For NixOS HA, first run `fleet install databases` **once**. It stages all three voters before switching them concurrently; a failed switch can leave a partial quorum. Never retry a partial installation blindly. Run `fleet install NAME` separately for each **application** host (the sample has `control1`–`control3`, `evaluator1`–`evaluator4`, `worker1` and `worker2`). The [installer](../modules/ec2/ec2_boot.py) checks provider identity, imports the role closure over pinned SSH, switches and verifies the generation and application descriptor where applicable. It refuses existing Hydra, staging, execution, Patroni or etcd state, including dangling links, and checks again after transfer. On interruption reconcile the active generation, disks, instance and cluster. Never erase markers or initialize a used disk. Bring up all Patroni members for quorum. Only database hosts receive `server.crt`, `server.key`, `admin` and `replication` in `/var/lib/hydra-secrets`, never the CA private key. Plan renewal before expiry.
3. **Managed:** place the verified RDS CA bundle in `inputs/ca.pem` and the current `hydra_admin` password from the authorized RDS secret in `admin-password` (literal, no newline). **Patroni:** complete steps 1 and 2 of [the writer checks](#grouped-patroni-routing) below, leaving `hydra_admin` disabled. Reserve the separate generated `admin-password` for the final writer check. Don't use Patroni's superuser password.
4. In a second shell on the same machine repeat `umask 077`, set the same `profile`, `file` and `state` and define `fleet()` as above. Do **not** repeat `credentials`. Run `fleet forward control1` in the foreground. Reserve `127.0.0.1:15432` exclusively. SSH/SSM forwards to RDS or the controller's local writer proxy. The operator sets `PGHOSTADDR` while retaining the logical writer name and `verify-full`. Now complete [writer check 3](#grouped-patroni-routing) for Patroni. For either profile verify the writer, TLS and database independently before writes. Reestablish the verified route after a change. Keep this forward open for the installer, not for the running supervisors.
5. In the original shell run `fleet bootstrap` **once**, using `hydra_admin` on `postgres`. None of the [target databases or application, observer or capacity roles](../modules/ec2/static-operator.nix) may already exist. It creates the seven databases, application logins, non-login owner and `hydra_observer`. Managed EC2 also gets `hydra_capacity` and `$state/capacity-password`. Protect `$state/observer-password`; do not place it under `inputs` yourself. Remove `admin-password` and have the DBA revoke temporary access **even on failure**. On success run `fleet prepare`, then `fleet finalize`, separately. If interrupted, follow [the receipt rules](#action-order-and-retry-rules), not another fresh setup.
6. With controllers still unarmed run `fleet grants` **once**. The [owner installer](../modules/ec2/observer.py) uses `hydra_control` on both source registries, both ledgers and `managed`, and each evaluator owner on its journal. It needs no bootstrap administrator. Each owner needs access to its own tables and `pg_control_system()`. Check that the provider allows the identity read; do not broaden the observer login to make it work. The installer checks all seven owners before publishing its write intent. Each database gets one transaction installing Hydra’s [observation views](#observer-provisioning), CONNECT, and, only on `managed` for managed EC2, the [capacity journal](../modules/ec2/grant-capacity.sql). Only after all seven commits does it publish `inputs/observer-password` and verify reads. Protect both password paths. Confirm the observer cannot read raw reports, mutate data or assume the application roles. The capacity login may read, insert and advance `fleet_capacity.current`, not delete it or change Hydra ledgers. Neither workers nor the observer should have direct access to the capacity journal.

These are **not** cross-database transactions. For uncertain bootstrap or grants, keep traffic fenced. Preserve passwords, `grants-started.json` if present, role memberships and current view definitions. Reconcile every committed step with the owners and pinned SQL. Do not remove intent, re-grant the administrator, change ownership, blindly repeat DDL or substitute a more privileged login.

### Grouped Patroni routing

**NixOS HA only.** The [database module](../modules/nixos/patroni.nix) creates `hydra_admin` with `CREATEDB CREATEROLE` but no login on a fresh group. All database certificates must cover the logical writer name, which resolves to loopback on application clients. The database must see `control1` as the source for bootstrap and the initial application probes. Controller addresses admit the observer. Check `receiver_ipv4` in the reviewed inventory. This optional field configures only the receiver HBA entry. The receiver is not a fleet host; its network access, login, grants and writer verification are separate.

Run the server checks before opening the forward; enable the temporary administrator only in step 3:

1. Run `hydra-patroni-ready` locally as root on the elected primary. Require exactly one successful primary and the name of a **different** synchronous member. The command checks primary status, streaming synchronous replication, `remote_apply` and the named standby's `/sync`. A wildcard `synchronous_standby_names = '*'` is insufficient.
2. On that named member run `hydra-patroni-ready --standby NAME` as root. Check the **exit code**: require `/sync`, recovery mode, a streaming receiver, replay not paused and replay LSN caught up to receive LSN. Recheck the primary. These are samples, not promotion authorization. Never bypass the replay guard for a partial WAL tail or force a second writer.
3. With `fleet forward control1` running, the DBA can now enable the separate temporary login. Through the verified operator route, check a read-only TLS connection to `postgres`: `SELECT host(inet_server_addr()), pg_is_in_recovery()` must identify the primary and return false for recovery. Routing can lag election. Retry the **read**, not the bootstrap write. Disable login and clear its password after bootstrap even on failure.

A TCP route change doesn't move an open transaction. Reconnect and reconcile uncertain commits. The [recipe’s PostgreSQL session settings](../modules/hydra/grouped/postgres.nix) use TCP keepalives to detect a silent peer, not to bound SQL execution time. Ordinary `remote_apply` waits for standby replay; journal provisioning with synchronous commit `on` waits for flush, not necessarily replay. Never infer worker death from a disconnected database session.

## Registration and canary

Keep ingress closed and the verified forward open. Run commands individually; stop on failure.

```sh
fleet checkpoint
fleet verify
fleet verify-settled
```

Back up `completed.json`, `progress.json`, trust and original intents independently. Check that the group is unused. An empty group passing `verify-settled` does **not** demonstrate delivery.

```sh
fleet first-start       # start worker listeners and register, controllers still unarmed
fleet activate          # enable evaluators then controllers; allow advertisement
# Wait for all workers to be idle and advertised.
proofs=$(mktemp "$state/admissions.XXXXXXXX") || exit 1
fleet admissions >"$proofs" || exit 1
```

Protect the successful stdout file and a separate off-host copy. A failed read can leave a partial file; don't accept it. Check `wireHistory`, and each `admissions[workerName]` against the independently verified provider, claimant and invocation **before dispatch**. Preserve each `register-CLAIMANT.json`. Registration is not advertisement. Before enabling automatic scaling, review the [evidence gap on readmission](#termination-evidence). `track` is not a substitute.

**Managed EC2 only**, once with all hosts up:

```sh
nix run .#deploy-ec2 -- managed-ec2 fleet "$file" "$state" track || exit 1
```

**Both profiles:**

```sh
fleet canary
```

The canary saves intent in `canary.json` before submitting real forced work on `demo/a` and `demo/b`. Keep `canary-a.json` and `canary-b.json`. It checks exact replay through every controller, epoch, run, selection and output, advances the checkpoint and requires [settlement](#release-audit). On interruption preserve the original intent and repeat `canary` unchanged, never `track`. Compare `wireHistory` in `canary-complete.json` with admissions. Back up the state.

## Independent cold recovery

Keep ingress fenced. Follow the [EC2 receiver recipe](../examples/ec2-receiver/README.md) for **both** entries of `canary-complete.json` → `runs`. Use a separate clean machine and initially empty store, a dedicated database login, read-only cache access and the independently pinned artifact public key. Do not copy the installer state, worker store, staging key or artifact signer to the receiver.

Match the exact lane, trigger, history, winning request and output path; retain the verified NAR and closure evidence. Require rejection of a wrong key both before and after retaining the output. Recheck the same run handles and unchanged outputs. A cache hit or `fleet verify-settled` alone cannot show signed recovery. On managed EC2 prepare the supervisors below **before** opening ingress; on NixOS HA recheck the [writer route](#grouped-patroni-routing).

## Managed capacity

**Managed EC2 only.** Use one installer through `track` and `canary`. Don't point the supervisors at an older file-only `capacity.json` or an installation missing the database journal or timer interlock. No automatic migration. Back up the complete installation and close the bootstrap forward when installation commands are finished. Each capacity pass opens its **own** verified forward.

| Command | Intended use |
| --- | --- |
| `fleet capacity` | Preview running and desired counts and pending change. Can refresh the local witness. No gate, power or shared journal change. |
| `fleet scale` | Perform one elected pass, not necessarily a complete transition. |
| `fleet audit` | With writers quiesced, advance the checkpoint and require settlement. Does not certify a power change. |
| `fleet replica DIR` | Export a new private seed. Requires settlement, no pending change, healthy worker routes and a nonexistent destination. |
| `fleet watch` | Supervised loop, one elected pass at a time, 15 seconds between passes. |

### Starting replicas

1. Prepare two trusted operator machines in independent failure domains. Export a separate seed for each with `fleet replica /private/new-replica` (use distinct fresh paths). The [seed](../modules/ec2/coordination.py) contains `inventory.json`, `identity`, `known_hosts`, `expected-account`, `completed.json`, `public.json`, `progress.json`, `capacity.json`, `capacity-password`, `inputs/observer-password` and `inputs/ca.pem`. This includes **privileged SSH access**, not artifact signing or bootstrap keys. Transfer confidentially over authenticated channels. Verify against the original deployment, retain private modes and pin the same operator release. No shared directory, repeated `track` or ongoing file synchronization.
2. Grant each supervisor EC2 describe, SSM session and `ssm:GetConnectionStatus` access, and start/stop limited to the intended workers. No termination access. Exclude other power automation. Use **one** launch method per replica:
   - **NixOS:** import `hydra-examples.nixosModules.ec2-capacity` and set `services.hydra-capacity.enable = true;`. Give the host's instance role the required permissions. While stopped, install the seed atomically on the same filesystem at `/var/lib/hydra-capacity` with owner and group `hydra-capacity`, directories 0700, files 0600. Keep credentials out of Nix. The [unit](../modules/ec2/capacity-service.nix) uses the seed's `inventory.json` directly. Start `hydra-capacity.service`; a missing witness skips startup. Check both journals. Restart backoff is 30 seconds, at most five starts per five minutes.
   - **Manual wrapper:** also transfer the independently authenticated original **`deployment` output value**. Set `profile=managed-ec2`, `file` to its absolute filename and `state` to the local seed. Define `fleet()` as [above](#trusted-boot-and-database-access). The wrapper computes the inventory from `nodes` and `static_fleet`; the seed's `inventory.json` cannot replace `file`. Compare inventories, run `fleet capacity` separately and supervise `fleet watch` on each machine.
3. Check successful observations and standby reports. Don't mix manual operations with a running service on the same state directory. Alert on exceptions, prolonged pending changes, missing peers and missed passes. Stop **all** supervisors before maintenance, and fence them independently during database recovery. Never restore a database behind an accepted provider operation.

### Decisions and recovery

The [capacity operator](../modules/ec2/distributed.py) holds a local directory lock. Each pass selects a reachable trusted controller, obtains a fresh writer session and tries a PostgreSQL advisory lock. A competing watcher returns `phase=standby`; a failed session cannot reconnect inside the same pass. A new owner can reconcile on a later pass. An orphaned SSH tunnel can outlive its client. Idle sessions expire after five minutes, reduced to 65 seconds before a 45-second-bounded provider write. These limits do not authorize retry.

- **Observe.** Initial tracking requires all controllers and workers. Later, an explicit SSM `notconnected` removes a controller from consideration. Validate every connected controller's pinned identity and policy; never skip a mismatched pin or policy. A stale positive status can delay failover. The scheduler’s `inspect-managed-host-group` must return a complete `demand` with the same pulse as the report. It counts selected bindings, pending generations (including missing reservations), and held charges together with the full directory. Missing evidence, extra routes or more than 4096 entries stop the operator. The six-field route projection is not a journal identity; check the role-qualified progress witness too. Gates and live worker probes are separate observations. Only inconsistent read-only charge counts may be resampled, up to three observations.
- **Grow.** Desired running slots are the largest of `warm_workers`, pending selected children (including unreserved work) and charged grants, capped by available slots. A missing worker route with unchanged admission, directory, identity and accounting can be excluded from available capacity. Preserve its gate and charge; a separate cold slot may still start. A wrong actor, changed gate or ambiguous admission is not an unavailable route. Without a free slot, progress may stall.
- **Shrink.** No unresolved transition or missing worker route. Wait for all pending and charged work, unfinished generations and registrations awaiting selection. Require release, checkpoint and delivery checks. Samples across databases are not atomic: a new request can arrive while shrinking. A held assignment must still prevent gate closure. Only after confirming a closed, unheld gate stop the listener, then that instance. A stuck evaluation can prevent scale-in.
- **Readmit.** `running` with SSM `notconnected` means wait, not start again. Verify instance, volume, address, a **new** Linux boot ID, listener and systemd invocation. Require elected registration, the next directory revision and a matching route. The [host timer](../modules/ec2/gate.nix) advertises initially, then inspects only after `track`. Its interlock avoids competing routine gate writes. A listener start alone never authorizes execution.
- **Reconcile.** Persist one version-checked intent *before* each mutation. Observe the expected effect on subsequent passes; never repeat a write after an uncertain reply. A lost start reply followed by `stopped` or `pending` is not proof of non-dispatch. If a crash preceded dispatch, admission is partial or an effect remains ambiguous, retain intent, fence outstanding writers and reconcile against provider, gate, directory and live identity. A session lock cannot cancel an issued EC2 or SSH request. Do not clear an intent or launch a speculative replacement.
- **Protect witnesses.** The shared journal holds version, inventory binding, slots, pending change and progress evidence. Private `capacity.json` binds the last observed version and digest. Keep the latest witnesses independently. A lagging replica must compare with live progress before catching up. Missing or malformed evidence, a newer local version or a conflicting digest at the same version stops it. After losing a **supervisor** disk with the application fleet intact, let the intact owner finish, stop supervisors and seed a fresh directory from that verified replica. If no trustworthy witness survives, fence operators and recover an authoritative backup. Do not repeat `track` or copy only the database row. A stale backup cannot rule out all rollbacks.

## Opening ingress

The private ALB initially has **no targets**. Grouped queue consumption is off. Only after verification, canary, settlement, [independent recovery](#independent-cold-recovery) and any capacity checks, set `fleet_history` to the installed **64 lowercase hex digits of `wireHistory`**. Compare it with the verified admissions and `canary-complete.json` before approving a second plan in the same state. OpenTofu checks the format, not the installed value: on NixOS HA any valid non-null value enables targets. The [HTTP guard](../modules/ec2/ingress.py) reads the installed group credential. On managed EC2 the [queue handler](../examples/managed-ec2/delivery.tf) also receives the supplied value. Expect only the intended controller attachments and, on managed EC2, the new queue configuration and mapping. Do not change routing or attach an old queue. Verify private DNS, TLS, restricted caller access and `/api/v1/ready` before an end-to-end test. Keep general traffic fenced until it passes.

- **HTTP:** `POST /api/v1/jobsets/demo/a/trigger` or `.../b/trigger` with `Content-Type: application/json` and exactly `{"triggerId":"v2-<wireHistory>-<suffix>","force":false}`. Replace the placeholders; suffix is 1–32 ASCII letters, digits, `_` or `-`. Persist lane, ID and Boolean. The [adapter](../modules/ec2/ingress.py) requires an explicit 1–1024 byte length, no content or transfer encoding, no duplicate keys, encoded aliases or queries. It also accepts GET readiness, run listing and exact run detail. It does not authenticate clients, retry POSTs or proxy the entire API.
- **Managed queue:** the same body plus `"lane":"a"` or `"lane":"b"`. The [handler](../examples/managed-ec2/grouped.py) validates the configured history, forwards to the selected lane and reports failed message IDs. Confirm durable delivery before an HTTP replay; otherwise HTTP may have created the run. Test [partial batches and DLQ redrive](../examples/managed-ec2/README.md#check-queue-delivery). Never route another history’s messages here.
- **Exact replay:** require HTTP 202 with a durable accepted receipt. Check the saved intent with `POST /api/v1/jobsets/demo/a/trigger/lookup` (or `b`) and the identical JSON body, **without** the queue's lane field. Require HTTP 200 and the exact epoch and run ID. A missing, conflicting or uncertain response is not permission to mint another ID. On an identical submission retry require `replayed: true` and the same handle. Read `GET /api/v1/jobsets/demo/a/runs/<epoch>/<runId>` (or `b`), never `.latest`; require successful evaluation and exactly one successful `ci.job/out` with the expected path. Check [settlement](#release-audit) and signed recovery again before general traffic.
- **Closing ingress:** stop producers and redrive, disable the consumer, detach targets and account for in-flight messages. A lost reply can hide a durable registration. Retain the original history and exact intent.

## Controller health

On three- or four-controller layouts, [spare services](../modules/ec2/service-pool.nix) start at activation. Each spare uses Hydra’s read-only `inspect-managed-host-group` for one demand snapshot, then separately checks monitor sessions in `pg_stat_activity`. These reads are not atomic together. Inspection probes worker routes; slow or malformed reports forgo standby. An observation must complete in less than five seconds to refresh a hint. Missing, duplicate or stale floor monitor sessions, a failed local service, non-primary or sampling error favor running. A second spare also watches the first. One pending selected child or held grant wakes the first spare; two wake both. This is not ingress or pre-selection backlog. Allow peak connections and CPU for all spares.

Only 60 seconds of healthy quiet permits standby; a stale or missing hint after 15 seconds wakes the [supervisors](../modules/ec2/service_pool.py). A supervisor signals only its child and waits for the pass. The scheduler acknowledges sleep before the planner withdraws. On wake the scheduler waits for the planner. A blocked query can delay drain. An administrative stop still has a systemd kill deadline. The gateway, cache and host timer stay independent. Standby saves polling, **not** instance charges.

```sh
systemctl status hydra-service-pool hydra-planner hydra-scheduler hydra-reconcile-a hydra-reconcile-b
```

Inspect child processes and `Running controller process`, `Finishing last pass` or `Standby`, not just `is-active`. Stopping the monitor alone can wake the spare. To stop a **controller**, fence input first, stop `hydra-fleet.target`, check the pollers and timer are inactive, and wait for any in-flight `hydra-host-group.service` pass to finish. This is not a worker drain or proof of evaluator exit. A session name is not authenticated liveness. Two-controller layouts have neither pool monitor nor spare.

Replicated evaluator proxies balance TCP connections, not individual HTTP/2 requests. They check each second, mark down after two failures and restore after one success. New connections can use another peer; established sessions are not migrated. Verify each listener's journal, route and application results. A TCP check cannot prove progress, authorize a new attempt or release a charge.

## Action order and retry rules

Keep the original directory, host pins and inputs. The [operator](../modules/ec2/static_operator.py) and [host installer](../modules/nixos/install_role.py) verify the registration stream before transfers. Each host tests **its own** credentials over verified TLS, compares its local checkpoints and, when configured, reads the relevant live identity. The probe uses private temporary files; it does not install or enable roles. All targets in the batch must pass first. That cannot guarantee subsequent transfers, test S3, or turn multiple hosts and databases into an atomic transaction.

| Boundary | Safe next action |
| --- | --- |
| `credentials`, `install`, `bootstrap`, `grants` | New installation only. For a partial result preserve state and review the relevant host, roles, grants and database contents. Never use a fresh command to repair an uncertain commit. |
| `prepare` | Check fresh schemas, descriptors and keys. Deliver credentials; provision one journal per pool (first sorted listener), set up A, then attach B. With `preparing.json` but no `pending.json`, use `resume-prepare`, not `prepare`. |
| `resume-prepare` | Preserve `journal-{a,b}-started.json` and `setup-{a,b}-started.json`. Compare submitted stages to the original host receipts and the exact live prefix. Require later databases fresh. Only unattempted stages may be issued. A missing receipt, altered key, credential, target, authority or gap in the sequence requires independent reconciliation. |
| `configure` | Optional after `pending.json`. Repeat unchanged only before any roster tables. No activation. |
| `finalize` | Reconfigure, reserve `progress.json`, persist `roster-started.json` before DDL, check both live scopes and the exact host receipt, save `completed.json`. With intent but no completion, retry `finalize` only to **read** the original receipt. No receipt means stop, not replay DDL. With completion proceed to grants and checkpoint. |
| `first-start` | Fresh, unarmed group only. Preserve every registration intent. A retry can confirm the identical live gate, not substitute another invocation. A closed gate after intent, missing evidence for an open gate or changed identity requires investigation. |
| `activate` | Original installer only. Require verified progress and observer. Enables evaluators then controllers, not workers. For a restored installation use the verified backup procedures below. |

A submitted command can lack a receipt even if the database committed. Preserve malformed replies and duplicate-key errors as uncertain outcomes. Don't choose one conflicting value, erase an intent, manufacture a receipt or reset a cursor. Store and compare original typed JSON, including array order. Even a local `journal-started` marker rules out fresh preparation. A restored role may lack application checkpoints; any surviving optional receipts must form a complete, matching set for that role. A lock file, if present, must be the installer's private, root-owned empty regular file. Keep machines and inputs stable during the checks.

## Progress floor

`completed.json` identifies the installation. `progress.json` also records **how far that history had advanced**. Keep the newest verified pair in independently authenticated storage. `fleet checkpoint` advances the known floor; `fleet verify` compares the completed record, trust, immutable identities, roster and floor without advancing them. Checkpoint after important changes and before maintenance. Quiesce writers for stable backup boundaries. Never advance over a suspected regression just to make verification pass.

- The first checkpoint atomically replaces the reservation left by `finalize`. Require the original pending, roster intent and completed records plus empty observations. A reservation is not a witness. `checkpoint` never creates a missing file. Don't restore the pre-activation reservation over a running installation or convert an old experimental floor.
- The v2 floor compares retained digests across seven databases: registrations, attempts, ordered reports, selections and deliveries, enrollments, reservations, grants, claims, retirement and terminal decisions. A release adds evidence rather than replacing a grant. A lower or missing directory revision fails; the same revision requires the identical route digest. A later revision doesn't prove that replacement was authorized. Never invent a retirement to initialize a missing table, drop the old roster or reset the floor.
- Missing facts or identity drift block verification, activation and restore. Stop and reconcile against independent backups. These snapshots don't prove WAL ancestry, cache existence, every cursor value or absence of a joint rollback of the database and backup. A stale witness can't detect facts it never saw. The comparison reads the full retained history and is meant for bounded demos.

## Observer provisioning

The grouped EC2 operator uses the complete SQL directory exported as `lib.fleetObserver` by [the locked Hydra input](../flake.nix). Do **not** install them a second time. For manual static or EKS audits only, the DBA must arrange a new ordinary `hydra_observer` login without role memberships, grant CONNECT on the seven intended databases, and confirm primary, database owner, history and permissions first. Provision only after both rosters exist, with no concurrent changes to roles, schemas or grants.

For each application database select its verified connection, then apply `fleet-observer.sql` once as the trusted schema owner, keeping `fleet-binding.sql` and `fleet-delivery.sql` alongside it from the same public Hydra package. Use `psql -Xw -1 -v ON_ERROR_STOP=1 -v fleet_observer=hydra_observer -v fleet_kind=KIND -d DATABASE -f FILE`. Set `KIND` to `source` for `source_a` and `source_b`, `ledger` for `ledger_a` and `ledger_b`, `journal` for `journal_a` and `journal_b`, or `managed` for `managed`. An existing schema or uncertain outcome requires investigation, never replacement. Test restricted reads on every database, denial of private tables and denial of writes. The operator rejects mixed cluster IDs and duplicate database OIDs in a sample. It does **not** persist physical OIDs as restore identities: logical restores may change database identities. Verify writer identity, physical lineage and restore authorization independently, including when every database was replaced together. A `snapshot` requires the observer login in a read-only transaction. Its counts, tokens and installation facts cover **one database**, not a globally atomic cut.

## Release audit

Fence submissions, let outstanding work finish, then quiesce writers and supervisors. Reestablish the [verified forward](#trusted-boot-and-database-access) on the installer. Compare the independently retained floor **before** advancing it. Run each check separately, stop on any refusal and retain the new verified floor off-host:

```sh
fleet verify
fleet checkpoint
fleet verify-released
fleet verify-settled
```

For a tracked managed fleet, `fleet audit` on an authenticated, current replica uses its own elected forward to checkpoint and require settlement. Stop its `watch` first. It does not prove every power transition complete. Compare the records against the original intent list including the two canaries; an empty or rolled-back history is not proof of delivery.

The observer gets counts and comparable digests, not request or result bytes. Low-entropy IDs may still be guessable. Check all three levels:

| Action | Required evidence |
| --- | --- |
| `fleet verify` | Compatible installation and [progress floor](#progress-floor), even with active jobs. |
| `fleet verify-released` | Also zero `unfinished` request generations, `held` operations and `unpaired` grants on both evaluator ledgers and `managed`. Held counts operations, not units. Errors or missing views do not mean zero. |
| `fleet verify-settled` | Also successful delivery of **every** registration. Two unreconciled triggers can coexist with all balances zero. Requires delivery views format **7** on all seven databases, distinct from the progress format. |

The [delivery validator](../modules/ec2/static_operator.py) (`require_delivery`) is specific to this demo. Check lane, enrollment, exact submission, report bytes, contiguous ordinals, cursor frontier, seal, Boolean `requiresAuthority: true`, selection and binding to the actual child. Transferred selections require matching ticket, prefix and winning successor; a later original report cannot replace the winner. Require one matching `ci.job/out` derivation and a successful, joined, retired build on the exact assignment chain, with consistent earlier retirements, claimant, actor, path, NAR metadata and closure digest. The floor must cover each registration and predecessor retirement. Retain original trigger evidence separately. Failed or cancelled work is not successful settlement. A fresh empty group can pass.

The audit does not authenticate a termination proof, release a grant, verify artifact bytes or certify arbitrary multi-job policies. It covers the two-report transfer used here, not every succession history. If a successful build still has charged evaluators follow [evaluation recovery and release](architecture.md#evaluation-recovery-and-release). Require independent signed recovery. An empty ledger is **not** a prerequisite for restoring controllers needed to finish the work.

## Backups and restore

Fence external writers, maintenance tools and supervisors. Preserve the original protocol, databases, artifacts, trusted inventory, role builds and backups. Verify machines and host keys out of band. Restore the original credentials, not newly generated ones.

**Prerequisites for every restore:** independently restore and boot the matching NixOS role generations first. `reinstall`, `restore-controllers` and `restore-services` all require a working `hydra-fleet-install describe` on each target. A blank application directory is not a blank AMI. `fleet install NAME` refuses completed state. Establish the [verified foreground database forward](#trusted-boot-and-database-access) again before these actions. Don't repeat bootstrap.

**Managed capacity binds the entire inventory, owner, SSH host pins and policy.** Even changing a controller pin can invalidate the journal for both supervisors. A new supervisor seed repairs neither a changed binding nor a missing application disk. If anything bound changes, do not resume capacity, repeat `track` or reset the journal. Fence the operators and reconcile separately; this guide does not authorize application-host replacement.

Keep `/var/lib/hydra-fleet-install` private: it contains credentials. Boot rebuilds `/run/hydra-fleet` from the installed snapshot, not a live database check. A rebooted worker is not automatically authorized.

- **All roles:** keep the entire installer state, signing keys, current progress, immutable records and separate database/cache backups. `fleet preflight` checks public role projections against the completed installation and fresh observations; it does not check every password. A batch install additionally performs credential checks. `fleet reinstall` reapplies the matching inputs and enables non-workers, without new journal provisioning, roster installation or worker registration.
- **Controllers only:** archive `completed.json`, current `progress.json`, `public.json`, `inputs/observer-password`, `inputs/ca.pem`, `inputs/password-control` and every controller's `inputs/staging-NAME` private key. Restore with trusted deployment and transport inputs (including `expected-account`, all host pins and the Patroni transport files where required). Use a separately authorized `identity`, not live service files. Restore the original writer route. Run `fleet restore-controllers`, then `fleet verify`. No worker or evaluator login, bootstrap password or artifact signer belongs in this subset.
- **Controllers and evaluators:** add `inputs/password-eval-a` and `inputs/password-eval-b`; run `fleet restore-services`, then `fleet verify`. This contacts no workers and does not reprovision journals. Restore execution separately before new work. A controller may show a terminal result from the ledger while a listener is unavailable; that is not a replacement for the evaluator journal.
- **Release compatibility:** all controller projections must agree except bounded polling cadence (`hydraExamples.controllerIntervalMs`, 250–60,000 ms). To change cadence, keep a peer available, quiesce the affected controller and its timer, switch only that generation, then preflight all booted roles. After compatible reinstall and verification check the actual running settings, peer reads and unchanged worker invocations. Reinstall alone need not change in-memory settings. Never delete role records to force a binary, source, credential, binding or history change.

## Termination evidence

[Read-only preflight](../modules/ec2/termination.py) for grouped workers, **not** automatic replacement or a Hydra termination token. Save the **complete** `admissions[workerName]` object from successful `fleet admissions` while the actor is admitted, idle and advertised. Not the envelope, nested inspection alone or `capacity.json`. Authenticate the instance, invocation and claimant independently. Protect the immutable record off-host. Each later invocation needs its own evidence. Do not reconstruct a lost binding from tags, IP, slot name or replacement identity.

**Evidence gap on readmission.** `fleet admissions` requires every worker running, idle and positively admitted. The [automatic loop](../modules/ec2/distributed.py) saves the actor and revision, **not** that complete inspection. A peer may be stopped or the new actor may receive work immediately. Before relying on termination recovery at cutover, arrange trusted capture and independent retention for **every** invocation before dispatch. This is not provided by `watch`. Without it, do not assume automatic readmission preserves this recovery option; on loss leave the charge intact.

A binding includes `account`, `region`, `instanceId`, `claimant`, `invocation` and `admission` (the actual full positive `inspect-managed-host-group` report). The [identity checks](../modules/ec2/host_identity.py) compare controller and worker projections and bracket inspection with pinned invocation checks. An ambiguous peer directory entry can block positive capture. A supplied account or file is not itself provider authentication.

At loss, on a trusted control machine with `ec2:DescribeInstances`, the installed scheduler, configuration and verified association, pipe a **fresh** inspection, not a reconciliation result. Set `CONFIG` to the matching `host-group.json` and `BINDING` to the saved individual record.

```sh
set -o pipefail
hydra-scheduler-postgres inspect-managed-host-group "$CONFIG" |
  nix run .#check-ec2-termination -- "$BINDING"
```

The preflight compares pool, histories, scope, claimant, address, directory revision and admission. The controller epoch may change. The worker must be charged, unreachable and without a live identity. It then requires exactly one matching owner and instance with state `terminated` (low byte 48). A replacement answering on the route, `stopped`, `shutting-down`, a missing instance, partial reply or API error fails closed. Save the request ID and observation. Independently recheck the exact request, generation, assignment, invocation, charge and provider evidence before any decision. On uncertainty leave the charge intact. Do not automate retirement or replan from this result.

## Low-level static operator

The experimental [static operator](../modules/ec2/static_operator.py) is separate from `fleet`. Use `nix run .#deploy-ec2 -- nixos-ha static DEPLOYMENT.json STATE ACTION` only for **already booted, compatible NixOS HA roles with one listener per journal**. It requires its own verified database route to port 5432, not the `fleet` port 15432 forward. The EC2 SSH adapter alone doesn't supply that route.

For pooled listeners or managed EC2 use `fleet` throughout, including restore. Never mix these paths. The `static` CLI requires exactly two evaluators, one per journal. Managed controllers also require `fleet_capacity.current` in their [gate timer](../modules/ec2/gate.nix) before advertisement. The four static DBA scripts below do not create that schema.

Supply the same private application SSH pins, identity, CA, literal no-newline `inputs/password-{control,worker,eval-a,eval-b}`, distinct `inputs/staging-NAME` per controller, `inputs/artifacts` for workers and independently retained `public.json` (`staging` maps each controller to a Nix public key, `artifact` is the output public key). For a fresh database, run `bootstrap` once with `admin-password` for the `hydra_admin` login (`CREATEDB CREATEROLE`); revoke temporary access and remove the password even on failure. The operator uses the configured writer with `verify-full`, not ambient connection settings. Follow the same preparation and receipt rules through `finalize`.

**Static only:** before first checkpoint, have an authorized DBA with access to all seven databases create a new unprivileged `hydra_observer`. Follow [observer provisioning](#observer-provisioning) for both journals, both sources, both ledgers and the managed database. Do not assume the former bootstrap login has privileges. Supply `inputs/observer-password`; require `checkpoint`, `verify`, `verify-settled` and protected backups. For `checkpoint`, `verify`, `verify-released`, `verify-settled` and `admission`, `--controller NAME` can select a pinned surviving controller; it doesn't change the database route. An admission still needs the live worker. **Not a survivor path:** `--controller NAME` on `register-initial` selects the renderer, but requires **every** controller reachable, inactive for the services below and configured with the identical installed policy.

**First admission in this interface only:** after `activate`, quiesce every gateway, scheduler and host-group timer/service. Require virgin progress, no work, prior admission, grants, directory entries or drain. Check installed non-reopening policies and `expected-account`. Start each worker manually without enabling it on boot. Authenticate its systemd `InvocationID` independently. Issue `register-initial --worker NAME --invocation ID` once per worker. The operator uses a private, one-command `allowReopen=true` copy scoped to `expectedWorker`; never install that as timer policy. Preserve each intent. An identical retry can confirm an already open gate, not reopen a closed one. After all confirmations allow elected advertisement while scheduling and ingress remain paused. Capture `admission --worker NAME` for each actor, advance the checkpoint and retain independent backups before enabling normal operation. This workflow cannot replace a worker.

The [role interface](../modules/nixos/static-role.nix) performs `credentials`, `journal` once per authority, `setup a` then `setup b` on one provisioner, [rendering](../modules/nixos/static-plan.nix) from both receipts and a new live observation, `config`, `roster` once and `enable` for non-workers. Receipt commands only read existing matches. Use the operator, not individual host commands, for ordering. It verifies role-specific private files, public trust and the matching live histories. Never restore a mismatched database by replaying provisioning.

## Retiring a grouped deployment

For separately approved teardown only: [fence submissions and redrive](#opening-ingress), stop consumption, account for in-flight messages and drain existing work. Quiesce the supervisors after resolving pending changes. Repeat the [release and settlement audit](#release-audit) and [independent signed recovery](#independent-cold-recovery). An unexplained charge, missing registration, failed delivery or uncertain operation blocks teardown. Preserve final histories, backups, records and anything needed for retry or rollback. Stop all supervisors and publishers. Review the destroy plan against the original isolated state and variables.

After retention approval, empty the [versioned cache bucket](../modules/terraform/binary-cache/main.tf), including noncurrent versions and delete markers, **before** destruction. Check final RDS snapshot settings or retained Patroni volumes. Account for operator machines, backups and storage separately. A stopped worker is not a terminated worker.
