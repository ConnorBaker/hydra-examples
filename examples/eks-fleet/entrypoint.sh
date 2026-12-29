# shellcheck shell=bash
# image.nix supplies the readonly bindings.
set -euo pipefail
store="daemon?real=/host/nix/store"
roots=/var/lib/hydra-nix

# Both Nix and Iets use the standard daemon socket and logical /nix/store.
# Only the physical store is diverted; mounting over /nix/store would hide
# this image's own binaries. No builders or public substitutes are needed.
start_pod_store() {
  local real=/nix/var/store socket=/nix/var/nix/daemon-socket/socket
  local deadline
  roots=/nix/var/roots
  store="daemon?real=$real"
  export NIX_CONFIG="$NIX_CONFIG"$'\nbuild-users-group =\nmax-jobs = 0\nbuilders =\nsubstitute = false\nsubstituters =\n'
  mkdir -p "$roots" "${socket%/*}"
  # emptyDir survives container restarts, including interrupted copies.
  if [[ ! -d $real ]]; then
    local -a paths
    mapfile -t paths < "$POD_CLOSURE/store-paths"
    mkdir -p "$real.new"
    chmod -R u+w "$real.new"
    cp -a --no-preserve=ownership -t "$real.new" -- "${paths[@]}"
    mv "$real.new" "$real"
  fi
  nix-store --store "local?real=$real" --load-db < "$POD_CLOSURE/registration"
  rm -f "$socket"
  deadline=$((SECONDS + 60))
  /bin/nix-daemon --store "local?real=$real" >&2 &
  daemon_pid=$!
  # Iets takes the literal daemon URL. Nix CLI operations below additionally
  # need the physical store path when reading NARs from the filesystem.
  export NIX_REMOTE=daemon
  while [[ ! -S $socket ]]; do
    if (( SECONDS >= deadline )) || ! kill -0 "$daemon_pid"; then
      echo "Pod Nix daemon failed to start." >&2
      exit 1
    fi
    sleep 1
  done
  nix-store --store "$store" --check-validity "$BASH_IN" "$COREUTILS_IN" "$SOURCES_DIR"
}

prepare_store() {
  local deadline=$((SECONDS + 600)) lane
  if [[ -n $POD_CLOSURE ]]; then
    start_pod_store
  else
    while [[ ! -S /nix/var/nix/daemon-socket/socket ]]; do
      (( SECONDS < deadline )) || { echo "Host Nix daemon socket did not appear." >&2; exit 1; }
      sleep 2
    done
    if [[ -n "$(nix-store --store "$store" --check-validity --print-invalid "$BASH_IN" "$COREUTILS_IN")" ]]; then
      nix copy --from https://cache.nixos.org --to "$store" "$BASH_IN" "$COREUTILS_IN" >&2
    fi
  fi
  for lane in "${JOBS[@]}"; do
    nix-instantiate --store "$store" --impure \
      --add-root "$roots/hydra-$lane.drv" \
      "$SOURCES_DIR/$lane.nix" -A ci.job
  done
}

# Verify the bytes actually received (including the final newline) before
# opening either journal or invoking setup. Do not re-render B in the image.
writer_request() {
  work=$1; shift
  [[ $# == 2 && $2 =~ ^[0-9a-f]{64}$ ]] || return 1
  mkdir -p "$work" || return 1
  cat > "$work/input.json" || return 1
  input=$(sha256sum < "$work/input.json" | cut -d ' ' -f1) || return 1
  [[ $input == "$2" ]] || { echo "Incomplete $1 request." >&2; return 1; }
  jq --stream -cse -f "$FLEET_OBJECT" "$work/input.json" >/dev/null
}

staged_request() {
  writer_request /tmp/bootstrap "$@" || return 1
  jq -e --arg command "$1" '
    def setup($lane):
      .jobset == $lane and .rule.profile == ("lane-" + $lane) and
      .source.service == ("source_" + $lane) and .ledger.service == ("ledger_" + $lane) and
      .managed.service == "managed" and (.host | type == "string" and length > 0) and
      (.port | type == "number" and . > 0 and . <= 65535 and . == floor);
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
    end' "$work/input.json" >/dev/null
}

# Validate the raw journal reply before Bash could strip NULs or newlines.
bootstrap_journal() {
  hydra-evaluator-worker --provision-journal "$1" |
    jq -Rers 'if test("^hydra-journal-v1:[0-9a-f]{64}\\n?\\z") then rtrimstr("\n")
      else error("Invalid journal authority") end'
}

# Never let a second result overwrite the first. The operator additionally
# checks these receipts against independent read-only database observations.
staged_receipt() {
  jq --stream -cse -f "$FLEET_OBJECT" "$2" >/dev/null || return 1
  jq -ce --slurpfile setup "$1" '
    $setup[0] as $s |
    if .jobset == $s.jobset and .host == $s.host and .port == $s.port and .managedWarmQueue.rule == $s.rule
    then . else error("Missing or conflicting setup receipt") end' "$2"
}

# No ambient libpq route (including PGHOSTADDR) may shadow the mounted services.
observe() (
  unset "${!PG@}"
  export PGSERVICEFILE=/run/hydra/postgres/pg_service.conf
  exec /bin/bash "$OBSERVE" "$@"
)

case "${1:-}" in
  sources-v2)
    if [[ $# == 2 && $2 == cloud-store-v1 ]]; then
      [[ -n $POD_CLOSURE && -r $POD_CLOSURE/registration && -s $POD_CLOSURE/store-paths && -x /bin/rclone && -x /bin/nix-daemon ]]
      printf '%s\n' '{"cloud":"cloud-store-v1"}'
      exit 0
    fi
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
    if [[ -n $POD_CLOSURE ]]; then
      # Start the daemon in this shell, and propagate setup failures before
      # signing anything. --add-root prints links to the logical store paths.
      prepare_store > /nix/var/derivations
      mapfile -t drvs < /nix/var/derivations
      [[ ${#drvs[@]} == "${#JOBS[@]}" ]]
      nix-store --store "$store" --check-validity "${drvs[@]}"
    else
      mapfile -t drvs < <(prepare_store)
    fi
    target="file://$cache_dir?secret-key=$key&compression=none"
    nix copy --derivation --from "$store" --to "$target" "${drvs[@]}"
    nix copy --from "$store" --to "$target" "$BASH_IN" "$COREUTILS_IN"
    if [[ -n $POD_CLOSURE ]]; then kill "$daemon_pid"; fi
    exec nginx -e stderr -c "$STAGING_NGINX"
    ;;
  evaluator)
    if [[ -n $POD_CLOSURE ]]; then prepare_store >/dev/null; fi
    exec hydra-evaluator-worker --serve-postgres "${HYDRA_EVALUATOR_CONFIG:-/run/hydra/evaluator/evaluator.json}" 0.0.0.0:20060
    ;;
  observe-fleet)
    shift
    observe "$@"
    ;;
  bootstrap-fleet-a-v1)
    staged_request "$@" || exit 1
    # Only omission denotes paired mode. Check before opening either journal.
    jq -e '
      if has("evaluationRouting") | not then true
      elif .evaluationRouting != "shared-v1" then error("Invalid evaluation routing")
      elif [.setup_a.host, .setup_a.port] != [.setup_b.host, .setup_b.port]
      then error("Shared evaluation requires one primary endpoint") else true end' "$work/input.json" >/dev/null || exit
    jq '.eval_a' "$work/input.json" > "$work/eval-a.json"
    jq '.eval_b' "$work/input.json" > "$work/eval-b.json"
    auth_a=$(bootstrap_journal "$work/eval-a.json") || exit
    auth_b=$(bootstrap_journal "$work/eval-b.json") || exit
    [[ $auth_a != "$auth_b" ]] || exit 1
    jq --arg a "$auth_a" '.setup_a | .rule.authority = $a' "$work/input.json" > "$work/setup-a.json"
    hydra-managed-warm-setup-postgres "$work/setup-a.json" > "$work/receipt-a.json" || exit
    staged_receipt "$work/setup-a.json" "$work/receipt-a.json" |
      jq --arg a "$auth_a" --arg b "$auth_b" '{authorities: [$a,$b], receipt_a: .}' || exit 1
    ;;
  bootstrap-fleet-b-v1)
    staged_request "$@" || exit 1
    hydra-managed-warm-setup-postgres --attach-group "$work/input.json" > "$work/receipt-b.json" || exit
    staged_receipt "$work/input.json" "$work/receipt-b.json"
    ;;
  install-rosters)
    writer_request /tmp/roster "$@" || exit 1
    # Refuse a read-only termination log before invoking any reconciler.
    [[ -w /dev/termination-log ]]
    # Check the lane inputs and jq's exit status before issuing any DDL.
    # Only plan metadata goes through Bash; leave the reconciler's stdin at EOF.
    rows=$(jq -er --argjson plan "$ROSTER_PLAN" '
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
    scopes=$(observe roster | sha256sum | cut -d ' ' -f1)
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
    echo "usage: hydra-fleet {sources-v2 [bootstrap-staged-v1]|prepare-store|staging-cache|evaluator|observe-fleet|bootstrap-fleet-a-v1 INPUT_SHA256|bootstrap-fleet-b-v1 INPUT_SHA256|install-rosters INPUT_SHA256|recover-cache TRIGGER_ID}" >&2
    exit 2
    ;;
esac
