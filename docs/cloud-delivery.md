# Deliver grouped triggers from Azure or Google Cloud

`cloud-delivery FILE` performs **one real pull** from one reviewed installation. It is not a dry run, producer, listener or provisioning tool. Run only the [packaged executable](../nix/delivery.nix) on a dedicated, trusted x86_64 Linux admin VM outside the fleet. A queue reader can submit work to the private gateway. Do not let builders, Pods or other tenants use this VM or its metadata service. Live operations need separate approval.

## Before enabling

1. Keep delivery off through bootstrap, admission, the two-lane canary, settlement and independent recovery. After confirming the installed `wireHistory`, review and apply the provider's activation plan. Verify the restricted gateway rejects a foreign history and exposes no unrestricted submit path. Do **not** reuse a queue, receiver or delivery file across installations.
2. Attach the output's receiver to the VM. In Azure, attach the **user-assigned managed identity** matching the client UUID, with Azure Service Bus Data Receiver on the source queue. In Compute Engine, attach the named service account with Pub/Sub Subscriber on the source subscription and a VM access scope allowing Pub/Sub. The consumer checks the attached account email after refreshing metadata credentials, before pulling. Separately check the Pub/Sub service agent can acknowledge there and publish to the dead-letter topic, which needs its own subscription. Keep publishing and redrive authority separate. No connection strings, CLI sessions or key files.
3. Verify metadata access and provider DNS/routing: TLS to the Service Bus namespace (AMQP 5671) or `pubsub.googleapis.com` (gRPC 443). Use the provider's private network controls. Allow HTTPS 443 to **only the verified private gateway** for Hydra. Enforce this with egress rules: the consumer checks RFC1918 DNS answers before pulling, but a DNS check cannot pin later connections. Require a certificate covering that exact DNS name. The wrapper supplies Nix CA roots and drops inherited proxy, emulator and credential settings. For a private gateway CA set `SSL_CERT_FILE` to a trusted readable PEM bundle; never disable verification.

On the authorized infrastructure workstation, from the reviewed queue root, save the output outside Git in a fresh private record directory:

```sh
set -euo pipefail
umask 077
tofu output -json delivery > "${record:?}/delivery.json"
jq -e 'type == "object"' "$record/delivery.json" >/dev/null
```

Missing or `null` means **do not start**. Independently compare all six fields with the deployment record: `provider` (`azure` or `gcp`), `hostname` (DNS name only), `history` (64 lowercase hex digits), `endpoint` (`demo.servicebus.windows.net`, `demo.z1.servicebus.azure.net` or project ID), `receiver` (client UUID or service account email) and `source` (queue name or `projects/PROJECT/subscriptions/NAME`). Installing this reviewed, enabled output and starting the service authorizes consumption. The consumer does not read infrastructure state or learn of later changes.

## Run once, then schedule

Transfer the verified file privately to the admin VM. From the same locked checkout there, with `record` pointing to that directory, build and retain the package and install the file as root:

```sh
set -euo pipefail
package=$(nix build --no-update-lock-file --print-out-paths --out-link result-cloud-delivery .#cloud-delivery)
sudo mkdir -p /opt
sudo nix-store --realise "$package" --add-root /opt/hydra-delivery
sudo install -o root -g root -m 0600 "${record:?}/delivery.json" /etc/hydra-delivery.json
```

Install these root-owned units in `/etc/systemd/system/`. The optional CA bundle must be readable by the dynamic user. Do not enable the timer yet.

```ini
# cloud-delivery.service
[Unit]
Description=Deliver one grouped trigger batch
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
DynamicUser=yes
LoadCredential=delivery:/etc/hydra-delivery.json
# Environment=SSL_CERT_FILE=/etc/hydra-gateway-roots.pem
ExecStart=/opt/hydra-delivery/bin/cloud-delivery %d/delivery
TimeoutStartSec=120
```

```ini
# cloud-delivery.timer
[Unit]
Description=Poll the grouped trigger source

[Timer]
OnBootSec=30s
OnUnitInactiveSec=15s
AccuracySec=1s

[Install]
WantedBy=timers.target
```

Have a separate authorized caller retain the exact bytes, lane, Boolean `force` and unique caller ID **before** publishing. Replace the placeholder in this UTF-8 JSON; use AMQP DATA or Pub/Sub message data, not a JSON string or a base64 wrapper:

```json
{"lane":"b","triggerId":"v2-<wireHistory>-queue-canary-1","force":false}
```

Run `sudo systemctl daemon-reload` then `sudo systemctl start cloud-delivery.service`. Check the broker, the service status and the [read-only lookup](architecture.md#follow-one-request) for the exact lane and intent. Verify the epoch, run ID, result and settlement independently **before** any HTTP replay. A successful empty pull proves neither delivery nor an empty backlog. Once verified, `sudo systemctl enable --now cloud-delivery.timer`. Monitor service failures, oldest undelivered age, retries, expiration and both source and dead-letter backlogs. Throughput is intentionally bounded; size the lock/ack deadline to cover the full batch.

## Retry and stop

The [consumer](../examples/managed-ec2/cloud_delivery.py) passes the original bytes to the [same admission and receipt checks](../examples/managed-ec2/grouped.py) as SQS. The only destination is `https://HOST/api/v1/jobsets/demo/{a,b}/trigger`. Only a complete durable HTTP 202 receipt for that lane permits completion or acknowledgment. A failed invocation can already have delivered some messages. [Service Bus Peek-Lock](https://learn.microsoft.com/en-us/azure/service-bus-messaging/message-transfers-locks-settlement) failures are abandoned; [Pub/Sub pulls](https://cloud.google.com/pubsub/docs/pull-messages) leave failures unacknowledged. Lost replies and expired locks allow redelivery, including after a successful submission.

Exercise a mixed batch and dead-letter recovery separately on a disposable fleet. [Policy](../examples/managed-ec2/queue-policy.json): up to three messages, five attempts configured; [Pub/Sub forwarding is best effort](https://cloud.google.com/pubsub/docs/dead-letter-topics). Isolate malformed or conflicting messages. Reconcile each original intent against caller records and lookup before authorized redrive. Recover the original payload, not the Pub/Sub dead-letter envelope. Republish unchanged bytes to the original queue/topic only; never invent a new ID or change `force` to resolve an uncertain reply.

To fence consumption, pause publishers and redrive, then `sudo systemctl disable --now cloud-delivery.timer` on **every** reader. Let active services finish; reconcile interruptions as uncertain writes. Revoke access, remove installed files and verify no consumers remain before disabling or replacing infrastructure. Changing the infrastructure output alone does not stop an installed timer.
