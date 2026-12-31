# shellcheck shell=bash
# Packaged dispatch, before provider calls or local state. Run in an empty
# directory; never invoke test-terraform (not even for usage).
set -euo pipefail
ec2=$1 eks=$2 termination=$3
unexpected() { echo "${FUNCNAME[1]}" >>calls; return 91; }
nix() { unexpected; }
tofu() { unexpected; }
kubectl() { unexpected; }
aws() { unexpected; }
export -f unexpected nix tofu kubectl aws
refuse() {
  local expected=$1 message=$2 rc=0
  shift 2
  "$@" >out 2>err || rc=$?
  if [[ $rc != "$expected" || -s out || -e calls || -e .aws-local || -e state ]] || ! grep -Fq "$message" err; then
    echo "Wrong refusal ($rc): $*" >&2
    cat out err >&2
    exit 1
  fi
}
for app in "$ec2" "$eks"; do
  "$app" --help >out 2>err
  [[ -s out && ! -s err && ! -e calls ]]
  if [[ $app == "$eks" ]]; then
    grep -Fq '[--root DIR]' out
    grep -Fq 'inspect-assignment --lane {a|b} --trigger-id ID' out
    if grep -Eq 'replan-|--claimant|--vanished-pod-uid|--fallback' out; then exit 1; fi
  fi
done
# Bind no-argument usage to the same three exported programs on every builder.
check_usage() {
  refuse 2 "$2" timeout --kill-after=2s 20s "$1"
  IFS= read -r first <err
  [[ $first == "$2"* ]]
  printf '%s: %s\n' "$1" "$first"
}
check_usage "$ec2" 'Usage: nix run .#deploy-ec2'
check_usage "$eks" 'Usage: nix run .#deploy-eks-fleet'
check_usage "$termination" 'usage: check-ec2-termination'
refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" invalid inventory file
for profile in managed-ec2 nixos-ha; do
  mkdir -p "examples/$profile"
  touch "examples/$profile/main.tf"
  for command in unknown fetch ssh tunnel credentials install rds-bootstrap smoke cache-verify; do
    refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" "$profile" "$command"
  done
  # A real repository and a readable plan must not move invalid syntax
  # past dispatch or allow a fixed or null layout into the operator.
  layout=$(jq -nc --arg p "$profile" '{profile:$p,
    static_fleet:{control:{count:2},evaluator:{count:2},worker:{count:2}}}')
  echo "$layout" >file
  for args in 'fleet file state' 'fleet file state install' 'fleet file state smoke' \
              'static file state verify --cont peer' 'static file state verify --controller x --controller y'; do
    read -ra words <<< "$args"
    refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" "$profile" "${words[@]}"
  done
  refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" "$profile" static file state bootstrap
  for invalid in '.execution = null' '.execution = "ip"' '.static_fleet = null' '.static_fleet = false' \
                 '.static_fleet = {}' 'del(.static_fleet) | .shared_evaluation = false' '.shared_evaluation = null'; do
    jq "$invalid" <<< "$layout" >file
    refuse 1 'Expected a grouped' "$ec2" "$profile" inventory file
    refuse 1 'Expected a grouped' "$ec2" "$profile" fleet file state credentials
  done
done

mkdir -p examples/eks-fleet
touch examples/eks-fleet/main.tf
usage='Usage: nix run .#deploy-eks-fleet'
refuse 2 "$usage" "$eks" --context
refuse 2 "$usage" "$eks" --context fixture
refuse 2 "$usage" "$eks" --context --state-dir state status
op=("$eks" --context fixture --state-dir state)
refuse 2 "$usage" "${op[@]}" unknown
refuse 2 "$usage" "$eks" --context fixture --root examples/eks-fleet status
refuse 2 "$usage" "${op[@]}" --root '' status
refuse 2 "$usage" "${op[@]}" status --root examples/eks-fleet
refuse 2 'at most one --root' "${op[@]}" --root one --root two status
refuse 1 'main.tf' "${op[@]}" --root . status
refuse 1 'main.tf' "${op[@]}" --cloud azure --root absent status
refuse 2 "$usage" "${op[@]}" --project other status
refuse 2 'at most one --context' "${op[@]}" --context other status
refuse 2 'at most one --state-dir' "${op[@]}" --state-dir state status
refuse 2 "$usage" "${op[@]}" status --ur https://example.invalid
refuse 2 "$usage" "${op[@]}" status --port 65536
for url in -h file http://host https:// https://host/path https://host:65536 https://host:0 'https://host?x'; do
  refuse 2 "$usage" "${op[@]}" status --url "$url"
done
refuse 2 "$usage" "${op[@]}" status --url https://example.invalid --port 3000
refuse 2 "$usage" "${op[@]}" smoke --signing-key path --port 3000 --url https://example.invalid
refuse 2 "$usage" "${op[@]}" smoke --signing-key ''
refuse 2 "$usage" "${op[@]}" inspect-assignment --lane c --trigger-id id
refuse 2 'at most one --lane' "${op[@]}" inspect-assignment --lane a --lane b --trigger-id id
# Previously valid writes must fail at dispatch, before even reading provider state.
assignment=(--lane b --trigger-id id)
refuse 2 "$usage" "${op[@]}" replan-unused "${assignment[@]}" --claimant 1301
refuse 2 "$usage" "${op[@]}" replan-lost "${assignment[@]}" --claimant 1301 --vanished-pod-uid original
refuse 2 "$usage" "${op[@]}" replan-quiesced "${assignment[@]}" --claimant 1301 --fallback 1702
for flag in --claimant --vanished-pod-uid --fallback; do
  refuse 2 "$usage" "${op[@]}" inspect-assignment "${assignment[@]}" "$flag" 1301
done
image="example.invalid/hydra@sha256:$(printf '%064d' 0)"
refuse 2 "$usage" "${op[@]}" --cloud foreign status
refuse 2 "$usage" "$eks" --context fixture --cloud azure status
refuse 2 "$usage" "${op[@]}" --cloud gcp smoke --signing-key key
refuse 2 "$usage" "${op[@]}" --cloud gcp rds-bootstrap --image "$image"
refuse 2 "$usage" "${op[@]}" db-bootstrap --image "$image"
refuse 1 'distinct digests' "${op[@]}" install --image "$image" --worker-image "$image" --signing-key path
install=("${op[@]}" install --image "$image" --worker-image "${image%0}1" --signing-key path)
refuse 2 'cannot adopt legacy workloads' "${install[@]}" --adopt-legacy
refuse 2 "$usage" "${install[@]}" --cache-image "${image%0}2"
refuse 2 "$usage" "${op[@]}" --cloud azure install --image "$image" --worker-image "${image%0}1" --signing-key path
refuse 1 'distinct digest' "${op[@]}" --cloud gcp install --image "$image" --worker-image "${image%0}1" --cache-image "$image" --signing-key path
refuse 2 'Legacy password repair' "${op[@]}" rds-bootstrap --image "$image" --repair-legacy-passwords
refuse 2 'at most one --stop-after-roster' "${install[@]}" --stop-after-roster --stop-after-roster
refuse 1 'Supply --staging-public-key' "${install[@]}" --staging-cache-url https://example.invalid
refuse 2 "$usage" "${install[@]}" --staging-ca path
refuse 1 'must be an immutable digest' "${op[@]}" smoke --signing-key path --image tag
