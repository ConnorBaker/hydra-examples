# shellcheck shell=bash
# nix/apps.nix supplies the readonly bindings.
set -euo pipefail
umask 077

# Validate the entire request before even evaluating the inventory. The same
# parser checks the packaged fleet operator.
python3 -I "$EC2_CLI" "$@"
for arg in "$@"; do
  case "$arg" in -h*|--help) exit 0 ;; esac
done
profile=$1 command=$2 file=$3; shift 3
cloud='' renderer=mkStaticEc2
if [[ $profile == */* ]]; then
  cloud=${profile%/*} profile=${profile#*/}
  renderer=mkCloudFleet
fi
HYDRA_SETTINGS=$(realpath -- "$file")
export HYDRA_SETTINGS

layout_error() {
  echo "Expected a grouped $profile deployment." >&2
  exit 1
}

# Validate one JSON value and give Nix the same input, not a path to reopen.
# Fleet installation still needs HYDRA_SETTINGS for its separate closure check.
deployment=$(jq -Rser --arg p "$profile" --arg cloud "$cloud" --argjson workload "$HYDRA_VM_WORKLOAD" 'select(fromjson? |
  (if $p == "managed-ec2" then (if has("workload_project") then .workload_project else "demo" end) == ($workload.project // "demo") else (has("workload_project")|not) end) and
  type == "object" and .profile == $p and
  (if $cloud == "" then has("provider") | not else .provider == $cloud end) and (has("execution") | not) and
  (.static_fleet | type == "object" and length > 0) and
  ((has("shared_evaluation") | not) or (.shared_evaluation | type == "boolean")))' "$HYDRA_SETTINGS") || layout_error

# Do not feed a partial inventory to a writer if the evaluator exits nonzero.
# shellcheck disable=SC2016
inventory=$(HYDRA_DEPLOYMENT="$deployment" nix --extra-experimental-features 'nix-command flakes' \
  eval --impure --json --expr '
    let deployment = builtins.fromJSON (builtins.getEnv "HYDRA_DEPLOYMENT");
        workload = builtins.fromJSON (builtins.getEnv "HYDRA_VM_WORKLOAD");
    in if workload != null then ((builtins.getFlake '"$NIX_FLAKE"').lib.mkVmFleet { inherit deployment workload; }).summary
    else ((builtins.getFlake '"$NIX_FLAKE"').lib.'"$renderer"' deployment).summary
  ')

# The summary preserves every pool (including the static listener count) but
# omits shared_evaluation when false. Check it before printing or dispatching.
HYDRA_DEPLOYMENT="$deployment" jq -se --argjson workload "$HYDRA_VM_WORKLOAD" '
  ($ENV.HYDRA_DEPLOYMENT | fromjson) as $plan |
  length == 1 and (.[0] |
    (if $workload == null then has("workload")|not else .workload == $workload end) and type == "object" and .profile == $plan.profile and (has("execution") | not) and
    has("receiver_ipv4") == ($plan | has("receiver_ipv4")) and .receiver_ipv4 == $plan.receiver_ipv4 and
    .provider == $plan.provider and .account == $plan.account and
    (if $plan.provider then .cache == $plan.cache and .image == $plan.image else true end) and
    .pools == $plan.static_fleet and (.pools.evaluator.count | IN(2,4,6,8)) and
    (if has("shared_evaluation") then .shared_evaluation else false end) == ($plan.shared_evaluation // false))' \
  <<< "$inventory" >/dev/null || layout_error

case "$command" in
  inventory) printf '%s\n' "$inventory" ;;
  fleet) exec "$FLEET_OPERATOR" "$@" <<< "$inventory" ;;
esac
