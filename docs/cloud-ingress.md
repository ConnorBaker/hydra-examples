# Optional private HTTPS for grouped Azure and Google Cloud fleets

This is a separate release step, **not** installation. Keep clients, queue consumers and retries fenced. Don't rely on missing DNS or failed health checks to block traffic. Use an isolated private IPv4 network and trusted submitters; server TLS and source filtering don't authenticate a caller. No public frontend, public DNS or shared tenant. Use the [locked release](support.md); live operations require separate approval.

1. Match the deployment, control hosts or cluster and namespace UID, receipts and `wireHistory` with independent records. Verify the **internal** gateway, admissions, canary, replay, settlement, independent signed recovery and any capacity checks first. Don't edit the installation descriptor, checkpoints or receipts to enable ingress.
2. Choose an unused lowercase private FQDN (`host`), one canonical RFC1918 client network (prefer a dedicated `/32` unless using a managed delivery job, which requires its own exact private subnet, disjoint from nodes and Pods), and a linked **existing private DNS zone**. Check routing both ways, including same-region client access on GCP. Keep an independent client fence allowing only the verifier through rollout. Verify no broad VNet/VPC, peering or node rules bypass it.
3. Request a server certificate for that exact DNS SAN from your approved CA, SHA-256 or stronger throughout. Generate and retain the key in an approved secret facility. Use protected files outside the checkout: `chain` (PEM leaf first, then intermediates), `key` (matching unencrypted PEM) and `ca` (independent trust anchor). No tracing, command-line key **values**, logs, Nix inputs, VM metadata or Terraform state. Check identity, expiry and chain before staging; compare the leaf fingerprint on **each** endpoint after deployment.

For example, after generating the protected key, send only this CSR to your CA. Inspect the returned SAN and issuer before installing `chain`. Set `leaf` and `intermediates` to the corresponding separate certificate files for validation.

```bash
openssl req -new -key "$key" -subj "/CN=$host" -addext "subjectAltName=DNS:$host" -out "$csr"
openssl verify -purpose sslserver -verify_hostname "$host" -CAfile "$ca" -untrusted "$intermediates" "$leaf"
openssl x509 -in "$leaf" -noout -fingerprint -sha256 -dates -ext subjectAltName
```

## VM controllers

The VM roles already import [cloud-tls.nix](../modules/nixos/cloud-tls.nix) on **each controller** alongside [hydra-ingress](../modules/ec2/ingress.nix), also when `deployment.ingress = false`. The latter remains reachable over loopback. Use the default NixOS iptables backend. The TLS module enables the host firewall, rejects non-loopback TCP 8080 and 8082, and leaves the staging and writer services independent. Deny both cleartext ports in the cloud too. Permit staging 8081 only from authorized workers.

With `ingress = true`, review the private LB, controller-only backends, source rules and probe health independently:

| Provider | Client and firewall path | HTTPS GET `/api/v1/ready` probe (expect 200) |
| --- | --- | --- |
| [Azure](https://learn.microsoft.com/en-us/azure/load-balancer/load-balancer-floating-ip) | Internal Standard LB TCP 443 → controller NIC 8443, Floating IP **off**. Allow `client_cidr` to backend TCP 8443 after translation. This can also permit direct NIC access for those clients. | [AzureLoadBalancer](https://learn.microsoft.com/en-us/azure/load-balancer/load-balancer-custom-probe-overview) (`168.63.129.16/32`) to NIC TCP 8443. |
| [GCE](https://cloud.google.com/load-balancing/docs/internal) | Internal passthrough TCP 443 → `gateway_ip`:443. Allow `client_cidr` to that VIP on controllers. The module installs a local `/32` route on `lo` and binds the VIP, **not** the NIC IP. Check `ip -4 route show table local` and the return path. | [Google probes](https://cloud.google.com/load-balancing/docs/health-check-concepts) (`35.191.0.0/16`) to VIP TCP 443. |

A TCP probe alone tests only the socket. Probe sources may GET readiness without client SNI/Host. Clients must send the approved name. HAProxy forwards only to the [filtered adapter](../modules/ec2/ingress.py) at `127.0.0.1:8082`, with no proxy retries. Check `systemctl is-active hydra-ingress.service` and `curl --noproxy '*' -fsS http://127.0.0.1:8082/api/v1/ready` on each controller. Require `ready: true`.

After authorization, on each controller as root, with protected local files already delivered out of band, **first enable only** (use absolute paths):

```bash
set -eu
umask 077
install -d -m 0700 /var/lib/hydra-tls
cd /var/lib/hydra-tls
test ! -e enabled && test ! -e gateway.pem || exit 1
cat "$chain" >gateway.pem
printf '\n' >>gateway.pem
cat "$key" >>gateway.pem
chmod 0400 gateway.pem
touch enabled
systemctl start hydra-cloud-tls.service
systemctl is-active hydra-cloud-tls.service
```

The root-only marker persists across boots. Verify `ss -ltn`, the effective firewall, LB membership and every backend's health. A missing marker skips the listener; missing or invalid credentials must not expose plaintext. Rotate one drained controller at a time: stop the unit, atomically replace the protected PEM, restart and recheck.

## AKS or GKE

Use the fleet's verified `context` and **matching provider only**. A provider can ignore the other provider's annotation and default to a **public** LB. Require cloud policy denying public frontends before applying. Verify the controller can create the internal LB and security rules, a private subnet IP is available, NetworkPolicy is enforced and `gateway:8080` has Ready endpoints. Keep the gateway's default-deny and submitter policy (`albVpcCidr = null`); reserve `hydra.io/submitter=true` for authorized Pods. Restrict Secret readers, Pod creation, exec and logging; require Secret encryption at rest.

Render the [overlay](../modules/eks/cloud-ingress.nix) with both libraries from the public lock. Use `$control`, `$cloud`, `$record` and `$context` from the [installation guide](cloud-fleet.md#install-aks-or-gke). Verify the provider, control digest, hostname and client CIDR against the installation records; `site.ingress` must stay false. Review the JSON **before** authorizing a release. It contains no Secret.

```bash
set -euo pipefail
overlay="$record/gateway-tls.json"
SITE="$record/deployment.json" CLOUD="$cloud" IMAGE="$control" nix eval --impure --json --no-update-lock-file --expr '
  let repo = builtins.getFlake ("git+file://" + toString ./.);
      site = builtins.fromJSON (builtins.readFile (builtins.getEnv "SITE"));
      image = builtins.getEnv "IMAGE";
  in assert site.provider == builtins.getEnv "CLOUD" && site.profile == "kubernetes" && !site.ingress;
     assert repo.inputs.nixpkgs.lib.hasPrefix (site.repository + "@") image;
     import (repo.outPath + "/modules/eks/cloud-ingress.nix") {
       inherit (repo.inputs.nixpkgs) lib;
       inherit (repo.inputs.hydra.lib) groupedKubernetes;
       inherit (site) provider hostname;
       inherit image;
       clientCidr = site.client_cidr;
     }' > "$overlay"
```

Allow for the internal LB, two Pods (total requests 500m CPU and 1 GiB memory) and one extra Pod during rollout. **First release only:** verify no objects exist under these names. Use create, never apply over an existing resource. A partial create must be reconciled independently; do not retry the list blindly.

```bash
set -euo pipefail
k=(kubectl --context "$context" -n hydra-fleet)
"${k[@]}" create --dry-run=server -f "$overlay" -o yaml
"${k[@]}" create secret tls gateway-tls --cert="$chain" --key="$key"
"${k[@]}" create -f "$overlay"
"${k[@]}" rollout status deployment/gateway-tls --timeout=5m
"${k[@]}" get pods -l app.kubernetes.io/name=gateway-tls -o wide
"${k[@]}" get service gateway-tls -o yaml
```

Stop on any failure or unexpected mutation. Check two Ready replicas on distinct nodes and zones (spread is best effort), running the reviewed digest. Allow their DNS resolution and HTTP to `gateway:8080`. Only `/api/v1/` is proxied; **unlike the VM adapter**, enforce history and request policy at the trusted caller. Kubelet probes HTTPS readiness with Host but [does not verify certificates](https://kubernetes.io/docs/concepts/workloads/pods/probes/).

Require one private `status.loadBalancer.ingress[].ip`, the exact Service UID, network, internal annotation, TCP 443 → 8443, `loadBalancerSourceRanges` and matching Pod ingress policy. `externalTrafficPolicy: Local` preserves client IP; verify no SNAT, including GKE IP masquerading. Keep direct NodePort and Pod access fenced. Allow the provider's node probes on `spec.healthCheckNodePort`, **not** the Pod TLS port:

- [AKS internal](https://learn.microsoft.com/en-us/azure/aks/internal-lb): [HTTP `/healthz`](https://learn.microsoft.com/en-us/azure/aks/configure-load-balancer-standard) from AzureLoadBalancer.
- [GKE internal](https://cloud.google.com/kubernetes-engine/docs/concepts/service-load-balancer-parameters): check the [controller-managed rules](https://cloud.google.com/kubernetes-engine/docs/concepts/firewall-rules) for `35.191.0.0/16`, `130.211.0.0/22`, `209.85.152.0/22`, `209.85.204.0/22`. Don't hand-edit the LB.

Rotate through the approved Secret manager, then roll `deployment/gateway-tls`; nginx won't reload a mounted update automatically. Verify every replica again.

## Verify, publish, withdraw

Set `vip` to the independently confirmed private LB IPv4 (VM `gateway_ip` or live Service address). From the allowed verifier, before DNS (for a managed job use a short-lived trusted diagnostic workload on the exact dedicated execution subnet, not an ordinary VM on an Azure delegated subnet; remove it before enabling delivery):

```bash
set -eo pipefail
curl --noproxy '*' -fsS --max-time 10 --cacert "$ca" --resolve "$host:443:$vip" \
  "https://$host/api/v1/ready" | jq -e '.ready == true'
```

Require TLS failure with unrelated trust, rejection with a wrong Host, no service from an excluded source, no HTTP listener on 80 and no direct external gateway access. On VMs, check that an unsupported path never reaches the raw gateway. Never use `-k`. Recheck LB identity, private zone ID, links and absence of conflicting records or writers. After DNS approval, create **one** A record. If you provisioned a dedicated [Azure](../examples/azure/network/README.md#publish-last) or [Google](../examples/gcp/network/README.md#separate-dns-approval) network root, **use its `gateway_ip` input instead of the commands below**. That zone is the exact host and the record is at its apex. Review a plan that only adds this record. Do not remove it or change the address without a separate fenced withdrawal plan. Otherwise, for an existing private zone, use only the matching command:

```bash
# Azure: zoneId is the verified privateDnsZones resource ID, host = label.zone.
az rest --method put --uri "$zoneId/A/$label?api-version=2018-09-01" \
  --headers 'If-None-Match=*' Content-Type=application/json \
  --body "$(jq -cn --arg ip "$vip" '{properties:{ttl:60,aRecords:[{ipv4Address:$ip}]}}')"
```

```bash
# GCP: zone is the existing private managed zone name, not the DNS suffix.
gcloud dns record-sets create "$host." --project="$project" --zone="$zone" \
  --type=A --ttl=60 --rrdatas="$vip"
```

[Azure conditional creation](https://learn.microsoft.com/en-us/rest/api/dns/privatedns/record-sets/create-or-update) and [Cloud DNS create](https://cloud.google.com/sdk/gcloud/reference/dns/record-sets/create) are not adoption procedures. On conflict or uncertain reply, stop and reconcile. Save the record binding, VIP and resource UIDs privately. Require only that A answer inside the authorized network, no public record, and repeat the TLS check **without** `--resolve`. Run the fleet's approved end-to-end check before general access; never resubmit an uncertain write under a new identity.

**Rollback:** fence clients and retries first, reconcile in-flight requests, remove only the verified DNS record and wait for cached answers to expire before releasing the VIP. On **all** controllers remove `/var/lib/hydra-tls/enabled`, stop `hydra-cloud-tls.service` and withdraw the reviewed LB access. On Kubernetes verify UIDs, remove `service/gateway-tls` first while the cloud controller runs, verify LB/rule cleanup, then remove only the matching overlay objects and TLS Secret. Verify access closed, retire keys per policy and preserve the fleet, histories and recovery evidence. Don't reinstall on partial failure.
