# Deliver grouped triggers from Azure or Google Cloud

Choose **one** receiver per fleet: a managed [Azure Container Apps Job](../examples/azure/delivery/README.md) or [Google Cloud Run Job](../examples/gcp/delivery/README.md), or the [packaged timer](../nix/delivery.nix) on a dedicated trusted x86_64 Linux VM. Each uses the same batch processor and accepts only a complete, matching submission receipt. A job start is not a delivery receipt. Unlike Lambda these jobs poll; they do not receive pushed events. A five-minute schedule pulls at most three messages per execution. Protect against overlap and budget for retries and backlog. `cloud-delivery FILE` makes **one real pull**. It cannot dry-run, publish, listen or provision. Readers can submit work: deny builders, Pods and other tenants VM and metadata access. Live use needs separate approval.

## Bind the receiver to one workload

The commands below use the stock packages (`demo`). For a **fresh** custom installation, build the receiver from the same site flake and exact Nix workload as the fleet. Use the site's package in place of `.#cloud-delivery` or `recipes.packages.x86_64-linux.cloud-delivery`, or its image in place of `.#cloud-delivery-image`. The [runner](../modules/hydra/runner.py) reads the Hydra project from the packaged `workload.json`, **not** from a broker message, environment override, Google Cloud project ID or delivery file. The stock package has no site binding; never use it for a custom fleet.

Verify the complete workload against the original installation records and retain the package store path or published image digest with the approved delivery file. Use that **same** binding for the manual pull and all scheduled pulls. A custom job label does not change its physical lane. For example, if `index` maps to `b` in `catalog`, send `"lane":"b"` and look up the exact trigger at `POST /api/v1/jobsets/catalog/b/trigger/lookup` with only `triggerId` and `force`. Require the original epoch and run ID (`a`: 1–1000, `b`: 1001–2000). Stop on any discrepancy; do not switch projects or repurpose a queue.

## Before enabling

1. Keep delivery off through bootstrap, admission, two-lane canary, settlement and independent recovery. Confirm installed `wireHistory`, review and apply activation. Verify the gateway rejects foreign histories and forbids unrestricted submits. Never reuse queues, receivers or files across installations.
2. Follow [Service Bus](../examples/azure/fleet/queue.md) or [Pub/Sub](../examples/gcp/fleet/queue.md) for private networking, receiver attachment, roles and scopes. Match the user-assigned identity client UUID (Data Receiver on source queue) or service account email (Subscriber on source subscription, checked after metadata refresh). Verify the Pub/Sub agent can acknowledge and publish dead letters to a topic with its own subscription. Separate publishing and redrive. No connection strings, CLI sessions or keys.
3. Check metadata and TLS (namespace AMQP 5671 or `pubsub.googleapis.com` gRPC 443). Restrict Hydra egress to the private gateway (HTTPS 443, matching DNS certificate). RFC1918 DNS preflight cannot pin later connections. The wrapper provides Nix roots and clears proxy, emulator and credential overrides. Never disable verification.

On the authorized workstation, from the reviewed queue root (`record` fresh, private, outside Git):

```sh
set -euo pipefail
umask 077
tofu output -json delivery > "${record:?}/delivery.json"
jq -e 'type == "object"' "$record/delivery.json" >/dev/null
```

Stop on missing or `null`. Keep exactly six fields. Independently check `provider` (`azure` or `gcp`), `hostname` (DNS only), `history` (64 lowercase hex digits), `endpoint` (namespace hostname or project ID), `receiver` (UUID or email) and `source` (queue name or full subscription path) against deployment records. Only for the timer, transfer privately to the VM. Starting authorizes consumption; changing the output cannot stop it.

## Managed execution

After the checks above, **instead** of installing the VM units, use the matching managed job guide. Build on a trusted clean x86_64 Linux checkout with `nix build .#cloud-delivery-image` and publish the Docker archive to the private registry. Verify the digest, Linux amd64 architecture, unprivileged user and `/bin/cloud-delivery-job` entrypoint. Configure only the six public `DELIVERY_JSON` fields and an optional versioned `GATEWAY_CA_PEM` reference. Do not override platform identity variables. Start with the manual canary, check lookup and settlement, then separately authorize scheduling. Recheck the approved digest, private route, receiver identity and six delivery fields against the effective scheduled job. Disable scheduling and reconcile in-flight starts before withdrawing credentials. Never run the timer concurrently. With `record` private and unique, `repo` a reviewed dedicated private repository, and `REGISTRY_AUTH_FILE` already configured for a separate temporary publisher:

```bash
set -euo pipefail
umask 077
archive=$(nix build --no-link --print-out-paths .#cloud-delivery-image)
skopeo --policy "${policy:?}" copy --digestfile "$record/delivery.digest" "docker-archive:$archive" "docker://${repo:?}:${tag:?}"
image="$repo@$(cat "$record/delivery.digest")"
skopeo inspect --config "docker://$image" | jq -e '.os=="linux" and .architecture=="amd64" and .config.User=="65534:65534" and .config.Entrypoint==["/bin/cloud-delivery-job"]'
```

Independently verify provenance, registry identity and digest. Do not reuse any Hydra application or cache image here. Remove the temporary publisher access.

## Run once, then schedule

Install **without enabling**. On NixOS set `systemd.packages = [ recipes.packages.x86_64-linux.cloud-delivery ];` with the pinned `recipes` input and switch. Other hosts (Nix, systemd with `LoadCredential`), same locked checkout:

```sh
set -euo pipefail
package=$(nix build --no-update-lock-file --print-out-paths --out-link result-cloud-delivery .#cloud-delivery)
sudo nix-store --realise "$package" --add-root /var/lib/hydra-delivery
sudo install -m 0644 "$package"/lib/systemd/system/cloud-delivery.{service,timer} /etc/systemd/system/
```

For a private gateway CA use trusted PEM readable by the dynamic user. Set `systemd.services.cloud-delivery.environment.SSL_CERT_FILE = "/etc/roots.pem";` on NixOS (then switch) or `Environment=SSL_CERT_FILE=/etc/roots.pem` under `[Service]` via `sudo systemctl edit cloud-delivery.service` elsewhere. Run `sudo systemctl daemon-reload`; check neither unit is active or enabled. On either host run `sudo install -o root -g root -m 0600 "${record:?}/delivery.json" /etc/hydra-delivery.json`.

1. Separate authorized caller: replace the placeholder in `{"lane":"b","triggerId":"v2-<wireHistory>-queue-canary-1","force":false}`. Save exact bytes, lane, Boolean `force` and unique caller ID before publishing once as UTF-8 AMQP DATA or Pub/Sub data, never a JSON string or base64 wrapper.
2. Run `sudo systemctl start cloud-delivery.service`. Check service status, broker and [read-only lookup](architecture.md#follow-one-request) for that lane and intent. Independently confirm epoch, run ID, result and settlement **before scheduling or HTTP replay**. An empty pull proves neither delivery nor drain.
3. Only then, with approval, recheck the service’s `ExecStart` and delivery file against the canary. Add `systemd.timers.cloud-delivery.wantedBy = [ "timers.target" ];` and switch on NixOS, or run `sudo systemctl enable --now cloud-delivery.timer` elsewhere. Verify the timer is active. Monitor service failures, retries, expiry, oldest undelivered age and both backlogs. Throughput is bounded; size lock/ack deadlines for a full batch.

## Retry and stop

The [consumer](../examples/managed-ec2/cloud_delivery.py) uses [SQS checks](../examples/managed-ec2/grouped.py) on original bytes. Ack only after a complete durable HTTP 202 receipt for that lane from `https://HOST/api/v1/jobsets/PROJECT/{a,b}/trigger` for the installed Hydra project. Failed batches can still deliver messages. [Peek-Lock](https://learn.microsoft.com/en-us/azure/service-bus-messaging/message-transfers-locks-settlement) failures are abandoned; [Pub/Sub](https://cloud.google.com/pubsub/docs/pull-messages) failures stay unacknowledged. Lost replies or expired locks allow redelivery after success.

Drill mixed batches and dead-letter recovery on a disposable fleet. [Limits](../examples/managed-ec2/queue-policy.json): three per pull, five attempts configured; [Pub/Sub forwarding is best effort](https://cloud.google.com/pubsub/docs/dead-letter-topics). Isolate malformed or conflicting messages. Reconcile each intent with caller records and lookup before authorized redrive. Republish unchanged bytes, not dead-letter envelopes, to the original queue/topic only. Never invent IDs or change `force`.

Pause publishing and redrive. On **every** reader: `sudo systemctl stop cloud-delivery.timer` and remove `wantedBy` then switch on NixOS, or `sudo systemctl disable --now cloud-delivery.timer` elsewhere. Let active pulls finish; reconcile interruptions as uncertain writes. Revoke access, remove installed files and verify no readers remain before disabling or replacing infrastructure.
