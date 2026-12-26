# shellcheck shell=bash
# image.nix supplies the readonly bindings.
set -euo pipefail
store="daemon?real=/host/nix/store"

prepare_store() {
  local deadline=$((SECONDS + 600))
  while [[ ! -S /nix/var/nix/daemon-socket/socket ]]; do
    (( SECONDS < deadline )) || { echo "Host Nix daemon socket did not appear." >&2; exit 1; }
    sleep 2
  done
  if [[ -n "$(nix-store --store "$store" --check-validity --print-invalid "$BASH_IN" "$COREUTILS_IN")" ]]; then
    nix copy --from https://cache.nixos.org --to "$store" "$BASH_IN" "$COREUTILS_IN" >&2
  fi
  for lane in "${JOBS[@]}"; do
    nix-instantiate --store "$store" --impure \
      --add-root "/var/lib/hydra-nix/hydra-$lane.drv" \
      "$SOURCES_DIR/$lane.nix" -A ci.job
  done
}

case "${1:-}" in
  sources-v2)
    jq -n --arg dir "$SOURCES_DIR" --argjson opts "$EVALUATION_ARGS" '
      {registration: "registration-v2", sources: {
        a: { source: ($dir + "/a.nix"), evaluationArgs: $opts },
        b: { source: ($dir + "/b.nix"), evaluationArgs: $opts }
      }}'
    ;;
  prepare-store)
    prepare_store >/dev/null
    ;;
  staging-cache)
    key="${HYDRA_STAGING_SIGNING_KEY:-/run/hydra-staging/signing-key}"
    [[ -r "$key" ]] || { echo "Missing staging signing key at $key" >&2; exit 1; }
    cache_dir=/tmp/staging-cache
    mkdir -p "$cache_dir"
    mapfile -t drvs < <(prepare_store)
    target="file://$cache_dir?secret-key=$key&compression=none"
    nix copy --derivation --from "$store" --to "$target" "${drvs[@]}"
    nix copy --from "$store" --to "$target" "$BASH_IN" "$COREUTILS_IN"
    exec nginx -e stderr -c "$STAGING_NGINX"
    ;;
  evaluator)
    exec hydra-evaluator-worker --serve-postgres "${HYDRA_EVALUATOR_CONFIG:-/run/hydra/evaluator/evaluator.json}" 0.0.0.0:20060
    ;;
  observe-fleet)
    shift
    exec /bin/bash "$OBSERVE" "$@"
    ;;
  bootstrap-fleet|bootstrap-fleet-shared-v1)
    # Validate the complete request before provisioning either journal.
    # Only an absent routing field denotes the original paired mode.
    request=$(jq -ces --arg command "$1" '
      if length != 1 or (.[0] | type) != "object" then error("Expected one bootstrap request") else .[0] end |
      if has("evaluationRouting") then
        if .evaluationRouting != "shared-v1" then error("Invalid evaluation routing")
        elif [.setup_a.host, .setup_a.port] != [.setup_b.host, .setup_b.port]
        then error("Shared evaluation requires one primary endpoint") else . end
      elif $command == "bootstrap-fleet-shared-v1" then error("Missing shared evaluation routing")
      else . end')
    work=/tmp/bootstrap
    mkdir -p "$work"
    printf '%s\n' "$request" > "$work/input.json"
    jq '.eval_a' "$work/input.json" > "$work/eval-a.json"
    jq '.eval_b' "$work/input.json" > "$work/eval-b.json"
    auth_a=$(hydra-evaluator-worker --provision-journal "$work/eval-a.json")
    auth_b=$(hydra-evaluator-worker --provision-journal "$work/eval-b.json")
    jq --arg a "$auth_a" '.setup_a | .rule.authority = $a' "$work/input.json" > "$work/setup-a.json"
    receipt_a=$(hydra-managed-warm-setup-postgres "$work/setup-a.json")
    printf '%s\n' "$receipt_a" > "$work/receipt-a.json"
    jq -e --slurpfile first "$work/receipt-a.json" --arg a "$auth_a" --arg b "$auth_b" '
      (if .evaluationRouting == "shared-v1" then $a else $b end) as $auth |
      .setup_b | .rule.authority = $auth |
      .existingManaged |= with_entries(
        .value as $path | .value = ($first[0] | getpath($path) // error("Missing group binding"))
      )' "$work/input.json" > "$work/setup-b.json"
    receipt_b=$(hydra-managed-warm-setup-postgres --attach-group "$work/setup-b.json")
    jq -n --arg a "$auth_a" --arg b "$auth_b" --argjson ra "$receipt_a" --argjson rb "$receipt_b" \
      '{ authorities: [$a, $b], receipt_a: $ra, receipt_b: $rb }'
    ;;
  install-rosters)
    work=/tmp/roster
    mkdir -p "$work"
    cat > "$work/input.json"
    # An interrupted stdin attachment must not issue partial DDL. Refuse
    # a read-only termination log *before* invoking any reconciler.
    input=$(sha256sum < "$work/input.json" | cut -d ' ' -f1)
    [[ $input == "$2" && -w /dev/termination-log ]]
    # Check the lane inputs and jq's exit status before issuing any DDL.
    # Only plan metadata goes through Bash; leave the reconciler's stdin at EOF.
    rows=$(jq -ers --argjson plan "$ROSTER_PLAN" '
      if length != 1 or (.[0] | type) != "object" then error("Expected one roster request") else .[0] end |
      if ($plan.lanes | type) != "array" or ($plan.steps | type) != "array"
      then error("Invalid roster plan") else . end |
      $plan.lanes[] as $lane |
      if (.[$lane] | type) != "object" then error("Missing roster configuration") else $plan.steps[] end |
      if (.flag | startswith("--install-")) and (.omit | type == "array" and all(.[]; type == "string"))
      then ([$lane, .flag] | @tsv) + "\t" + (.omit | tojson)
      else error("Invalid roster step") end' "$work/input.json")
    mapfile -t actions <<< "$rows"
    rendered=
    for action in "${actions[@]}"; do
      IFS=$'\t' read -r lane flag omit <<< "$action"
      # Consecutive steps with the same projection share the original file.
      if [[ $rendered != "$lane:$omit" ]]; then
        config="$work/succ-$lane.json"
        if [[ $omit == '[]' ]]; then config="$work/rec-$lane.json"; fi
        jq -e --arg l "$lane" --argjson omit "$omit" \
          '.[$l] | delpaths($omit | map([.]))' "$work/input.json" > "$config"
        rendered="$lane:$omit"
      fi
      hydra-evaluation-reconciler-postgres "$flag" "$config"
    done
    scopes=$(/bin/bash "$OBSERVE" roster | sha256sum | cut -d ' ' -f1)
    printf '%s:%s' "$input" "$scopes" > /dev/termination-log
    ;;
  recover-cache)
    trigger_id="${2:?Supply TRIGGER_ID}"
    mkdir -p /nix/store /nix/var/nix/db /tmp/recovery
    nix-store --store local --init
    cat > /tmp/recover-profile.json
    exec hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover-profile.json "$trigger_id"
    ;;
  *)
    echo "usage: hydra-fleet {sources-v2|prepare-store|staging-cache|evaluator|observe-fleet|bootstrap-fleet|bootstrap-fleet-shared-v1|install-rosters INPUT_SHA256|recover-cache TRIGGER_ID}" >&2
    exit 2
    ;;
esac
