# shellcheck shell=bash
# nix/apps.nix supplies the readonly bindings.
set -euo pipefail
umask 077

# Validate the entire request before even evaluating the inventory. The same
# parser checks the two standalone operators (including their fixture mode).
python3 -I "$EC2_CLI" "$@"
for arg in "$@"; do
  case "$arg" in -h*|--help) exit 0 ;; esac
done
profile=$1 command=$2 file=$3; shift 3
[[ -f "examples/$profile/main.tf" ]] || { echo 'Run from the repository root.' >&2; exit 1; }
HYDRA_SETTINGS=$(realpath -- "$file")
export HYDRA_SETTINGS

# Static indexes one listener per journal, independent of shared_evaluation.
layout_error() {
  echo "Expected a grouped $profile deployment." >&2
  if [[ $command == static ]]; then
    echo 'static requires exactly two evaluators; use fleet for pooled listeners.' >&2
  fi
  exit 1
}

# Validate one JSON value and give Nix the same input, not a path to reopen.
# Fleet installation still needs HYDRA_SETTINGS for its separate closure check.
deployment=$(jq -Rser --arg p "$profile" --arg cmd "$command" 'select(fromjson? |
  type == "object" and .profile == $p and (has("execution") | not) and
  (.static_fleet | type == "object" and length > 0) and
  ((has("shared_evaluation") | not) or (.shared_evaluation | type == "boolean")) and
  ($cmd != "static" or .static_fleet.evaluator.count == 2))' "$HYDRA_SETTINGS") || layout_error

# Do not feed a partial inventory to a writer if the evaluator exits nonzero.
# shellcheck disable=SC2016
inventory=$(HYDRA_DEPLOYMENT="$deployment" nix --extra-experimental-features 'nix-command flakes' \
  eval --impure --json --expr '
    let deployment = builtins.fromJSON (builtins.getEnv "HYDRA_DEPLOYMENT");
    in ((builtins.getFlake '"$NIX_FLAKE"').lib.mkStaticEc2 deployment).summary
  ')

# The summary preserves every pool (including the static listener count) but
# omits shared_evaluation when false. Check it before printing or dispatching.
HYDRA_DEPLOYMENT="$deployment" jq -se '
  ($ENV.HYDRA_DEPLOYMENT | fromjson) as $plan |
  length == 1 and (.[0] |
    type == "object" and .profile == $plan.profile and (has("execution") | not) and
    has("receiver_ipv4") == ($plan | has("receiver_ipv4")) and .receiver_ipv4 == $plan.receiver_ipv4 and
    .pools == $plan.static_fleet and (.pools.evaluator.count | IN(2,4,6,8)) and
    (if has("shared_evaluation") then .shared_evaluation else false end) == ($plan.shared_evaluation // false))' \
  <<< "$inventory" >/dev/null || layout_error

case "$command" in
  inventory) printf '%s\n' "$inventory" ;;
  fleet) exec "$FLEET_OPERATOR" "$@" <<< "$inventory" ;;
  static) exec "$STATIC_OPERATOR" "$@" <<< "$inventory" ;;
esac
