# Shared by deploy-eks-fleet and the K3s acceptance fixture. Transient
# readers and retained, create-only writers use a temporary bootstrap Secret.
# Never use an in-place apply on that Secret, or mix concurrent installers.
# Both callers enable pipefail: a failed transport invalidates any output.

# kubectl normally combines pages. Reject a partial list, even when the
# returned page is empty and the command reports success.
deployment_list() {
  "${KCTL[@]}" get deployments -o json | jq -ces '
    if length == 1 and (.[0].items | type) == "array" and (.[0].metadata.continue // "") == ""
    then .[0] else error("Incomplete deployment listing") end'
}

# A pause for independent history verification, never a way to quiesce
# an existing installation. The operator must keep other writers fenced.
require_unstarted_fleet() {
  local pin=$STATE_DIR/worker-deployments.json
  if [[ -e $pin || -L $pin ]] || ! deployment_list |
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
  deployments=$(deployment_list) || return 1
  if [[ ! -e $RECEIPTS ]]; then
    if [[ -e $pin || -L $pin ]] || ! jq -e '.items == []' <<< "$deployments" >/dev/null; then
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
      then $row else error("Mismatched worker Deployment: " + $id) end] | sort_by(.name)' <<< "$deployments") || return 1
  EXPECTED_UIDS=$(jq -c 'map({key:.name,value:.uid}) | from_entries' <<< "$workers") || return 1
  cm=$(jq -er '[.items[] | select(.metadata.name == "scaler")] |
    if length == 0 then "" else .[0].spec.template.spec.volumes[] | select(.name == "scaler") |
      .projected.sources[0].configMap.name | select(type == "string" and length > 0) end' <<< "$deployments") || return 1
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

# Use one complete namespace listing: a missing/truncated response must not
# be mistaken for "not found". Never clean up a bootstrap writer, not even
# a failed one. A leftover --rm writer from an old installer is ambiguous.
bootstrap_writers() {
  "${KCTL[@]}" get pods -o json | jq -ces --arg mode "$1" '
    if length != 1 or (.[0].items | type) != "array" or (.[0].metadata.continue // "") != ""
    then error("Incomplete Pod listing") else .[0].items end |
    reduce .[] as $pod ({};
      $pod.metadata.name as $name |
      if ($name | type) != "string" or $name == "" then error("Invalid Pod identity")
      elif $name == "hydra-fleet-bootstrap"
      then error("Outstanding fleet writer; restore the original installation")
      elif $name == "hydra-fleet-roster" and $mode != "saved" then error("Outstanding roster helper")
      elif ($name | IN("hydra-fleet-bootstrap-a", "hydra-fleet-bootstrap-b", "hydra-fleet-roster")) then
        (if $name == "hydra-fleet-roster" then "roster" else $name[-1:] end) as $lane |
        if has($lane) or ($pod | (
          (.metadata.uid | type == "string" and length > 0) and .metadata.deletionTimestamp == null and
          .spec.restartPolicy == "Never" and .status.phase == "Succeeded" and
          (.spec.containers | length == 1 and .[0].name == $name) and
          (.status.containerStatuses | length == 1 and (.[0] | .name == $name and
            .restartCount == 0 and .state.terminated.exitCode == 0))) | not)
        then error("Unconfirmed bootstrap writer; do not repeat setup")
        else .[$lane] = ($pod.spec.containers[0] | {image,args,uid:$pod.metadata.uid}) |
          if $lane == "roster" then .roster.message = $pod.status.containerStatuses[0].state.terminated.message else . end
        end
      else . end)'
}

# A retained roster writer must be the successful command bound by the
# original intent. Confirm live scopes separately in roster_preflight.
retained_roster() {
  local start=$STATE_DIR/fleet-roster.started done=$STATE_DIR/fleet-roster.complete
  local record input expected scope
  [[ -f $start && ! -L $start ]] || return 1
  record=$(roster_sha < "$1") || return 1
  input=$(jq -er --arg image "$IMAGE" '.roster | select(.image == $image and
    (.args | length == 2 and .[0] == "install-rosters" and (.[1] | test("^[0-9a-f]{64}\\z")))) |
    .args[1]' <<< "$2") || return 1
  expected=$(printf '%s\n' "$record" "$input" "$IMAGE" | roster_sha) || return 1
  [[ $(<"$start") == "$expected" ]] || return 1
  scope=$(jq -er --arg prefix "$input:" '.roster.message | select(startswith($prefix)) |
    ltrimstr($prefix) | select(test("^[0-9a-f]{64}\\z"))' <<< "$2") || return 1
  if [[ -e $done || -L $done || $1 == "$STATE_DIR/fleet-receipts.json" ]]; then
    [[ -f $done && ! -L $done && $(<"$done") == "$record:$expected:$scope" ]] || return 1
  fi
}

# Only a fully validated pair of responses can seal the original commands
# and writer identities to a v2 record. A staged install can never be v1.
bootstrap_proof() {
  jq -cSes --argjson writers "$2" --slurpfile a "$STATE_DIR/fleet-bootstrap-a.started" \
    --slurpfile b "$STATE_DIR/fleet-bootstrap-b.started" '
    if all(($a,$b,.); length == 1 and (.[0] | type == "object")) and .[0].version == 2
    then [$a[0],$b[0],$writers,.[0]] else error("Incomplete bootstrap evidence") end' \
    "$1" | roster_sha
}

# Call before creating the temporary Secret: even a newly restored, empty
# database must not let an old Pod acquire credentials and run alongside us.
# Requires one trusted state directory and a fenced namespace throughout.
bootstrap_preflight() {
  local record='' mode=fresh pods writers proof path staged=false
  local done=$STATE_DIR/fleet-bootstrap.complete
  BOOTSTRAP_READY=
  for path in "$STATE_DIR/fleet-receipts.json" "$STATE_DIR/fleet-receipts.pending.json"; do
    if [[ -e $path || -L $path ]]; then
      if [[ -n $record || ! -f $path || -L $path ]] ||
          ! fleet_object <"$path" >/dev/null; then
        echo 'Missing or conflicting installation records.' >&2; return 1
      fi
      record=$path; mode=saved
    fi
  done
  pods=$(bootstrap_writers "$mode") || return 1
  if jq -e 'has("roster")' <<< "$pods" >/dev/null; then
    retained_roster "$record" "$pods" || {
      echo 'Outstanding roster helper; restore its original intent and evidence.' >&2; return 1; }
    pods=$(jq -c 'del(.roster)' <<< "$pods") || return 1
  fi
  for path in "$STATE_DIR"/fleet-bootstrap-{a,b}.started "$done"; do
    if [[ -e $path || -L $path ]]; then
      [[ -f $path && ! -L $path && -s $path ]] || {
        echo 'Damaged bootstrap evidence; reconcile before proceeding.' >&2; return 1; }
      fleet_object <"$path" >/dev/null || return 1
      staged=true
    fi
  done
  if [[ $staged == true || $pods != '{}' ]]; then
    # Completed Pods may eventually be garbage-collected. Any still present
    # must be the original successful UIDs and commands, not replacements.
    if [[ $mode != saved || $ADOPT_LEGACY != false ]] ||
        ! writers=$(jq -ces --argjson pods "$pods" '
          if length == 1 and (.[0].writers | keys == ["a","b"] and . + $pods == .)
          then .[0].writers else error("Conflicting bootstrap Pods") end' "$done") ||
        ! proof=$(bootstrap_proof "$record" "$writers") ||
        ! jq -e --arg proof "$proof" '.proof == $proof' "$done" >/dev/null; then
      echo 'Unconfirmed bootstrap. Preserve the Pods and restore all original evidence; do not retry setup.' >&2
      return 1
    fi
  fi
  [[ $mode == fresh ]] || return 0
  [[ $ADOPT_LEGACY == false ]] || { echo 'No legacy record to adopt.' >&2; return 1; }
  for path in "$STATE_DIR"/{fleet-receipts.legacy.json,fleet-roster.started,fleet-roster.complete,worker-deployments.json,.fleet-record.*,.roster.*,.worker-deployments.*}; do
    if [[ -e $path || -L $path ]]; then
      echo 'Operator state exists without an installation record; reconcile before proceeding.' >&2; return 1
    fi
  done
  # Old registration-v2 images silently ignore the extra argument. A zero
  # exit or the normal source manifest does NOT authorize a fresh install.
  # Require one leaf and its object terminator; ordinary jq parsing would
  # silently overwrite a conflicting duplicate "bootstrap" field.
  run_helper hydra-fleet-capability "$IMAGE" '' nonroot nostdin '' sources-v2 bootstrap-staged-v1 | fleet_object |
    jq --stream -es '. == [[["bootstrap"],"staged-v1"],[["bootstrap"]]]' >/dev/null || {
      echo 'Fresh installation requires a staged-v1 control image.' >&2; return 1; }
  BOOTSTRAP_READY=$IMAGE
}

# Persist the intent *before* dispatch. Bind the original public context,
# exact stdin bytes and (for B) the validated A reply. No automatic resume
# between writers: the attached response AND the original Pod must succeed.
bootstrap_stage() {
  local lane=$1 command=bootstrap-fleet-$1-v1 digest context intent pods
  digest=$(roster_sha < "$tmp/request-$lane.json") || return 1
  context=$(printf '%s\0' "$SOURCES" "$BINDINGS" "$2" | roster_sha) || return 1
  intent=$(jq -cn --arg image "$IMAGE" --arg cmd "$command" --arg hash "$digest" --arg context "$context" \
    '{image:$image,args:[$cmd,$hash],context:$context}') || return 1
  roster_publish "$STATE_DIR/fleet-bootstrap-$lane.started" "$intent" || return 1
  run_helper "hydra-fleet-bootstrap-$lane" "$IMAGE" '' nonroot once hydra-postgres-bootstrap "$command" "$digest" \
    < "$tmp/request-$lane.json" | fleet_object > "$tmp/reply-$lane.json" || return
  pods=$(bootstrap_writers boot) || return 1
  jq -e --arg lane "$lane" --argjson expected "$intent" --argjson earlier "$BOOTSTRAP_PODS" '
    del(.[$lane]) == $earlier and (.[$lane] | del(.uid)) == ($expected | del(.context))' <<< "$pods" >/dev/null || {
    echo 'Missing or conflicting bootstrap Pod; do not repeat setup.' >&2; return 1; }
  BOOTSTRAP_PODS=$pods
}

# Check both the transport status and the entire JSON stream. In a
# substitution or conditional, errexit alone does not protect the next step.
fleet_object() {
  jq --stream -cse -f "$FLEET_OBJECT"
}

fleet_observation() {
  run_helper hydra-fleet-observe "$IMAGE" '' nonroot nostdin hydra-postgres-bootstrap observe-fleet "$@" | fleet_object
}

bootstrap_fresh() {
  local boot live
  [[ -n ${BOOTSTRAP_READY:-} && $BOOTSTRAP_READY == "$IMAGE" ]] || return 1
  BOOTSTRAP_READY=
  BOOTSTRAP_PODS='{}'
  run_helper hydra-fleet-fresh "$IMAGE" '' nonroot nostdin hydra-postgres-bootstrap observe-fleet fresh |
    jq -es 'length == 0' >/dev/null || return 1
  HYDRA_SOURCES="$SOURCES" nix_eval '
    f.bootstrapConfig { sources = builtins.fromJSON (builtins.getEnv "HYDRA_SOURCES"); }' |
    fleet_object > "$tmp/request-a.json" || return 1
  bootstrap_stage a '' || return
  boot=$(jq -ces --slurpfile request "$tmp/request-a.json" '
    $request[0].setup_a as $s |
    if length == 1 and (.[0] | keys == ["authorities","receipt_a"] and
        (.authorities | type == "array" and length == 2 and .[0] != .[1] and
          all(.[]; type == "string" and test("^hydra-journal-v1:[0-9a-f]{64}\\z"))) and
        .receipt_a.jobset == "a" and [.receipt_a.host,.receipt_a.port] == [$s.host,$s.port] and
        .receipt_a.managedWarmQueue.rule == ($s.rule + {authority:.authorities[0]}))
    then .[0] else error("Invalid first setup response") end' "$tmp/reply-a.json") || return 1
  # setup-a also proves B source/ledger freshness, no work and no roster.
  # Do not synthesize a dummy B or accept a successful evaluation of false.
  live=$(fleet_observation setup-a) || return 1
  jq -e '(.lanes.b | keys) == ["journal"]' <<< "$live" >/dev/null || return 1
  HYDRA_BOOT="$boot" HYDRA_LIVE="$live" HYDRA_SOURCES="$SOURCES" HYDRA_BINDINGS="$BINDINGS" nix_eval '
    let json = name: builtins.fromJSON (builtins.getEnv name);
    in f.preparing {
      boot = json "HYDRA_BOOT"; live = json "HYDRA_LIVE";
      sources = json "HYDRA_SOURCES"; bindings = json "HYDRA_BINDINGS";
    }' | jq -es 'length == 1 and .[0] == true' >/dev/null || {
    echo 'Setup A was not confirmed. Refusing attachment.' >&2; return 1; }
  # Use the very same prefix and the model's seven-field projection. In
  # shared mode B attaches to A's authority and endpoint, not the fallback.
  HYDRA_BOOT="$boot" nix_eval '
    let boot = builtins.fromJSON (builtins.getEnv "HYDRA_BOOT");
    in f.setupBConfig { authorityB = builtins.elemAt boot.authorities 1; receiptA = boot.receipt_a; }' |
    fleet_object > "$tmp/request-b.json" || return 1
  jq -e --argjson boot "$boot" --slurpfile request "$tmp/request-a.json" '
    $request[0] as $r |
    $boot.authorities[if $r.evaluationRouting == "shared-v1" then 0 else 1 end] as $authority |
    (.existingManaged | keys) == ($r.setup_b.existingManaged | keys) and
    del(.existingManaged) == ($r.setup_b | .rule.authority = $authority | del(.existingManaged))' \
    "$tmp/request-b.json" >/dev/null || return 1
  bootstrap_stage b "$boot" || return
  jq -ces --argjson boot "$boot" --slurpfile setup "$tmp/request-b.json" '
    $setup[0] as $s | if length == 1 and (.[0] | .jobset == "b" and
      .host == $s.host and .port == $s.port and .managedWarmQueue.rule == $s.rule)
    then $boot + {receipt_b:.[0]} else error("Invalid attachment response") end' \
    "$tmp/reply-b.json" > "$tmp/boot.json"
}

prepare_fleet() {
  local live mode input next proof witness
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
  check_worker_set || return 1
  if [[ -e $RECEIPTS ]]; then
    [[ ! -e $PENDING ]] || { echo 'Conflicting installation records; restore a consistent backup.' >&2; return 1; }
    mode=saved; input=$RECEIPTS
  elif [[ -e $PENDING ]]; then
    mode=saved; input=$PENDING
  else
    [[ $ADOPT_LEGACY == false ]] || { echo 'No legacy record to adopt.' >&2; return 1; }
    bootstrap_fresh || return
    mode=boot; input=$tmp/boot.json
  fi
  jq -es 'length == 1 and (.[0] | type == "object")' "$input" >/dev/null || return 1
  live=$(fleet_observation) || return 1
  # EKS v2 adds an obligation to retain both roster checkpoints. Do not
  # infer the older format from the absence of these files. The shared
  # receipt, sources and bindings are otherwise identical to v1.
  next=$(mktemp "$STATE_DIR/.fleet-record.XXXXXXXX") || return 1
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
  jq -es 'length == 1 and (.[0] | type == "object")' "$next" >/dev/null || { rm -f "$next"; return 1; }
  if [[ $mode == boot ]]; then
    jq -e --slurpfile boot "$input" --argjson sources "$SOURCES" --argjson bindings "$BINDINGS" '
      .version == 2 and .sources == $sources and .bindings == $bindings and
      ({authorities,receipt_a,receipt_b} == $boot[0])' "$next" >/dev/null || return 1
    proof=$(bootstrap_proof "$next" "$BOOTSTRAP_PODS") || return 1
    witness=$(jq -cn --arg proof "$proof" --argjson writers "$BOOTSTRAP_PODS" \
      '{proof:$proof,writers:$writers}') || return 1
    # Publish the original v2 file last. Without it, even a completed pair
    # of Pods is *not* permission to resume or to send either writer again.
    roster_publish "$STATE_DIR/fleet-bootstrap.complete" "$witness" || return 1
    publish_record "$next" "$PENDING" || return 1
  elif [[ $ADOPT_LEGACY == true ]]; then
    # Explicit, one-way conversion. Never overwrite the unversioned backup.
    ln "$RECEIPTS" "$STATE_DIR/fleet-receipts.legacy.json" || return 1
    mv "$next" "$RECEIPTS" || return 1
  else
    rm "$next" || return 1
  fi
  roster_preflight
}

# A persistent, non-secret receipt. The trusted operator owns one state
# directory. No claim of distributed exclusion against another installer.
publish_record() {
  sync "$1" && ln -T "$1" "$2" && rm "$1" && sync "$STATE_DIR"
}

roster_publish() {
  local stage
  stage=$(mktemp "$STATE_DIR/.roster.XXXXXXXX") || return 1
  printf '%s\n' "$2" > "$stage" || return 1
  publish_record "$stage" "$1"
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
