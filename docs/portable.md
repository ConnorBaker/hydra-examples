# One scheduled build on two hosts

Start with [Azure](../examples/azure/README.md) or [Google Cloud](../examples/gcp/README.md). Pick **one** new VM pair or Kubernetes cluster. Use the same reviewed checkout and [lock](../flake.lock) for both hosts. No cloud operation is authorized by these instructions. Review placement, administrative access, costs and teardown first.

The two machines run [Hydra's two-host example](https://github.com/ConnorBaker/hydra/tree/ad5e5220f5a84dde7cd0cbfcdbaf73dbe7c65920/examples/two-hosts). Hydra provisions the identities, evaluates `demo/hello`, schedules the selected output and builds it on the worker. The [bundle](../nix/packages.nix) contains the stock initializer, evaluator, realization worker and a scheduler-enabled web launcher. No database server, cloud API credentials, bucket or external worker controller is needed.

| Host | Listener | Allowed source |
| --- | --- | --- |
| `controller` | UI 3003 and gateway 8093 | Loopback only |
| `controller` | Launch authority 18075 | Worker |
| `worker` | Evaluator 18060 and builder 18070 | Controller |

**Trust boundary:** private RFC1918 IPv4, trusted single-tenant hosts and operators only. Peer RPC is cleartext and these addresses do not authenticate a peer. Use an isolated network or protected tunnel. The greeting uses Nix built-ins and trusts synchronous successful returns. Never substitute arbitrary jobs or untrusted sources. This is not the [AWS grouped fleet](architecture.md): no HA, elastic capacity, signed remote cache or recovery from lost state. A successful build does not imply a released slot.

## Virtual machines

After reviewing the provider outputs, verify SSH host keys independently. On **both** Ubuntu machines install [multi-user Nix](https://nixos.org/download/#nix-install-linux) from an approved source, enable `nix-command flakes` and verify the daemon. Use regular users authorized to build. Keep the hosts private. Use a trusted x86_64 Linux builder with sufficient disk and memory; a cold build includes Lean and the web server.

From the [repository root](../README.md) on the builder, set `provider` to `azure` or `gcp` and `os_user` to your VM username. Read the outputs from the reviewed backend/workspace (if separate, copy the two verified addresses instead). Require noninteractive SSH with Nix on PATH, pinned hosts and a trusted signing key for locally built paths on the receiving daemons. Sign the closure with that key per your site's Nix policy before copying. Do not disable signature checks. The noninteractive SSH command must find both `nix` and `nix-daemon` for `ssh-ng`. On Ubuntu, configure the system SSH session PATH to include the Nix default profile if only interactive logins work.

```sh
set -euo pipefail
hosts=$(tofu -chdir="examples/${provider:?}" output -json hosts)
controller=$(jq -er .controller <<< "$hosts")
worker=$(jq -er .worker <<< "$hosts")
bundle=$(nix build --no-update-lock-file --out-link result-two-hosts --print-out-paths .#two-hosts)
printf 'Use this store path on both VMs: %s\n' "$bundle"
```

```sh
set -euo pipefail
export NIX_SSHOPTS="-o StrictHostKeyChecking=yes"
for ip in "$controller" "$worker"; do
  ssh -o StrictHostKeyChecking=yes "${os_user:?}@$ip" 'command -v nix && command -v nix-daemon && nix --store daemon store info'
  nix copy --to "ssh-ng://$os_user@$ip" "$bundle"
done
ssh -NT -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:3003:127.0.0.1:3003 "$os_user@$controller"
```

Leave the tunnel up. Alternatively build the **same locked checkout** on each VM as a regular user. Verify matching `bundle` paths. In a login shell on each machine, set `bundle` to the exact path, then root it once with `nix-store --realise "$bundle" --add-root "$HOME/hydra-tools"`. In two SSH terminals per host run `export PATH="$HOME/hydra-tools/bin:$PATH"`. Continue at [start Hydra](#start-hydra).

## Kubernetes

Use a fresh dedicated AKS or GKE Standard cluster with enforced NetworkPolicy and two schedulable amd64 Linux nodes. No other tenants, mutating sidecars, additive allow policies, public ingress or Services. Restrict namespace access including `exec`, `port-forward`, secrets, Pod creation and label changes to trusted operators. Set the **verified** `KUBECONFIG` and `context` per the provider guide in each local terminal.

Build on x86_64 Linux from the repository root. Use an existing private registry. Set `repo` to a fully qualified repository without a tag, `tag` to a fresh unique tag and `record` to a private absolute directory outside Git. Authenticate `skopeo` for push. Set `policy` to an absolute path to a reviewed [containers policy](https://github.com/containers/image/blob/main/docs/containers-policy.json.5.md) permitting the local Docker archive. Do not disable policy checks. Set `registry` to the approved registry host (with a dot or explicit port), independently of `repo`. Supply `pull_config` separately: a protected Docker config JSON containing **only** a short-lived, read-only credential for this repository. Do not give Pods the push identity or a credential-helper stub.

```sh
set -euo pipefail
umask 077
[[ ${registry:?} == *.* || $registry == *:* ]]
[[ ${repo:?} == "$registry/"* ]]
archive=$(nix build --no-update-lock-file --out-link result-two-hosts-image --print-out-paths .#two-hosts-image)
skopeo --policy "${policy:?}" copy --digestfile "${record:?}/image.digest" "docker-archive:$archive" "docker://${repo:?}:${tag:?}"
image="$repo@$(cat "$record/image.digest")"
helm template demo examples/two-hosts --namespace hydra-demo --set-string image="$image" > "$record/hosts.yaml"
```

Review the digest and [rendered resources](../examples/two-hosts/templates/hosts.yaml). Two **bare Pods**, not replicated Deployments, each own one private Nix store and ephemeral SQLite state. There is no host socket, privileged container or mounted API token. The [image](../examples/two-hosts/image.nix) runs a single-user Nix daemon without sandboxing or substituters, for the fixed built-in job only. Pod loss ends the example. Do not use rolling updates, reinstall into the same namespace or replay a setup command after losing its reply.

Create only after approval. Stop if the namespace already exists. The `k` array is a shell convenience; repeat its definition for each new terminal.

```sh
set -euo pipefail
: "${KUBECONFIG:?}" "${record:?}" "${pull_config:?}"
k=(kubectl --context "${context:?}" --namespace hydra-demo)
"${k[@]}" create namespace hydra-demo
"${k[@]}" create --dry-run=server -f "$record/hosts.yaml"
"${k[@]}" create secret generic hydra-pull --type=kubernetes.io/dockerconfigjson \
  --from-file=".dockerconfigjson=$pull_config"
"${k[@]}" create -f "$record/hosts.yaml"
"${k[@]}" wait --for=condition=Ready pod/controller pod/worker --timeout=10m
"${k[@]}" get pods -o wide
"${k[@]}" get networkpolicy -o yaml
```

Check distinct nodes, actual image digests, Pod UIDs and private IPv4 addresses. **Ready means only that the local store responds.** Use the two Pod IPs, not node IPs or service names. In separate terminals open two shells on each Pod: `"${k[@]}" exec -it controller -- /bin/bash` or `"${k[@]}" exec -it worker -- /bin/bash`. Once the controller starts, keep `"${k[@]}" port-forward --address 127.0.0.1 pod/controller 3003:3003` running locally.

## Start Hydra

In each of the four **remote** Bash shells, set `controller` and `worker` to the two verified addresses, then run:

```sh
set -eu
umask 077
d="$HOME/hydra-state"
nix --store daemon store info
```

Use a fresh, nonexistent `$d` per host, shared by the two terminals on that host. Run these blocks in order. Retain the printed identities privately and paste only the exact requested line into each `read`. Leave each service running. Do not retry a failed initializer over existing state.

1. **Worker, terminal 1** — copy the `hydra-journal-v1:…` line.

```sh
set -eu
hydra-init-two-hosts evaluator "$d"
hydra-evaluator-worker "$d/evaluator.json" "$worker:18060"
```

2. **Controller, terminal 1** — supply that journal line, then start the UI and scheduler.

```sh
set -eu
read -r journal </dev/tty
hydra-init-two-hosts controller "$d" "$worker" "$journal"
hydra "$d/deployment.json"
```

3. **Controller, terminal 2** — wait for `http://127.0.0.1:3003/jobset/demo/hello` to load through the tunnel. Do not submit yet. Copy the two printed values together, in order.

```sh
set -eu
hydra-init-two-hosts authority "$d"
hydra-realization-worker --serve-named-authority "$d/authority.json" "$controller:18075"
```

4. **Worker, terminal 2** — supply the history and scope on one line.

```sh
set -eu
read -r history scope </dev/tty
hydra-init-two-hosts worker "$d" "$controller" "$history" "$scope"
hydra-realization-worker "$d/worker.json" "$worker:18070"
```

## Check the result and stop

In **Machine status**, check that claimant `19` answers. Evaluate `demo/hello` once. Require a successful evaluation and `greeting` build, claimant `19` and a reported output path. In a separate worker shell, verify that path and its contents before garbage collection:

```sh
set -euo pipefail
read -r out </dev/tty
nix-store --store daemon --verify-path "$out"
printf 'Hello from Hydra!\n' | cmp - "$out/greeting.txt"
```

Stop submitting, wait for work to settle and retain the result and identities. An interruption can strand a charged slot; do not reset the ledger to clear it. Stop the web launcher first, then the other processes and tunnels. With VMs, retain the exact paths and both private state directories, including SQLite sidecars. A restart uses only the four service commands, **not** the initializers.

For Pods, check the original UIDs and namespace again. After approval, `"${k[@]}" delete namespace hydra-demo` destroys both stores and histories. Revoke temporary access, review removal of registry artifacts and follow the [Azure](../examples/azure/README.md#retire) or [GCP](../examples/gcp/README.md#retire) infrastructure retirement steps. Deleting the Pods alone does not stop cloud charges.
