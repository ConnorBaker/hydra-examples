# Pub/Sub delivery (managed VMs only)

For [managed execution](../delivery/README.md) follow that guide in place of VM attachment, timer and VM shutdown steps. The broker checks, canary, independent settlement, redrive and shutdown fences below still apply.

Use a fresh project and queue for one verified history. Follow the [delivery runbook](../../../docs/cloud-delivery.md) for approvals, the receiver, HTTPS checks and receipt reconciliation. These commands describe live operations, **not** the offline plan tests. Stop on errors or unexpected access.

## Before enabling delivery

- Set `PROJECT` to `site.project` (the Google project ID, **not** the Hydra project). Enable Pub/Sub and verify its [service agent](https://cloud.google.com/iam/docs/create-service-agents) before provisioning. The provisioner needs project lookup, service-account creation and Pub/Sub resource and IAM administration, including publish permission on the dead-letter topic.

  ```bash
  gcloud services enable pubsub.googleapis.com iam.googleapis.com --project="$PROJECT"
  NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
  gcloud workload-identity service-agents generate --service=pubsub.googleapis.com --project="$NUMBER"
  ```

  Manually generated service agents may lack their default role. Only if the returned identity and role match, have the project administrator restore the missing binding:

  ```bash
  gcloud projects add-iam-policy-binding "$PROJECT" --role=roles/pubsub.serviceAgent \
    --member="serviceAccount:service-$NUMBER@gcp-sa-pubsub.iam.gserviceaccount.com" --condition=None
  ```

- [queue.tf](queue.tf) owns the four resource policies, **not inherited access**. In IAM check effective permissions, including inherited roles and default service accounts. Reject public or broad access, extra publishers/subscribers, keys and untrusted impersonation. Enforce organization policies disabling user-managed key creation and upload. Only the Pub/Sub service agent may consume the source subscription and publish to the dead topic initially. No application principal gets dead-letter access.
- Use a dedicated private Compute Engine operator VM, independent of Hydra hosts, with a stable address inside `site.client_cidr`. Require [Private Google Access](https://cloud.google.com/vpc/docs/configure-private-google-access) and verify DNS and routing to the private Google APIs VIP for `pubsub.googleapis.com` over TLS, plus private HTTPS to `site.hostname`. This is not a network perimeter around the Pub/Sub API.

## Activate and verify

Keep publishers, pulls and redrive fenced. After both fleet canaries, independent recovery and verified private HTTPS and DNS, follow the [activation step](../../../docs/cloud-delivery.md#before-enabling) in the original managed fleet root. Set `site.sender` to a **separate** service account email. Check [IAM](https://cloud.google.com/pubsub/docs/access-control) after propagation: publisher only on the source topic for that sender, subscriber only on the source subscription for the receiver, alongside the forwarding agent.

The `delivery` output is null or absent **until activation**. Check its `endpoint` equals `PROJECT`; set `SOURCE` to `source` (`projects/PROJECT/subscriptions/delivery-NAME`) and `RECEIVER` to `receiver` (service account email). Set `TOPIC=${SOURCE##*/}` and `DEAD=${TOPIC}-dead` for either receiver. For Cloud Run continue in the [job guide](../delivery/README.md); the next commands are **VM only**. Set `VM` and `ZONE` for the operator VM. Attaching the account replaces its previous identity; authorize downtime first. Use [attached service account credentials](https://cloud.google.com/pubsub/docs/authentication) only, with no local ADC file, emulator or credential overrides.

```bash
TOPIC=${SOURCE##*/}
DEAD=${TOPIC}-dead
gcloud compute instances stop "$VM" --project="$PROJECT" --zone="$ZONE"
gcloud compute instances set-service-account "$VM" --project="$PROJECT" --zone="$ZONE" \
  --service-account="$RECEIVER" --scopes=cloud-platform
gcloud compute instances start "$VM" --project="$PROJECT" --zone="$ZONE"
gcloud pubsub subscriptions describe "$SOURCE" --project="$PROJECT"
gcloud pubsub subscriptions describe "$DEAD" --project="$PROJECT"
```

## Send and verify

Install the chosen receiver without starting or scheduling it. Verify effective identity and routing first. From the authorized sender, set `BODY` to the exact saved JSON including lane, then publish once:

```bash
gcloud pubsub topics publish "$TOPIC" --project="$PROJECT" --message="$BODY"
```

Run the receiver once, verify the exact durable receipt and settlement, then enable the timer or managed schedule only as authorized in the [runbook](../../../docs/cloud-delivery.md). A message ID proves neither receipt nor execution. Require independent durable acceptance before any HTTP replay. Check partial failures: at most three messages per pull, acknowledge successful receipts individually, leave unresolved intents for retry. Both subscriptions have a 180-second acknowledgment deadline, 10–180 second retry backoff and no idle expiry. Messages expire after **4 days** on the source or **14 days** on the dead subscription. Alert well before either limit.

## Dead letters and stopping

[Forwarding](https://cloud.google.com/pubsub/docs/dead-letter-topics) after five attempts is best effort: counts can reset, especially when the receiver is inactive. In [Cloud Monitoring](https://cloud.google.com/pubsub/docs/monitoring), check `subscription/dead_letter_message_count` by result and `subscription/oldest_unacked_message_age_by_region` on both subscriptions. For an investigation, freeze concurrent applies and obtain temporary approval for a dedicated reviewer (`REVIEWER=user:EMAIL`) on **only** the dead subscription. As IAM administrator:

```bash
gcloud pubsub subscriptions add-iam-policy-binding "$DEAD" --project="$PROJECT" \
  --member="$REVIEWER" --role=roles/pubsub.subscriber
```

As reviewer, pull privately without automatic acknowledgment:

```bash
gcloud pubsub subscriptions pull "$DEAD" --project="$PROJECT" --limit=1 --no-auto-ack --format=json
```

Check the forwarded source project, subscription, publish time and original body against the saved intent and durable records. An empty pull is inconclusive. Quarantine mismatches; never replay the wrapper. Only after reconciliation and approval may the sender retry the **identical** saved body using the publish command above. Preserve evidence and confirm durable resolution before the reviewer acknowledges just that item with its current `ACK_ID` (re-pull and recheck if expired):

```bash
gcloud pubsub subscriptions ack "$DEAD" --project="$PROJECT" --ack-ids="$ACK_ID"
```

Even on failure, have the administrator revoke the temporary grant and verify the managed policies again:

```bash
gcloud pubsub subscriptions remove-iam-policy-binding "$DEAD" --project="$PROJECT" \
  --member="$REVIEWER" --role=roles/pubsub.subscriber
```

To stop, fence publishers and redrive first. Reconcile both backlogs and in-flight work; stop receiver pulls (stop the dedicated VM as above if necessary). Review and apply `delivery=false`, `sender=""`, `history=""` in the same state, removing both application grants. Verify revocation after propagation. Keep the subscriptions, records and history intact; stopping does not pause retention or prove drain.
