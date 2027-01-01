# shellcheck shell=bash
# nix/apps.nix supplies the readonly bindings.
set -euo pipefail
readonly EC2_TESTS="$RECIPE_SOURCE/tests/ec2"
readonly EC2_PYTHON="$RECIPE_SOURCE/modules/ec2:$RECIPE_SOURCE/modules/hydra:$RECIPE_SOURCE/examples/ec2-receiver"
umask 077
scratch=$(mktemp -d)
scratch=$(realpath -e -- "$scratch")
trap 'rm -rf -- "$scratch"' EXIT
cache_dir=${TF_PLUGIN_CACHE_DIR:-$scratch/plugins}
mkdir -p -- "$cache_dir"
TF_PLUGIN_CACHE_DIR=$(realpath -e -- "$cache_dir")
export TF_PLUGIN_CACHE_DIR TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE=true
if [[ -n ${TF_CLI_CONFIG_FILE:-} ]]; then
  TF_CLI_CONFIG_FILE=$(realpath -e -- "$TF_CLI_CONFIG_FILE")
fi
# Use the same source as the Nix evaluators. Never open a caller's roots,
# local state, variable files or generated Lambda archives.
unset TF_DATA_DIR TF_WORKSPACE TF_CLI_ARGS TF_CLI_ARGS_init TF_CLI_ARGS_validate TF_CLI_ARGS_test
cp -R -- "$RECIPE_SOURCE" "$scratch/source"
chmod -R u+w "$scratch/source"
cd "$scratch/source"

# List lazy system and assertion keys once. Force one key per process so
# Nix can release the entire module graph before evaluating the next host.
check_vms() {
  local -x HYDRA_PLANS="$scratch/$1" HYDRA_FIELD='' HYDRA_KEY=''
  # shellcheck disable=SC2016
  local -a evaluate=(nix --extra-experimental-features 'nix-command flakes' eval --impure --json --expr '
    let
      repo = builtins.getFlake '"$NIX_FLAKE"';
      vm = builtins.getFlake '"$VM_FLAKE"';
      plans = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_PLANS"));
      result = if plans ? provider then import '"$EC2_TESTS/cloud-vm.nix"' {
        inherit repo vm; plan = plans; split = true;
      } else import '"$EC2_TESTS/plan.nix"' {
        inherit (repo.inputs.nixpkgs) lib;
        inherit (vm.lib) mkStaticEc2;
        inherit (repo.lib) mkEc2Receiver;
        inherit plans; split = true;
      };
      fields = if plans ? provider then { inherit (result) systems; }
        else { inherit (result) systems compact checks proxies; };
      field = builtins.getEnv "HYDRA_FIELD";
      key = builtins.getEnv "HYDRA_KEY";
    in if field == "" then {
      jobs = builtins.mapAttrs (_: builtins.attrNames) fields;
      base = removeAttrs result (builtins.attrNames fields);
    } else { ${field}.${key} = result.${field}.${key}; }')
  "${evaluate[@]}" > "$scratch/parts"
  jq -er '.jobs | to_entries[] | .key as $f | .value[] | [$f, .] | @tsv' "$scratch/parts" > "$scratch/tasks"
  while read -r HYDRA_FIELD HYDRA_KEY; do
    "${evaluate[@]}" </dev/null >> "$scratch/parts"
  done < "$scratch/tasks"
  jq -es '.[0].jobs as $jobs | reduce .[1:][] as $part (.[0].base; . * $part) |
    select(. as $r | $jobs | to_entries | all(.[]; .value == ($r[.key] | keys))) |
    select(all(.checks[]?; . == true)) | del(.checks) |
    select(all(.systems, (.compact // empty);
      all(.[]; test("^/nix/store/[a-z0-9]{32}-nixos-system-.*[.]drv$")) and ([.[]] | unique | length) == length))' \
    "$scratch/parts" > "$scratch/checked"
  PYTHONPATH="$EC2_PYTHON" python3 -BPs "$EC2_TESTS/test_canary.py" "$scratch/checked"
}

for dir in examples/azure/network examples/gcp/network examples/azure/fleet examples/gcp/fleet examples/azure/delivery examples/gcp/delivery examples/nixos-ha examples/managed-ec2 examples/eks-fleet examples/eks-fleet/dns modules/terraform/nixos-ec2; do
  echo "=== $dir ==="
  tofu -chdir="$dir" init -backend=false -input=false -upgrade=false
  tofu -chdir="$dir" validate
  echo "Validated: $dir"
  flags=(-json)
  if [[ $dir == examples/nixos-ha || $dir == examples/managed-ec2 || $dir == examples/*/fleet || $dir == examples/*/delivery ]]; then flags+=(-verbose); fi
  if ! tofu -chdir="$dir" test "${flags[@]}" > "$scratch/plan"; then
    jq -r 'select(.type == "diagnostic" or .type == "test_run") | .["@message"], (.diagnostic.detail // empty)' "$scratch/plan" >&2
    exit 1
  fi
  # Keep discovery, per-case status and result, not verbose plans or a human summary.
  suites='["plan.tftest.hcl"]'
  if [[ $dir == examples/nixos-ha || $dir == examples/managed-ec2 ]]; then
    suites='["plan.tftest.hcl","shared.tftest.hcl"]'
  fi
  jq -c 'select(.test_abstract or .test_run or .test_summary) | {(.type): .[.type]}' "$scratch/plan" |
    jq -ces --argjson suites "$suites" -f "$EC2_TESTS/../results.jq"
  provider=${dir#examples/}; provider=${provider%/*}
  if [[ $dir == examples/*/delivery ]]; then
    jq -es --slurpfile expected "$scratch/$provider-delivery" '
      [.[] | select(.test_plan and (.["@testrun"]|startswith("manual"))) |
        .test_plan.resource_changes[].change.after | .. | objects | select(.name?=="DELIVERY_JSON") | .value|fromjson]
      == $expected and ($expected|length)==1' "$scratch/plan" >/dev/null
  elif [[ $dir == examples/*/fleet ]]; then
    jq -ce 'select(.test_plan and .["@testrun"]=="dispatch") | .test_plan.output_changes.delivery.after | select(type=="object")' \
      "$scratch/plan" > "$scratch/$provider-delivery"
    extra=one_regular_pool
    if [[ $dir == examples/gcp/fleet ]]; then extra=three_pools; fi
    for run in ha managed kubernetes warm_and_growing fixed_services custom_pools "$extra"; do
      jq -ce --arg run "$run" 'select(.test_plan and .["@testrun"] == $run) | .test_plan.output_changes.deployment.after' "$scratch/plan" > "$scratch/vms"
      if [[ $run != ha && $run != managed ]]; then
        # shellcheck disable=SC2016
        HYDRA_PLANS="$scratch/vms" nix --extra-experimental-features 'nix-command flakes' eval --impure --json --expr '
          let repo = builtins.getFlake '"$NIX_FLAKE"'; in import '"$EC2_TESTS/../eks/cloud.nix"' {
            inherit repo; plan = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_PLANS"));
          }' > "$scratch/pods"
        jq -er '"\(.provider): \(.items | length) objects including private ingress, peak \(.requests.cpuMillis)m CPU, \(.requests.pods) Pods"' "$scratch/pods"
        continue
      fi
      check_vms vms
      jq -er '(.systems|length) as $n | select($n == (if .summary.profile=="managed" then 9 else 12 end)) |
        "\(.summary.provider) \(.summary.profile): \($n) VM systems and both receiver modes passed"' "$scratch/checked"
    done
  elif [[ $dir == examples/nixos-ha || $dir == examples/managed-ec2 ]]; then
    jq -s 'map(select(.test_plan and (.["@testrun"] | startswith("static_") or . == "activated_group")) |
      if [.test_plan.resource_changes[] | select(.type == "aws_lb_target_group") |
          .change.after | [.port, .health_check[0].path]] != [[8082, "/api/v1/ready"]]
      then error("ALB must target the filtered gateway and its readiness check") end |
      {key: .["@testrun"], value: .test_plan.output_changes.deployment.after}) | from_entries' "$scratch/plan" > "$scratch/inventories"
    check_vms inventories
    jq -e '(if .summary.profile == "nixos-ha" then 12 else 9 end) as $n |
      (.systems | length) == $n and (.compact | length) == ($n - 1)
      and ((.systems | keys) - (.compact | keys) == ["control3"])' "$scratch/checked" >/dev/null
    jq -r '.proxies.worker' "$scratch/checked" > "$scratch/worker.cfg"
    haproxy -c -f "$scratch/worker.cfg"
    grep -Fq 'bind 127.0.0.1:18081' "$scratch/worker.cfg"
    jq -r '.proxies.control' "$scratch/checked" > "$scratch/control.cfg"
    haproxy -c -f "$scratch/control.cfg"
    for port in 20060 20061; do grep -Fq "bind 127.0.0.1:$port" "$scratch/control.cfg"; done
    if [[ $dir == examples/nixos-ha ]]; then
      for cfg in "$scratch/control.cfg" "$scratch/worker.cfg"; do
        grep -Fq 'bind 127.0.0.1:5432' "$cfg"
        grep -Fq 'option httpchk GET /primary' "$cfg"
        [[ $(grep -Fc 'check port 8008' "$cfg") == 3 ]]
      done
    elif grep -q registry_writer "$scratch/worker.cfg"; then
      exit 1
    fi
    # Exercise the packaged commands away from any real operator inputs.
    # Invalid layouts must fail before creating credentials.
    (
      profile=${dir#examples/}
      cd "$scratch"
      mkdir -p "$dir"
      touch "$dir/main.tf"
      settings="$profile.json"
      jq '.deployment' checked > "$settings"
      "$DEPLOY_EC2" "$profile" inventory "$settings" > rendered
      jq -e --slurpfile result rendered '.summary == $result[0]' checked >/dev/null
      # Missing host trust must fail before any network operation.
      mkdir -m 700 "state-$profile"
      install -m 600 /dev/null "state-$profile/identity"
      printf '%s\n' 'not-in-inventory ssh-ed25519 synthetic' > "state-$profile/known_hosts"
      chmod 600 "state-$profile/known_hosts"
      # The retired static entry point must not reach credentials or SSH.
      if "$DEPLOY_EC2" "$profile" static "$settings" "state-$profile" verify >rejected 2>error; then exit 1; fi
      test ! -s rejected
      grep -Fq 'Usage: nix run .#deploy-ec2' error
      if [[ $profile == nixos-ha ]]; then
        # Test the two-listener plan with the same production operator as the pooled plan.
        jq --slurpfile pooled "$settings" '.static_direct | .nodes |= with_entries(
          .key as $host | .value += ($pooled[0].nodes[$host] | {instance_id,root_volume}))' inventories >direct.json
        if "$DEPLOY_EC2" "$profile" fleet direct.json "state-$profile" first-start >rejected 2>error; then exit 1; fi
        test ! -s rejected
        grep -Fq 'invalid SSH host pins' error
      fi
      # Pooled listeners on both profiles must still reach the real fleet operator.
      if "$DEPLOY_EC2" "$profile" fleet "$settings" "state-$profile" install control1 2>error; then exit 1; fi
      grep -Fq 'invalid SSH host pins' error
      # The retired top-level command cannot be a fallback for fleet.
      if "$DEPLOY_EC2" "$profile" credentials >rejected 2>error; then exit 1; fi
      test ! -s rejected
      grep -Fq 'Usage: nix run .#deploy-ec2' error
      mkdir -m 700 "new-$profile"
      shopt -s nullglob dotglob
      for invalid in '.static_fleet = null' 'del(.static_fleet)' '.execution = null' '.execution = "10.42.0.20"'; do
        jq "$invalid" "$settings" > invalid.json
        if "$DEPLOY_EC2" "$profile" inventory invalid.json >rejected 2>error; then exit 1; fi
        [[ ! -s rejected && -s error ]]
        if "$DEPLOY_EC2" "$profile" fleet invalid.json "new-$profile" credentials >rejected 2>error; then exit 1; fi
        [[ ! -s rejected && -s error ]]
        files=("new-$profile"/*)
        [[ -d new-$profile && ${#files[@]} == 0 ]]
      done
      "$DEPLOY_EC2" "$profile" fleet "$settings" "new-$profile" credentials
      test -s "new-$profile/inputs/artifacts"
      if "$DEPLOY_EC2" "$profile" fleet "$settings" "new-$profile" credentials 2>error; then exit 1; fi
      grep -Fq 'empty operator state' error
      test ! -e ".aws-local/$profile"
      echo "$profile: grouped inventory, trust guards and layout refusals passed"
    )
  fi
done
echo "=== independent module caller ==="
bash "$EC2_TESTS/../module-consumer.sh"
echo "=== tflint ==="
tflint --recursive --config "$PWD/.tflint.hcl"
