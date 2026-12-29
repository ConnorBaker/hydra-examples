# shellcheck shell=bash
# Private, node-free Kubernetes in the Nix build sandbox. No kubelet, cloud
# credentials, Helm repositories, existing kubeconfig or image pulls.
set -euo pipefail
[[ $PWD == "${NIX_BUILD_TOP:?only run this fixture in a Linux Nix sandbox}" && $EUID != 0 ]]
# Fixed test ports are safe only inside the builder's private network.
python3 -IB -c 'import socket; assert [name for _, name in socket.if_nameindex()] == ["lo"]'
umask 077
export GOMAXPROCS=1 HELM_DRIVER=secret NO_PROXY='*'
for profile in fixed elastic growth regular; do (
  mkdir "$profile"; cd "$profile"
  api=
  export HOME=$PWD KUBECONFIG=$PWD/config HYDRA_RECORD=$PWD/receipt.json
  openssl req -x509 -nodes -newkey rsa:2048 -keyout ca.key -out ca.crt -subj '/CN=Trial CA' -days 1 2>/dev/null
  for role in client server; do
    if [[ $role == client ]]; then
      dn='/CN=trial/O=system:masters'; echo 'extendedKeyUsage=clientAuth' >ext
    else
      dn='/CN=localhost'; printf 'subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' >ext
    fi
    openssl req -nodes -newkey rsa:2048 -keyout "$role.key" -out request -subj "$dn" 2>/dev/null
    openssl x509 -req -in request -CA ca.crt -CAkey ca.key -CAcreateserial -out "$role.crt" -extfile ext -days 1 2>/dev/null
  done
  openssl genrsa -out signing.key 2048 2>/dev/null
  etcd --name test --data-dir "$PWD/db" --listen-client-urls http://127.0.0.1:2379 --advertise-client-urls http://127.0.0.1:2379 \
    --listen-peer-urls http://127.0.0.1:2380 --initial-advertise-peer-urls http://127.0.0.1:2380 \
    --initial-cluster test=http://127.0.0.1:2380 >db.log 2>&1 & db=$!
  # shellcheck disable=SC2329 # Invoked by the EXIT trap.
  cleanup() {
    if (( $1 )); then tail -n 6 api.log db.log || :; fi
    if [[ -n ${api:-} ]]; then kill "$api" 2>/dev/null || :; wait "$api" || :; fi
    kill "$db" 2>/dev/null || :; wait "$db" || :
  }
  trap 'cleanup $?' EXIT
  curl -fs --retry-all-errors --retry 10 --retry-delay 1 http://127.0.0.1:2379/health >/dev/null
  kill -0 "$db"
  kube-apiserver --etcd-servers=http://127.0.0.1:2379 --bind-address=127.0.0.1 --advertise-address=192.0.2.11 \
    --client-ca-file=ca.crt --tls-cert-file=server.crt --tls-private-key-file=server.key --allow-privileged \
    --service-account-signing-key-file=signing.key --service-account-key-file=signing.key --service-account-issuer=https://localhost \
    --authorization-mode=Node,RBAC --anonymous-auth=false --service-cluster-ip-range=10.56.0.0/20 >api.log 2>&1 & api=$!
  kubectl config set-cluster trial --server=https://127.0.0.1:6443 --certificate-authority="$PWD/ca.crt"
  kubectl config set-credentials trial --client-certificate="$PWD/client.crt" --client-key="$PWD/client.key"
  kubectl config set-context trial --cluster=trial --user=trial
  kubectl config use-context trial
  curl -fs --retry-all-errors --retry 12 --retry-delay 1 --cacert ca.crt --cert client.crt --key client.key https://127.0.0.1:6443/readyz
  kill -0 "$api" "$db"
  kubectl create namespace hydra-fleet
  kubectl -n hydra-fleet create serviceaccount default
  timeout 240 python3 -IB "${trial:?}" "${operator:?}" "${budget:?}" "${profiles:?}" "$profile"
); done
touch "${out:?}"
