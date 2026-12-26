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

# Unlike the original combined command, a staged writer is single-use.
# Verify the bytes actually received (including the final newline) before
# opening either journal or invoking setup. Do not re-render B in the image.
staged_request() {
  local digest
  [[ $# == 2 && $2 =~ ^[0-9a-f]{64}$ ]] || return 1
  digest=$(sha256sum < "$work/input.json" | cut -d ' ' -f1) || return 1
  [[ $digest == "$2" ]] || { echo 'Incomplete bootstrap request.' >&2; return 1; }
  jq --stream -cse -f "$FLEET_OBJECT" "$work/input.json" >/dev/null || return 1
  jq -es --arg command "$1" '
    def setup($lane):
      .jobset == $lane and .rule.profile == ("lane-" + $lane) and
      .source.service == ("source_" + $lane) and .ledger.service == ("ledger_" + $lane) and
      .managed.service == "managed" and (.host | type == "string" and length > 0) and
      (.port | type == "number" and . > 0 and . <= 65535 and . == floor);
    length == 1 and (.[0] | type == "object" and
      if $command == "bootstrap-fleet-a-v1" then
        .eval_a.postgresJournal.service == "journal_a" and .eval_b.postgresJournal.service == "journal_b" and
        (.setup_a | setup("a") and (.rule | has("authority") and .authority == null)) and
        (.setup_b | setup("b") and (.rule | has("authority") and .authority == null))
      else
        setup("b") and (.rule.authority | test("^hydra-journal-v1:[0-9a-f]{64}\\z")) and
        (.existingManaged | keys == ["evaluationOrigin","ledgerHistory","pool","realizationOrigin",
          "resourceLimits","scope","wireHistory"] and
          (.resourceLimits | type == "array" and length > 0 and all(.[]; type == "object")) and
          (del(.resourceLimits) | all(.[]; type == "string" and length > 0)))
      end)' "$work/input.json" >/dev/null
}

# Validate the raw journal reply before Bash could strip NULs or newlines.
# Keep the original command contract for the two legacy entry points.
bootstrap_journal() {
  if [[ $1 == bootstrap-fleet-a-v1 ]]; then
    hydra-evaluator-worker --provision-journal "$2" |
      jq -Rers 'if test("^hydra-journal-v1:[0-9a-f]{64}\\n?\\z") then rtrimstr("\n")
        else error("Invalid journal authority") end'
  else
    hydra-evaluator-worker --provision-journal "$2"
  fi
}

# Never let a second result overwrite the first. The operator additionally
# checks these receipts against independent read-only database observations.
staged_receipt() {
  jq --stream -cse -f "$FLEET_OBJECT" "$2" >/dev/null || return 1
  jq -ces --slurpfile setup "$1" '
    $setup[0] as $s |
    if length == 1 and (.[0] | type == "object" and .jobset == $s.jobset and
      .host == $s.host and .port == $s.port and .managedWarmQueue.rule == $s.rule)
    then .[0] else error("Missing or conflicting setup receipt") end' "$2"
}

case "${1:-}" in
  sources-v2)
    # Older images ignore trailing arguments and return the ordinary source
    # manifest. Only this exact affirmative response negotiates staged setup.
    if [[ $# == 2 && $2 == bootstrap-staged-v1 ]]; then
      printf '%s\n' '{"bootstrap":"staged-v1"}'
      exit 0
    fi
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
  bootstrap-fleet|bootstrap-fleet-shared-v1|bootstrap-fleet-a-v1)
    work=/tmp/bootstrap
    mkdir -p "$work"
    cat > "$work/input.json"
    if [[ $1 == bootstrap-fleet-a-v1 ]]; then staged_request "$@" || exit 1; fi
    # Validate routing before provisioning either journal. Only an absent
    # routing field denotes the original paired mode.
    jq -es --arg command "$1" '
      if length != 1 or (.[0] | type) != "object" then error("Expected one bootstrap request") else .[0] end |
      if has("evaluationRouting") then
        if .evaluationRouting != "shared-v1" then error("Invalid evaluation routing")
        elif [.setup_a.host, .setup_a.port] != [.setup_b.host, .setup_b.port]
        then error("Shared evaluation requires one primary endpoint") else . end
      elif $command == "bootstrap-fleet-shared-v1" then error("Missing shared evaluation routing")
      else . end' "$work/input.json" >/dev/null || exit
    jq '.eval_a' "$work/input.json" > "$work/eval-a.json"
    jq '.eval_b' "$work/input.json" > "$work/eval-b.json"
    auth_a=$(bootstrap_journal "$1" "$work/eval-a.json") || exit
    auth_b=$(bootstrap_journal "$1" "$work/eval-b.json") || exit
    [[ $1 != bootstrap-fleet-a-v1 || $auth_a != "$auth_b" ]] || exit 1
    jq --arg a "$auth_a" '.setup_a | .rule.authority = $a' "$work/input.json" > "$work/setup-a.json"
    hydra-managed-warm-setup-postgres "$work/setup-a.json" > "$work/receipt-a.json" || exit
    if [[ $1 == bootstrap-fleet-a-v1 ]]; then
      staged_receipt "$work/setup-a.json" "$work/receipt-a.json" |
        jq --arg a "$auth_a" --arg b "$auth_b" '{authorities: [$a,$b], receipt_a: .}' || exit 1
      exit 0
    fi
    # Legacy callers still expect one combined response. They do not get
    # the new operator's independent A check before attachment.
    jq -e --slurpfile first "$work/receipt-a.json" --arg a "$auth_a" --arg b "$auth_b" '
      (if .evaluationRouting == "shared-v1" then $a else $b end) as $auth |
      .setup_b | .rule.authority = $auth |
      .existingManaged |= with_entries(
        .value as $path | .value = ($first[0] | getpath($path) // error("Missing group binding"))
      )' "$work/input.json" > "$work/setup-b.json"
    receipt_b=$(hydra-managed-warm-setup-postgres --attach-group "$work/setup-b.json")
    jq -n --arg a "$auth_a" --arg b "$auth_b" --argjson ra "$(<"$work/receipt-a.json")" --argjson rb "$receipt_b" \
      '{ authorities: [$a, $b], receipt_a: $ra, receipt_b: $rb }'
    ;;
  bootstrap-fleet-b-v1)
    work=/tmp/bootstrap
    mkdir -p "$work"
    cat > "$work/input.json"
    staged_request "$@" || exit 1
    hydra-managed-warm-setup-postgres --attach-group "$work/input.json" > "$work/receipt-b.json" || exit
    staged_receipt "$work/input.json" "$work/receipt-b.json"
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
    echo "usage: hydra-fleet {sources-v2 [bootstrap-staged-v1]|prepare-store|staging-cache|evaluator|observe-fleet|bootstrap-fleet|bootstrap-fleet-shared-v1|bootstrap-fleet-a-v1 INPUT_SHA256|bootstrap-fleet-b-v1 INPUT_SHA256|install-rosters INPUT_SHA256|recover-cache TRIGGER_ID}" >&2
    exit 2
    ;;
esac
