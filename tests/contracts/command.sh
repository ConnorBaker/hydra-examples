# shellcheck shell=bash
# Packaged EC2 command, synthetic inputs only. Do not run real Nix or AWS.
set -euo pipefail
export operator=$1
mkdir 'path with spaces'
cd 'path with spaces'
mkdir -p examples/{managed-ec2,nixos-ha} 'operator state'
chmod 700 'operator state'
touch examples/{managed-ec2,nixos-ha}/main.tf
plan='plan with spaces.json'
invoke() { "$operator" "$profile" "$1" "$plan" "${@:2}"; }

nix() {
  [[ $3 == eval && $0 == "$operator" && $HYDRA_SETTINGS == "$PWD/plan with spaces.json" &&
     $HYDRA_DEPLOYMENT == "$expected_plan" && ${!#} == *'builtins.getEnv "HYDRA_DEPLOYMENT"'* &&
     ${!#} != *HYDRA_SETTINGS* && ${!#} == *'.lib.mkStaticEc2 deployment).summary'* ]] || return 60
  echo inventory >>calls
  # Capture both installed wrappers from the deployer's readonly bindings.
  printf '%s\n' "$FLEET_OPERATOR" "$STATIC_OPERATOR" >operators
  printf '%s' "$mock_summary" # No hosts: the real operators must reject this via stdin.
  return "${eval_status:-0}"
}
export -f nix

check_handoff() {
  local rc=0 change changed expected="Expected a grouped $profile deployment."
  : >calls
  invoke "$@" >out 2>err || rc=$?
  [[ $(<calls) == inventory ]]
  if [[ $1 == inventory ]]; then
    [[ $rc == 0 && $(<out) == "$mock_summary" && ! -s err ]]
  else
    [[ $rc == 1 && ! -s out ]]
    grep -Fq 'operator failed (KeyError)' err
  fi

  # A failed evaluator that emitted a JSON value is not an inventory.
  # Do not start even the local operator or report its error instead.
  : >calls
  rc=0
  eval_status=71 invoke "$@" >out 2>err || rc=$?
  [[ $rc == 71 && ! -s out && ! -s err && $(<calls) == inventory ]]

  if [[ $1 == static ]]; then
    expected+=$'\nstatic requires exactly two evaluators; use fleet for pooled listeners.'
  fi
  # shellcheck disable=SC2016 # $other is a jq argument.
  for change in 'empty' '., .' 'del(.profile)' '.profile = $other' 'del(.pools.evaluator.count)' \
                '.receiver_ipv4 = "10.42.0.101"' '.receiver_ipv4 = null' \
                '.pools.evaluator.count = 6' '.shared_evaluation |= not' '.execution = null'; do
    changed=$(jq -c --arg other "$other" "$change" <<< "$mock_summary")
    : >calls
    rc=0
    mock_summary=$changed invoke "$@" >out 2>err || rc=$?
    [[ $rc == 1 && ! -s out && $(<calls) == inventory && $(<err) == "$expected" ]]
  done
}

export mock_summary expected_plan
for profile in managed-ec2 nixos-ha; do
  if [[ $profile == managed-ec2 ]]; then
    other=nixos-ha count=4 shared=false
  else
    other=managed-ec2 count=2 shared=true
  fi
  expected_plan=$(jq -n --arg p "$profile" --argjson n "$count" --argjson shared "$shared" '
    {profile:$p, shared_evaluation:$shared, static_fleet:{control:{count:2},evaluator:{count:$n},worker:{count:2}}}')
  printf '%s\n' "$expected_plan" >"$plan"
  mock_summary=$(jq -c '{profile, pools:.static_fleet} +
    (if .shared_evaluation then {shared_evaluation} else {} end)' "$plan")
  check_handoff inventory
  check_handoff fleet 'operator state' verify
  if [[ $profile == nixos-ha ]]; then check_handoff static 'operator state' verify; fi
done
while read -r app; do
  "$app" --help >out 2>err
  [[ ! -s err ]]
  grep -Fq 'state' out
  if grep -Fq '{ec2' out; then exit 1; fi
done <operators
[[ ! -e .aws-local && -z $(ls -A 'operator state') ]]
echo 'Refused incomplete, ambiguous and mismatched inventories and failed evaluations'
