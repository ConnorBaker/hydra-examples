# Shared by deploy-eks-fleet and the K3s acceptance fixture. Only transient
# helper Pods and a create-only bootstrap Secret are needed during preflight.
# Never use an in-place apply on that Secret, or mix concurrent installers.

# A pause for independent history verification, never a way to quiesce
# an existing installation. The operator must keep other writers fenced.
require_unstarted_fleet() {
  local pin=$STATE_DIR/worker-deployments.json
  if [[ -e $pin || -L $pin ]] || ! "${KCTL[@]}" get deployments -o json |
    jq -es 'length == 1 and .[0].items == []' >/dev/null; then
    echo 'Roster-only staging requires an empty deployment namespace and no worker checkpoint.' >&2; return 1
  fi
}

confirm_staged_fleet() {
  require_unstarted_fleet || return 1
  if [[ ! -s $ROSTER_START || ! -s $ROSTER_DONE || -e $PENDING ]] ||
      ! jq -e '.version == 2' "$RECEIPTS" >/dev/null; then
    echo 'Expected completed v2 installation and original roster witnesses.' >&2; return 1
  fi
}

# Confirm existing worker identities before updating anything. The running
# scaler pins the UID, not merely the name. A recreated Deployment requires
# explicit lifecycle recovery, not an implicit rebind during install.
check_worker_set() {
  local deployments workers cm pin=$STATE_DIR/worker-deployments.json
  EXPECTED_UIDS='{}'
  deployments=$("${KCTL[@]}" get deployments -o json)
  if [[ ! -e $RECEIPTS ]]; then
    if [[ -e $pin ]] || ! jq -e '.items == []' <<< "$deployments" >/dev/null; then
      echo 'Deployment state exists; restore the original installation record.' >&2; return 1
    fi
    return
  fi
  workers=$(jq -ce --slurpfile record "$RECEIPTS" '
    $record[0].receipt_a.managedWarmQueue as $q |
    ($q.rule.placements | map({key:.id,value:.claimant}) | from_entries) as $slots |
    [.items[] | .metadata as $m | $m.name as $id |
      select($slots[$id] or $m.labels["hydra.io/autoscale"] == "true") |
      {name:$id, uid:$m.uid, claimant:$slots[$id]} as $row |
      if ($row.claimant != null and $row.uid != null and $m.deletionTimestamp == null and
          $m.annotations["hydra.io/history"] == $q.wireHistory and
          $m.annotations["hydra.io/scope"] == $q.scope and
          .spec.strategy.type == "Recreate" and (.spec.replicas | IN(0,1)) and
          .spec.paused != true and
          ([$m.labels,.spec.selector.matchLabels,.spec.template.metadata.labels] | all(
             .["hydra.io/autoscale"] == "true" and .["hydra.io/worker"] == $id and
             .["hydra.io/claimant"] == $row.claimant)))
      then $row else error("Mismatched worker Deployment: " + $id) end] | sort_by(.name)' <<< "$deployments")
  EXPECTED_UIDS=$(jq -c 'map({key:.name,value:.uid}) | from_entries' <<< "$workers")
  cm=$(jq -er '[.items[] | select(.metadata.name == "scaler")] |
    if length == 0 then "" else .[0].spec.template.spec.volumes[] | select(.name == "scaler") |
      .projected.sources[0].configMap.name | select(type == "string" and length > 0) end' <<< "$deployments")
  # The scaler is itself replaceable. Once installed, its ConfigMap is not
  # an independent witness if the scaler and a worker both disappeared.
  if [[ -e $pin ]]; then
    jq -es --argjson now "$EXPECTED_UIDS" 'length == 1 and .[0] == $now' "$pin" >/dev/null || {
      echo 'Worker Deployments differ from the saved UIDs. Restore the original identities.' >&2; return 1; }
  elif [[ -z $cm ]] && jq -e 'any(.items[]; .metadata.name | IN("gateway", "coordinator"))' <<< "$deployments" >/dev/null; then
    echo 'Missing both the worker UID record and the installed scaler.' >&2; return 1
  fi
  if [[ -n $cm || -e $pin || $workers != '[]' ]]; then
    jq -e --argjson workers "$workers" '
      (.receipt_a.managedWarmQueue.rule.placements | map(.id) | sort) == ($workers | map(.name))
    ' "$RECEIPTS" >/dev/null || { echo 'Installed worker roster is incomplete.' >&2; return 1; }
    [[ -n $cm || -e $pin ]] || {
      echo 'Cannot establish worker identities without the UID record or installed scaler.' >&2; return 1; }
  fi
  if [[ -n $cm ]]; then
    "${KCTL[@]}" get configmap "$cm" -o json | jq -e --argjson expected "$workers" '
      (.data["scaler.json"] | fromjson | .workers | map({name,uid,claimant}) | sort_by(.name)) == $expected
    ' >/dev/null || { echo 'Worker Deployments do not match the installed scaler.' >&2; return 1; }
  fi
}

prepare_fleet() {
  local live request bootstrap_command mode input next
  RECEIPTS=$STATE_DIR/fleet-receipts.json
  PENDING=$STATE_DIR/fleet-receipts.pending.json
  # There is exactly one installation in this namespace. Its create-only
  # writer name must survive loss of a local intent, even if the requested
  # inputs or image have changed. Validate the command separately.
  ROSTER_POD=hydra-fleet-roster
  ROSTER_START=$STATE_DIR/fleet-roster.started
  ROSTER_DONE=$STATE_DIR/fleet-roster.complete
  if [[ -e $ROSTER_START || -e $ROSTER_DONE ]]; then
    [[ -e $ROSTER_START && ( -e $RECEIPTS || -e $PENDING ) && $ADOPT_LEGACY == false ]] || {
      echo 'Restore the original roster and installation records together.' >&2; return 1; }
  fi
  check_worker_set
  if [[ -e $RECEIPTS ]]; then
    [[ ! -e $PENDING ]] || { echo 'Conflicting installation records; restore a consistent backup.' >&2; return 1; }
    mode=saved; input=$RECEIPTS
  elif [[ -e $PENDING ]]; then
    mode=saved; input=$PENDING
  else
    [[ $ADOPT_LEGACY == false ]] || { echo 'No legacy record to adopt.' >&2; return 1; }
    run_helper hydra-fleet-fresh "$IMAGE" '' nonroot nostdin hydra-postgres-bootstrap observe-fleet fresh
    request=$(HYDRA_SOURCES="$SOURCES" nix_eval '
      f.bootstrapConfig { sources = builtins.fromJSON (builtins.getEnv "HYDRA_SOURCES"); }')
    # An older registration-v2 image ignores unknown request fields and
    # would provision paired histories. Require a distinct entry point.
    bootstrap_command=$(jq -er 'if has("evaluationRouting") then "bootstrap-fleet-shared-v1"
      else "bootstrap-fleet" end' <<< "$request")
    mode=boot; input=$tmp/boot.json
    run_helper hydra-fleet-bootstrap "$IMAGE" '' nonroot stdin hydra-postgres-bootstrap "$bootstrap_command" <<< "$request" > "$input"
  fi
  jq -es 'length == 1 and (.[0] | type == "object")' "$input" >/dev/null
  live=$(run_helper hydra-fleet-observe "$IMAGE" '' nonroot nostdin hydra-postgres-bootstrap observe-fleet)
  # EKS v2 adds an obligation to retain both roster checkpoints. Do not
  # infer the older format from the absence of these files. The shared
  # receipt, sources and bindings are otherwise identical to v1.
  next=$(mktemp "$STATE_DIR/.fleet-record.XXXXXXXX")
  HYDRA_LIVE="$live" HYDRA_MODE="$mode" HYDRA_INPUT="$input" HYDRA_BINDINGS="$BINDINGS" \
    HYDRA_SOURCES="$SOURCES" HYDRA_ADOPT="$ADOPT_LEGACY" nix_eval '
    let json = name: builtins.fromJSON (builtins.getEnv name);
        input = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_INPUT"));
        fresh = builtins.getEnv "HYDRA_MODE" == "boot";
        witnessed = (input.version or null) == 2;
        record = f.installation {
          boot = if fresh then input else null;
          saved = if fresh then null else if witnessed then input // { version = 1; } else input;
          sources = json "HYDRA_SOURCES";
          bindings = json "HYDRA_BINDINGS";
          live = json "HYDRA_LIVE";
          adoptLegacy = json "HYDRA_ADOPT";
        };
    in if fresh || witnessed then record // { version = 2; } else record' > "$next" || { rm -f "$next"; return 1; }
  if [[ $mode == boot ]]; then
    mv "$next" "$PENDING"
  elif [[ $ADOPT_LEGACY == true ]]; then
    # Explicit, one-way conversion. Never overwrite the unversioned backup.
    ln "$RECEIPTS" "$STATE_DIR/fleet-receipts.legacy.json"
    mv "$next" "$RECEIPTS"
  else
    rm "$next"
  fi
  roster_preflight
}

# A persistent, non-secret receipt. The trusted operator owns one state
# directory. No claim of distributed exclusion against another installer.
roster_publish() {
  local stage
  stage=$(mktemp "$STATE_DIR/.roster.XXXXXXXX")
  printf '%s\n' "$2" > "$stage"
  sync "$stage"
  ln -T "$stage" "$1"
  rm "$stage"
  sync "$STATE_DIR"
}

roster_sha() { sha256sum | cut -d ' ' -f1; }

# Observe the same two trigger scopes as the static installer. Membership
# and history checks in prepare_fleet are necessary but do not check these.
roster_live() {
  local scopes
  scopes=$(run_helper hydra-fleet-scopes "$IMAGE" '' nonroot nostdin "$1" observe-fleet roster) || {
    echo 'Could not observe both roster scopes.' >&2; return 1; }
  jq -es 'length == 1 and (.[0] | map(.lane) == ["a","b"] and
    all(.[]; .scope | test("^([0-9a-f]{2})+$")))' <<< "$scopes" >/dev/null || return 1
  roster_sha <<< "$scopes"
}

roster_confirm() {
  local live
  live=$(roster_live "$1") || return 1
  if [[ -e $ROSTER_DONE ]]; then
    [[ $(<"$ROSTER_DONE") == "$ROSTER_RECORD:$ROSTER_ID:$live" ]] || {
      echo 'Roster checkpoint or live binding mismatch.' >&2; return 1; }
    return
  fi
  # Only this command's original successful helper may confirm a lost reply.
  # Existing tables or the absence of the Pod are not a receipt.
  "${KCTL[@]}" get pod "$ROSTER_POD" -o json | jq -es --arg name "$ROSTER_POD" --arg image "$IMAGE" \
    --arg input "$ROSTER_INPUT" --arg receipt "$ROSTER_INPUT:$live" '
      length == 1 and (.[0] |
      .metadata.name == $name and .metadata.deletionTimestamp == null and
      .spec.restartPolicy == "Never" and .status.phase == "Succeeded" and
      (.spec.containers | length == 1 and (.[0] | .name == $name and .image == $image and
        .args == ["install-rosters",$input])) and
      (.status.containerStatuses | length == 1 and (.[0] | .name == $name and .restartCount == 0 and
        (.state.terminated | .exitCode == 0 and .message == $receipt))))
    ' >/dev/null || { echo 'Missing or conflicting helper receipt. Do not repeat roster DDL.' >&2; return 1; }
  roster_publish "$ROSTER_DONE" "$ROSTER_RECORD:$ROSTER_ID:$live"
}

roster_preflight() {
  if [[ -e $RECEIPTS ]]; then
    # Existing installations predate this extra witness. Still require a
    # structurally complete roster. Do not mint a retrospective receipt.
    if [[ ! -e $ROSTER_START ]]; then
      jq -e '.version == 1' "$RECEIPTS" >/dev/null || {
        echo 'Missing required roster witnesses. Restore the original checkpoints.' >&2; return 1; }
      roster_live hydra-postgres-bootstrap >/dev/null
      return
    fi
    [[ -e $ROSTER_DONE ]] || { echo 'Missing completed roster checkpoint.' >&2; return 1; }
    ROSTER_RECORD=$(roster_sha < "$RECEIPTS")
    ROSTER_ID=$(<"$ROSTER_START")
    roster_confirm hydra-postgres-bootstrap
    return
  fi
  if [[ ! -e $ROSTER_START ]]; then
    local writer next
    # A pre-intent backup alone cannot exclude an earlier, still running
    # helper. Also check both ledgers for any previously committed DDL.
    writer=$("${KCTL[@]}" get pod "$ROSTER_POD" --ignore-not-found -o name) || return 1
    [[ -z $writer ]] || { echo 'Outstanding roster helper; restore its original intent.' >&2; return 1; }
    run_helper hydra-fleet-empty "$IMAGE" '' nonroot nostdin hydra-postgres-bootstrap observe-fleet unrostered |
      jq -es 'length == 1 and .[0] == {unrostered:true}' >/dev/null || return 1
    if jq -e '.version == 1' "$PENDING" >/dev/null; then
      # Unstarted v1 pending record, not a completed installation. Use
      # the same JSON renderer as bootstrap (including large IDs).
      next=$(mktemp "$STATE_DIR/.fleet-record.XXXXXXXX")
      HYDRA_PENDING="$PENDING" nix_eval '
        (builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_PENDING"))) // { version = 2; }' > "$next"
      mv -T "$next" "$PENDING"
    fi
  fi
  jq -e '.version == 2' "$PENDING" >/dev/null || { echo 'Unrecognized pending roster record.' >&2; return 1; }
  ROSTER_JSON=$(HYDRA_PENDING="$PENDING" nix_eval '
    let r = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_PENDING"));
        c = f.fleetConfigs { receiptA = r.receipt_a; receiptB = r.receipt_b; inherit (r) sources authorities; };
    in { a = c."reconcile-a.json"; b = c."reconcile-b.json"; }')
  ROSTER_RECORD=$(roster_sha < "$PENDING")
  ROSTER_INPUT=$(roster_sha <<< "$ROSTER_JSON")
  ROSTER_ID=$(printf '%s\n' "$ROSTER_RECORD" "$ROSTER_INPUT" "$IMAGE" | roster_sha)
  if [[ -e $ROSTER_START ]]; then
    [[ $(<"$ROSTER_START") == "$ROSTER_ID" ]] || { echo 'Different pending roster command.' >&2; return 1; }
    roster_confirm hydra-postgres-bootstrap
  fi
}

complete_fleet() {
  [[ -e $PENDING ]] || return 0
  if [[ ! -e $ROSTER_DONE ]]; then
    sync "$PENDING"
    roster_publish "$ROSTER_START" "$ROSTER_ID"
    run_helper "$ROSTER_POD" "$IMAGE" '' nonroot once hydra-postgres-control install-rosters "$ROSTER_INPUT" \
      <<< "$ROSTER_JSON" >/dev/null
    roster_confirm hydra-postgres-control
  fi
  mv -T "$PENDING" "$RECEIPTS"
  sync "$STATE_DIR"
  "${KCTL[@]}" delete pod "$ROSTER_POD" --ignore-not-found >/dev/null ||
    echo 'Roster verified. Remove the completed helper manually.' >&2
}

# Compare the *whole* desired template after API defaulting, not just the
# image or a list of environment variables. Scale, UID and template edits all
# change resourceVersion. Test it again in the actual atomic write.
apply_builders() {
  local phase=${1:-apply} kind name live patch preview expected actual obj items
  local accepted=$EXPECTED_UIDS pin=$STATE_DIR/worker-deployments.json next
  items=$(jq -ce '.items[]' <<< "$WORKERS_JSON")
  while IFS= read -r obj; do
    kind=$(jq -er .kind <<< "$obj"); name=$(jq -er .metadata.name <<< "$obj")
    live=$("${KCTL[@]}" get "$kind" "$name" --ignore-not-found -o json)
    if [[ $kind == Deployment ]]; then
      expected=$(jq -r --arg n "$name" '.[$n] // ""' <<< "$EXPECTED_UIDS")
      actual=$(jq -r '.metadata.uid' <<< "$live")
      [[ $expected == "$actual" ]] || { echo "Worker $name changed during installation." >&2; return 1; }
    fi
    if [[ -z $live ]]; then
      if [[ $phase == apply ]]; then
        actual=$("${KCTL[@]}" create -f - -o json <<< "$obj" | jq -er '.metadata.uid | select(length > 0)')
        if [[ $kind == Deployment ]]; then
          accepted=$(jq -c --arg id "$name" --arg uid "$actual" '.[$id] = $uid' <<< "$accepted")
        fi
      fi
    elif [[ $kind == ConfigMap ]]; then
      jq -e --argjson want "$obj" '.immutable == true and .data == $want.data' <<< "$live" >/dev/null || {
        echo "Worker configuration $name is inconsistent." >&2; return 1; }
    elif [[ $kind == Deployment ]]; then
      # The scaler rotates this marker on activation, and retains it even
      # after scaling to zero. Never strip it during a cold template update.
      patch=$(jq -ce --argjson want "$obj" '
        .metadata.labels["hydra.io/activation"] as $activation |
        if $activation != .spec.template.metadata.labels["hydra.io/activation"] or
           (($activation != null) != ((.metadata.labels["hydra.io/scale-revision"] // "") | startswith("active-"))) or
           ($activation != null and (
             ($activation | test("^active-[1-9][0-9]*$") | not) or
             ($activation | ltrimstr("active-") | tonumber) >= .metadata.generation))
        then error("Inconsistent Hydra activation labels") else . end |
        [{op:"test", path:"/metadata/resourceVersion", value:.metadata.resourceVersion},
         {op:"replace", path:"/spec/template", value:($want.spec.template |
            if $activation != null then .metadata.labels["hydra.io/activation"] = $activation else . end)}]' <<< "$live")
      preview=$("${KCTL[@]}" patch deployment "$name" --type=json -p "$patch" --dry-run=server -o json)
      if ! jq -e --argjson current "$live" '.spec.template == $current.spec.template' <<< "$preview" >/dev/null; then
        jq -r --argjson current "$live" '
          .spec.template as $a | $current.spec.template as $b |
          [ ($a,$b) | paths(scalars) ] | unique[] as $path |
          select(($a|getpath($path)) != ($b|getpath($path))) |
          "Worker template changed at " + ($path | map(tostring) | join("."))' <<< "$preview" >&2
        if ! jq -e '.spec.replicas == 0 and .status.observedGeneration == .metadata.generation and
            (.status.replicas // 0) == 0' <<< "$live" >/dev/null ||
           ! "${KCTL[@]}" get pods -l "hydra.io/worker=$name" -o json | jq -e '.items == []' >/dev/null; then
          echo "Drain $name before changing its template." >&2; return 1
        fi
        if [[ $phase == apply ]]; then
          "${KCTL[@]}" patch deployment "$name" --type=json -p "$patch" >/dev/null
        fi
      fi
    fi
  done <<< "$items"
  [[ $phase == apply ]] || return 0
  DEPLOYMENT_UIDS=$("${KCTL[@]}" get deployments -o json | jq -ce --argjson accepted "$accepted" '
    [.items[].metadata | select(.labels["hydra.io/autoscale"] == "true") | {key:.name,value:.uid}] |
    from_entries | if . == $accepted then . else error("Worker identity changed during installation") end')
  # Write once, before creating the scaler. An interrupted control-plane
  # install can resume from this checkpoint without trusting names alone.
  if [[ ! -e $pin ]]; then
    next=$(mktemp "$STATE_DIR/.worker-deployments.XXXXXXXX")
    printf '%s\n' "$DEPLOYMENT_UIDS" > "$next"
    ln "$next" "$pin"
    rm "$next"
  fi
}
