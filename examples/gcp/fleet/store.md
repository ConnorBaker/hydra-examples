# Private Cloud Storage cache

Use a dedicated project, **fresh state** and an unused, [valid bucket name](https://cloud.google.com/storage/docs/buckets#naming)
`hydra-<site name>-cache`.
`deployment.cache` reports the bucket, project (`account`), writer and reader
service account emails; `tenant` is empty. No keys or signing material go in
OpenTofu. The regional bucket uses Google-managed encryption at rest.

## Before planning

- Enable Cloud Storage, IAM and Cloud Resource Manager APIs; for GKE also
  enable IAM Service Account Credentials. The provisioner needs bucket and
  service account management, IAM binding access, `storage.buckets.getIpFilter`,
  `storage.buckets.setIpFilter` and `orgpolicy.policy.get`.
- Require the administrator to enforce
  [`constraints/storage.secureHttpTransport`](https://cloud.google.com/storage/docs/org-policy-constraints)
  **directly on the project** before provisioning. Wait for propagation. The
  provider reads the project policy, not inherited policy. A missing or disabled
  policy blocks the plan; the recipe does not change project policy.
- Run OpenTofu from the private admin `/32` in the named VPC, not Cloud Shell.
  The [bucket IP filter](https://cloud.google.com/storage/docs/ip-filtering-overview)
  permits only that source, the deployment subnet and the independent reader /32 or GKE Pod range
  in that VPC. Use Private Google Access, private DNS and HTTPS to Google APIs
  without a public proxy. Check the source address after any translation.
- Review inherited IAM, default project grants, bucket IAM, impersonation and
  network exemptions. Only trusted publishers get the writer (custom bucket-scoped get/create only;
  the provisioner must be allowed to manage that role). Only independent
  receivers get the reader (bucket Object Viewer). Neither gets project roles here.
  Do not let untrusted code use the metadata server or the publisher mount.

## Authorize the cache

The VM receives the worker service account with `cloud-platform` scope. Use only the
reader on the independent receiver. On GKE, the [KSA annotations](https://cloud.google.com/kubernetes-engine/docs/how-to/workload-identity)
map `hydra-cache-writer` and `hydra-cache-reader` to the respective emails. Require the default metadata identity to return the expected service-account email on every refresh, including after token renewal; stop if the provider returns a different identifier. Allow
[metadata egress](https://cloud.google.com/kubernetes-engine/docs/how-to/network-policy)
(`169.254.169.254/32`, TCP 80 and 8080) from the trusted cache Pods. Restrict Pod creation
and service-account use across all clusters sharing the project identity pool.

Before starting the [gateway](../../../docs/cloud-fleet.md#prepare-the-signed-cache),
seed once from a trusted provisioner with temporary creation access:

```bash
set -euo pipefail
bucket=$(jq -er '.cache.bucket' "$record/deployment.json")
printf 'StoreDir: /nix/store\n' | gcloud storage cp --if-generation-match=0 - "gs://$bucket/cache/nix-cache-info"
```

Object versioning is enabled with no automatic expiry of old versions. [Soft delete](https://cloud.google.com/storage/docs/soft-delete) preserves replaced and
deleted generations for 30 days. Budget for those bytes and operations. Keep independent
backups. OpenTofu does not force-empty the live bucket on retirement.
