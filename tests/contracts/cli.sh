# shellcheck shell=bash
# Only negative, local dispatch here. No invocation of test-terraform, not
# even for usage. Run from an empty directory, not an operator checkout.
set -euo pipefail
ec2=$1 eks=$2
refuse() {
  local expected=$1 message=$2 rc=0
  shift 2
  "$@" >out 2>err || rc=$?
  if [[ $rc != "$expected" || -s out ]] || ! grep -Fq "$message" err; then
    echo "Wrong refusal ($rc): $*" >&2
    cat out err >&2
    exit 1
  fi
}
refuse 2 'Usage: nix run .#deploy-eks-fleet' "$eks"
refuse 2 'Usage: nix run .#deploy-eks-fleet' "$eks" --context fixture
refuse 2 'Usage: nix run .#deploy-ec2' "$ec2"
refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" invalid smoke
for profile in managed-ec2 nixos-ha; do
  dir=.aws-local/$profile
  mkdir -p "examples/$profile" "$dir"
  touch "examples/$profile/main.tf"
  refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" "$profile" fleet file state
  # A fixed plan reaches dispatch. Either grouped marker, including false,
  # must block that same path before the fixed operator can write anything.
  jq -n --arg p "$profile" '{profile:$p,execution:"host",nodes:{execution:{ip:"host",role:"execution"}}}' >fixed
  cp fixed "$dir/deployment.json"
  refuse 2 'Usage: nix run .#deploy-ec2' "$ec2" "$profile" unknown
  for marker in '{shared_evaluation:false}' '{static_fleet:{}}'; do
    jq ". + $marker" fixed >"$dir/deployment.json"
    refuse 1 "Expected a fixed $profile deployment" "$ec2" "$profile" unknown
    [[ ! -e $dir/cache-signing-key ]]
  done
done
