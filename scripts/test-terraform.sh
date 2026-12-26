# shellcheck shell=bash
# nix/apps.nix supplies the readonly bindings.
set -euo pipefail
cache_dir="${TF_PLUGIN_CACHE_DIR:-$PWD/.aws-local/tf-plugin-cache}"
mkdir -p "$cache_dir"
export TF_PLUGIN_CACHE_DIR="$cache_dir"
export TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE=true

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
for dir in examples/nixos-ha examples/managed-ec2 examples/eks-fleet modules/terraform/nixos-ec2; do
  echo "=== $dir ==="
  tofu -chdir="$dir" init -backend=false -input=false -upgrade=false
  tofu -chdir="$dir" validate
  if [[ $dir == examples/nixos-ha || $dir == examples/managed-ec2 ]]; then
    if ! tofu -chdir="$dir" test -json -verbose > "$scratch/plan"; then
      jq -r 'select(.type == "diagnostic" or .type == "test_run") | .["@message"], (.diagnostic.detail // empty)' "$scratch/plan" >&2
      exit 1
    fi
    jq -r 'select(.type == "test_summary") | .["@message"]' "$scratch/plan"
    jq -s 'map(select(.test_plan and (.["@testrun"] | startswith("static_"))) |
      {key: .["@testrun"], value: .test_plan.output_changes.deployment.after}) | from_entries' "$scratch/plan" > "$scratch/inventories"
    # shellcheck disable=SC2016
    HYDRA_PLANS="$scratch/inventories" nix --extra-experimental-features 'nix-command flakes' eval --impure --json --expr '
      import '"$EC2_PLAN"' {
        inherit ((builtins.getFlake '"$NIX_FLAKE"').lib) mkStaticEc2;
        plans = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_PLANS"));
      }
    ' > "$scratch/checked"
    jq -e 'def systems($n): length == $n
        and all(.[]; test("^/nix/store/[a-z0-9]{32}-nixos-system-.*[.]drv$"))
        and ([.[]] | unique | length) == $n;
      (if .summary.profile == "nixos-ha" then 12 else 9 end) as $n |
      (.systems | systems($n)) and (.compact | systems($n - 1))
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
    # Run the packaged operator in an isolated directory. Neither
    # inventory nor a rejected fixed install may touch real state.
    (
      profile=${dir#examples/}
      cd "$scratch"
      mkdir -p "$dir" ".aws-local/$profile"
      touch "$dir/main.tf"
      jq '.deployment' checked > ".aws-local/$profile/deployment.json"
      "$DEPLOY_EC2" "$profile" inventory ".aws-local/$profile/deployment.json" > rendered
      jq -e --slurpfile result rendered '.summary == $result[0]' checked >/dev/null
      # Pass the packaged static entry point the *same* inventory.
      # Missing host trust must fail before any network operation.
      mkdir -m 700 "state-$profile"
      install -m 600 /dev/null "state-$profile/identity"
      printf '%s\n' 'not-in-inventory ssh-ed25519 synthetic' > "state-$profile/known_hosts"
      chmod 600 "state-$profile/known_hosts"
      if "$DEPLOY_EC2" "$profile" static ".aws-local/$profile/deployment.json" "state-$profile" verify 2>error; then exit 1; fi
      grep -Fq 'invalid SSH host pins' error
      # Full argument list must reach the very same trust guard.
      if "$DEPLOY_EC2" "$profile" static ".aws-local/$profile/deployment.json" "state-$profile" \
          register-initial --controller control1 --worker worker1 --invocation aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 2>error; then exit 1; fi
      grep -Fq 'invalid SSH host pins' error
      if "$DEPLOY_EC2" "$profile" credentials 2>error; then exit 1; fi
      grep -q 'Grouped plans require fleet' error
      if "$DEPLOY_EC2" "$profile" fleet ".aws-local/$profile/deployment.json" "state-$profile" install control1 2>error; then exit 1; fi
      grep -Fq 'invalid SSH host pins' error
      mkdir -m 700 "new-$profile"
      "$DEPLOY_EC2" "$profile" fleet ".aws-local/$profile/deployment.json" "new-$profile" credentials
      test -s "new-$profile/inputs/artifacts"
      if "$DEPLOY_EC2" "$profile" fleet ".aws-local/$profile/deployment.json" "new-$profile" credentials 2>error; then exit 1; fi
      grep -Fq 'empty operator state' error
      test ! -e ".aws-local/$profile/cache-signing-key"
      echo "$profile: both grouped inventories, negative binding checks and fixed installer guard passed"
    )
  else
    tofu -chdir="$dir" test
  fi
done
echo "=== tflint ==="
tflint --recursive --config "$PWD/.tflint.hcl"
