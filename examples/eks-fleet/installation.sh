# Shared by deploy-eks-fleet and the K3s acceptance fixture. Transient
# readers and retained, create-only writers use a temporary bootstrap Secret.
# Never use an in-place apply on that Secret, or mix concurrent installers.
# Both callers enable pipefail: a failed transport invalidates any output.

# kubectl normally combines pages. Reject a partial list, even when the
# returned page is empty and the command reports success.
fleet_list() {
  local kind=${1%s}
  if [[ $1 == pods ]]; then kind=Pod; fi
  "${KCTL[@]}" get "$@" -o json | jq -ces --arg kind "$kind" '
    if length == 1 and (.[0].items | type) == "array" and (.[0].metadata.continue // "") == ""
    then .[0] else error("Incomplete \($kind) listing") end'
}

# A pause for independent history verification, never a way to quiesce
# an existing installation. The operator must keep other writers fenced.
require_unstarted_fleet() {
  local pin=$STATE_DIR/worker-deployments.json
  if [[ -e $pin || -L $pin ]] || ! fleet_list deployments | jq -e '.items == []' >/dev/null; then
    echo "${1:-Roster-only staging requires an empty deployment namespace and no worker checkpoint.}" >&2; return 1
  fi
  control_install unstarted || return 1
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
  # Smoke additionally requires the configured idle scale and placement on
  # this same sample. It cannot use the unstarted-installation exception.
  local idle=${1:-null} deployments workers cm pin=$STATE_DIR/worker-deployments.json
  EXPECTED_UIDS='{}'
  if [[ ! -e $RECEIPTS ]]; then
    require_unstarted_fleet 'Deployment state exists; restore the original installation record.' || return 1
    deployments='{"items":[]}'
  else
    deployments=$(fleet_list deployments) || return 1
  fi
  # Before first activation only the foundation and listeners can exist.
  # A retained scaler map or worker replica also rules out an empty start.
  if [[ ! -e $pin && ! -L $pin ]]; then
    if [[ $idle != null ]] || ! jq -e 'all(.items[].metadata; (.name | IN("highs","staging-cache","eval-a","eval-b")) and
        .labels["hydra.io/autoscale"] != "true")' <<< "$deployments" >/dev/null ||
       ! fleet_list configmaps | jq -e 'all(.items[]; .data["scaler.json"] == null)' >/dev/null ||
       ! fleet_list replicasets,pods -l hydra.io/autoscale=true | jq -e '.items == []' >/dev/null; then
      echo 'Missing worker UID record or unconfirmed first activation. Restore the original identities.' >&2; return 1
    fi
    return 0
  fi
  [[ -f $pin && ! -L $pin ]] || { echo 'Invalid worker UID record.' >&2; return 1; }
  workers=$(jq -ce --argjson idle "$idle" --slurpfile record "$RECEIPTS" '
    $record[0].receipt_a.managedWarmQueue as $q |
    ($q.rule.placements | map({key:.id,value:.claimant}) | from_entries) as $slots |
    if ($slots | length) < 2 or ($slots | length) != ($q.rule.placements | length) or
       ($idle != null and ($idle.slots | map_values(.claimant)) != $slots)
    then error("Unexpected worker identities in the installed roster") else . end |
    [.items[] | .metadata as $m | $m.name as $id |
      select($slots[$id] or $m.labels["hydra.io/autoscale"] == "true") |
      {name:$id, uid:$m.uid, claimant:$slots[$id]} as $row |
      if ($row.claimant != null and ($row.uid | type == "string" and length > 0) and $m.deletionTimestamp == null and
          $m.annotations["hydra.io/history"] == $q.wireHistory and
          $m.annotations["hydra.io/scope"] == $q.scope and
          .spec.strategy.type == "Recreate" and (.spec.replicas | IN(0,1)) and
          .spec.paused != true and
          ($idle == null or (.spec.template.spec.nodeSelector["hydra.io/builder"] == $idle.poolFor[$id] and
            .spec.replicas == (if $idle.baseline | index($id) then 1 else 0 end) and
            (.status.readyReplicas // 0) == .spec.replicas)) and
          ([$m.labels,.spec.selector.matchLabels,.spec.template.metadata.labels] | all(
             .["hydra.io/autoscale"] == "true" and .["hydra.io/worker"] == $id and
             .["hydra.io/claimant"] == $row.claimant)))
      then $row else error("Mismatched worker Deployment: " + $id) end] | sort_by(.name) |
      if map(.name) == ($slots | keys) and (map(.uid) | unique | length) == length then .
      else error("Installed worker roster is incomplete or ambiguous.") end' <<< "$deployments") || return 1
  EXPECTED_UIDS=$(jq -c 'map({key:.name,value:.uid}) | from_entries' <<< "$workers") || return 1
  fleet_object < "$pin" | jq -e --argjson now "$EXPECTED_UIDS" '. == $now' >/dev/null || {
    echo 'Worker Deployments differ from the saved UIDs. Restore the original identities.' >&2; return 1; }
  cm=$(jq -er '[.items[] | select(.metadata.name == "scaler")] |
    if length == 0 then "" else .[0].spec.template.spec.volumes[] | select(.name == "scaler") |
      .projected.sources[0].configMap.name | select(type == "string" and length > 0) end' <<< "$deployments") || return 1
  if [[ -n $cm ]]; then
    "${KCTL[@]}" get configmap "$cm" -o json | jq -e --argjson expected "$workers" '
      (.data["scaler.json"] | fromjson | .workers | map({name,uid,claimant}) | sort_by(.name)) == $expected
    ' >/dev/null || { echo 'Worker Deployments do not match the installed scaler.' >&2; return 1; }
  fi
}

# The attach API targets a name, not an incarnation. The process itself must
# match the CREATE response before forwarding any payload to the initializer.
roster_guard() {
  jq -cn --arg script 'IFS= read -r id && [ "$id" = "$POD_UID" ] || exit 1; exec /bin/hydra-fleet "$@"' '
    {command:["/bin/sh","-ec",$script,"--"],
     env:[{name:"POD_UID",valueFrom:{fieldRef:{apiVersion:"v1",fieldPath:"metadata.uid"}}}]}'
}

roster_uid() {
  local file=$STATE_DIR/fleet-roster.uid
  [[ -f $file && ! -L $file && $(<"$file") =~ ^[a-zA-Z0-9-]+$ ]] || {
    echo 'Missing original roster Pod UID. Reconcile without retrying.' >&2; return 1; }
  cat "$file"
}

# Use one complete namespace listing: a missing/truncated response must not
# be mistaken for "not found". Never clean up a bootstrap writer, not even
# a failed one. A leftover --rm writer from an old installer is ambiguous.
bootstrap_writers() {
  local guard
  guard=$(roster_guard) || return 1
  fleet_list pods | jq -ce --arg mode "$1" --argjson guard "$guard" '
    reduce .items[] as $pod ({};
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
          (.spec.containers | length == 1 and .[0].name == $name and
            (if $lane == "roster" then (.[0] | {command,env}) == $guard
             else .[0].command == null or .[0].command == [] end)) and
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
  local record input expected scope image writer_uid
  [[ -f $start && ! -L $start ]] || return 1
  writer_uid=$(roster_uid) || return 1
  jq -e --arg uid "$writer_uid" '.roster.uid == $uid' <<< "$2" >/dev/null || return 1
  record=$(roster_sha < "$1") || return 1
  # Smoke without a recovery image still binds the surviving writer's
  # image to the saved intent, rather than trusting the Pod name alone.
  image=$(jq -er '.roster.image | select(type == "string" and length > 0)' <<< "$2") || return 1
  [[ -z $IMAGE || $image == "$IMAGE" ]] || return 1
  input=$(jq -er '.roster | select(
    (.args | length == 2 and .[0] == "install-rosters" and (.[1] | test("^[0-9a-f]{64}\\z")))) |
    .args[1]' <<< "$2") || return 1
  expected=$(printf '%s\n' "$record" "$input" "$image" | roster_sha) || return 1
  [[ $(<"$start") == "$expected" ]] || return 1
  scope=$(jq -er --arg prefix "$input:" '.roster.message | select(startswith($prefix)) |
    ltrimstr($prefix) | select(test("^[0-9a-f]{64}\\z"))' <<< "$2") || return 1
  if [[ -e $done || -L $done || $1 == "$STATE_DIR/fleet-receipts.json" ]]; then
    [[ -f $done && ! -L $done && $(<"$done") == "$record:$expected:$writer_uid:$scope" ]] || return 1
  fi
}

# Only a fully validated pair of responses can seal the original commands
# and writer identities to a v2 record. A staged install can never be v1.
bootstrap_proof() {
  jq -cSes --argjson writers "$2" --slurpfile a "$STATE_DIR/fleet-bootstrap-a.started" \
    --slurpfile b "$STATE_DIR/fleet-bootstrap-b.started" '
    def digest: type == "string" and test("^[0-9a-f]{64}\\z");
    def writer($lane; $intent):
      $writers[$lane] as $w |
      ($w.uid | type == "string" and length > 0) and
      ($w.image | type == "string" and length > 0) and
      ($w.args | type == "array" and length == 2 and .[0] == ("bootstrap-fleet-"+$lane+"-v1") and (.[1] | digest)) and
      ($intent.context | digest) and ($intent | del(.context)) == ($w | del(.uid));
    if all(($a,$b,.); length == 1 and (.[0] | type == "object")) and .[0].version == 2 and
       writer("a"; $a[0]) and writer("b"; $b[0]) and
       $writers.a.uid != $writers.b.uid and $writers.a.image == $writers.b.image
    then [$a[0],$b[0],$writers,.[0]] else error("Incomplete bootstrap evidence") end' \
    "$1" | roster_sha
}

# Kubernetes may have collected both writer Pods. That does not replace
# the original two intents or their completion proof.
verify_bootstrap() {
  local record=$1 pods path writers proof done=$STATE_DIR/fleet-bootstrap.complete
  pods=$(bootstrap_writers saved) || return 1
  if jq -e 'has("roster")' <<< "$pods" >/dev/null; then
    retained_roster "$record" "$pods" || {
      echo 'Outstanding roster helper; restore its original intent and evidence.' >&2; return 1; }
    pods=$(jq -c 'del(.roster)' <<< "$pods") || return 1
  fi
  for path in "$record" "$STATE_DIR"/fleet-bootstrap-{a,b}.started "$done"; do
    if [[ ! -f $path || -L $path ]] || ! fleet_object <"$path" >/dev/null; then
      echo 'Unconfirmed bootstrap. Restore all original evidence; do not retry setup.' >&2; return 1
    fi
  done
  if ! writers=$(jq -ce --argjson pods "$pods" '
        .writers | select(keys == ["a","b"] and . + $pods == .)' "$done") ||
      ! proof=$(bootstrap_proof "$record" "$writers") ||
      ! jq -e --arg proof "$proof" '.proof == $proof' "$done" >/dev/null; then
    echo 'Unconfirmed bootstrap. Conflicting bootstrap Pods or evidence.' >&2; return 1
  fi
  if [[ -n $IMAGE ]] &&
     ! jq -e --arg image "$IMAGE" '.a.image == $image' <<< "$writers" >/dev/null; then
    echo 'Use the original bootstrap image.' >&2; return 1
  fi
}

# Call before creating the temporary Secret: even a newly restored, empty
# database must not let an old Pod acquire credentials and run alongside us.
# Requires one trusted state directory and a fenced namespace throughout.
bootstrap_preflight() {
  local record='' pods path
  BOOTSTRAP_READY=
  for path in "$STATE_DIR/fleet-receipts.json" "$STATE_DIR/fleet-receipts.pending.json"; do
    if [[ -e $path || -L $path ]]; then
      if [[ -n $record ]]; then
        echo 'Missing or conflicting installation records.' >&2; return 1
      fi
      record=$path
    fi
  done
  if [[ -n $record ]]; then
    verify_bootstrap "$record" || return 1
    jq -e --argjson bindings "$BINDINGS" '.bindings == $bindings' "$record" >/dev/null || {
      echo 'Changed installation bindings. Restore the original release and deployment inputs.' >&2; return 1; }
    return
  fi
  pods=$(bootstrap_writers fresh) || return 1
  [[ $pods == '{}' ]] || { echo 'Unconfirmed bootstrap. Do not retry setup.' >&2; return 1; }
  for path in "$STATE_DIR"/fleet-bootstrap-{a.started,b.started,complete} \
      "$STATE_DIR"/{fleet-receipts.legacy.json,fleet-roster.started,fleet-roster.uid,fleet-roster.complete,worker-deployments.json,.fleet-record.*,.roster.*,.worker-deployments.*}; do
    if [[ -e $path || -L $path ]]; then
      echo 'Operator state exists without an installation record; reconcile before proceeding.' >&2; return 1
    fi
  done
  # Old registration-v2 images silently ignore the extra argument. A zero
  # exit or the normal source manifest does NOT authorize a fresh install.
  # fleet_object rejects repeated fields before comparing the whole object.
  run_helper hydra-fleet-capability "$IMAGE" '' nonroot nostdin '' sources-v2 bootstrap-staged-v1 | fleet_object |
    jq -e '. == {bootstrap:"staged-v1"}' >/dev/null || {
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
  local live mode input next proof witness phase=live
  RECEIPTS=$STATE_DIR/fleet-receipts.json
  PENDING=$STATE_DIR/fleet-receipts.pending.json
  # There is exactly one installation in this namespace. Its create-only
  # writer name must survive loss of a local intent, even if the requested
  # inputs or image have changed. Validate the command separately.
  ROSTER_POD=hydra-fleet-roster
  ROSTER_START=$STATE_DIR/fleet-roster.started
  ROSTER_DONE=$STATE_DIR/fleet-roster.complete
  if [[ -L $ROSTER_START || -L $ROSTER_DONE ]]; then echo 'Invalid roster witness.' >&2; return 1; fi
  if [[ -e $ROSTER_START || -e $ROSTER_DONE || -e $STATE_DIR/fleet-roster.uid || -L $STATE_DIR/fleet-roster.uid ]]; then
    [[ -e $ROSTER_START && ( -e $RECEIPTS || -e $PENDING ) ]] || {
      echo 'Restore the original roster and installation records together.' >&2; return 1; }
  fi
  check_worker_set || return 1
  if [[ -e $RECEIPTS ]]; then
    [[ ! -e $PENDING ]] || { echo 'Conflicting installation records; restore a consistent backup.' >&2; return 1; }
    mode=saved; input=$RECEIPTS
  elif [[ -e $PENDING ]]; then
    mode=saved; input=$PENDING
    # Recheck both unused lanes after a pause, but never confuse a started
    # roster with a fresh installation. Its original witness is mandatory.
    if [[ ! -e $ROSTER_START ]]; then phase=setup-b; fi
  else
    bootstrap_fresh || return
    mode=boot; input=$tmp/boot.json; phase=setup-b
  fi
  jq -es --arg mode "$mode" 'length == 1 and (.[0] | type == "object" and
    ($mode == "boot" or .version == 2))' "$input" >/dev/null || {
      echo 'Expected the original version 2 fleet record.' >&2; return 1; }
  live=$(fleet_observation "$phase") || return 1
  # The shared model uses v1; the Kubernetes envelope always requires v2 witnesses.
  next=$(mktemp "$STATE_DIR/.fleet-record.XXXXXXXX") || return 1
  HYDRA_LIVE="$live" HYDRA_MODE="$mode" HYDRA_INPUT="$input" HYDRA_BINDINGS="$BINDINGS" \
    HYDRA_SOURCES="$SOURCES" nix_eval '
    let json = name: builtins.fromJSON (builtins.getEnv name);
        input = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_INPUT"));
        fresh = builtins.getEnv "HYDRA_MODE" == "boot";
        record = f.installation {
          boot = if fresh then input else null;
          saved = if fresh then null else input // { version = 1; };
          sources = json "HYDRA_SOURCES";
          bindings = json "HYDRA_BINDINGS";
          live = json "HYDRA_LIVE";
        };
    in record // { version = 2; }' > "$next" || { rm -f "$next"; return 1; }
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
  if [[ $1 == deployed ]]; then
    scopes=$("${KCTL[@]}" exec deployment/coordinator -c scheduler -- /bin/hydra-fleet observe-fleet roster) || {
      echo 'Could not observe both roster scopes.' >&2; return 1; }
  else
    scopes=$(run_helper hydra-fleet-scopes "$IMAGE" '' nonroot nostdin "$1" observe-fleet roster) || {
      echo 'Could not observe both roster scopes.' >&2; return 1; }
  fi

  jq -es 'length == 1 and (.[0] | map(.lane) == ["a","b"] and
    all(.[]; .scope | test("^([0-9a-f]{2})+$")))' <<< "$scopes" >/dev/null || {
    echo 'Invalid roster scopes.' >&2; return 1; }
  roster_sha <<< "$scopes"
}

roster_confirm() {
  local live
  ROSTER_UID=$(roster_uid) || return 1
  live=$(roster_live "$1") || return 1
  if [[ -e $ROSTER_DONE ]]; then
    [[ $(<"$ROSTER_DONE") == "$ROSTER_RECORD:$ROSTER_ID:$ROSTER_UID:$live" ]] || {
      echo 'Roster checkpoint or live binding mismatch.' >&2; return 1; }
    return
  fi
  # Only this command's original successful helper may confirm a lost reply.
  # Existing tables or the absence of the Pod are not a receipt.
  bootstrap_writers saved | jq -e --arg uid "$ROSTER_UID" --arg image "$IMAGE" --arg input "$ROSTER_INPUT" \
    --arg receipt "$ROSTER_INPUT:$live" '
      .roster | .uid == $uid and .image == $image and .args == ["install-rosters",$input] and .message == $receipt
    ' >/dev/null || { echo 'Missing or conflicting helper receipt. Do not repeat roster DDL.' >&2; return 1; }
  roster_publish "$ROSTER_DONE" "$ROSTER_RECORD:$ROSTER_ID:$ROSTER_UID:$live"
}

roster_request() {
  ROSTER_JSON=$(HYDRA_CHECKPOINT="$1" nix_eval '
    let r = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_CHECKPOINT"));
        c = f.fleetConfigs { receiptA = r.receipt_a; receiptB = r.receipt_b; inherit (r) sources authorities; };
    in { a = c."reconcile-a.json"; b = c."reconcile-b.json"; }')
  ROSTER_RECORD=$(roster_sha < "$1")
  ROSTER_INPUT=$(roster_sha <<< "$ROSTER_JSON")
  ROSTER_ID=$(printf '%s\n' "$ROSTER_RECORD" "$ROSTER_INPUT" "$IMAGE" | roster_sha)
}

roster_preflight() {
  if [[ -e $RECEIPTS ]]; then
    [[ -s $ROSTER_START && -s $ROSTER_DONE ]] || {
      echo 'Missing required roster witnesses. Restore the original checkpoints.' >&2; return 1; }
    roster_request "$RECEIPTS"
    [[ $(<"$ROSTER_START") == "$ROSTER_ID" ]] || { echo 'Roster checkpoint or live binding mismatch.' >&2; return 1; }
    roster_confirm "${1:-hydra-postgres-bootstrap}"
    return
  fi
  if [[ ! -e $ROSTER_START ]]; then
    local writer
    # setup-b already checked both ledgers. Also exclude a still running
    # writer that has not committed any DDL yet.
    writer=$("${KCTL[@]}" get pod "$ROSTER_POD" --ignore-not-found -o name) || return 1
    [[ -z $writer ]] || { echo 'Outstanding roster helper; restore its original intent.' >&2; return 1; }
  fi
  roster_request "$PENDING"
  if [[ -e $ROSTER_START ]]; then
    [[ $(<"$ROSTER_START") == "$ROSTER_ID" ]] || { echo 'Different pending roster command.' >&2; return 1; }
    roster_confirm hydra-postgres-bootstrap
  fi
}

# Pod images can change even when the UID stays the same.
roster_writer_uid() {
  jq -er --arg name "$ROSTER_POD" --argjson guard "$1" --arg image "$IMAGE" --arg input "$ROSTER_INPUT" '
        select(.kind=="Pod" and .metadata.name==$name and .metadata.deletionTimestamp==null and
          .spec.restartPolicy=="Never" and (.spec.containers | length==1 and
           (.[0] | .name==$name and .stdin and .stdinOnce and {command,env}==$guard and .image==$image and .args==["install-rosters",$input]))) |
        .metadata.uid | select(type=="string" and test("^[a-zA-Z0-9-]+\\z"))'
}

complete_fleet() {
  [[ -e $PENDING ]] || return 0
  if [[ ! -e $ROSTER_DONE ]]; then
    local guard pod uid ready
    guard=$(roster_guard)
    pod=$(helper_overrides "$ROSTER_POD" "$IMAGE" '' nonroot once hydra-postgres-control install-rosters "$ROSTER_INPUT" |
      jq -ce --arg name "$ROSTER_POD" --argjson guard "$guard" '
        . + {apiVersion:"v1",kind:"Pod",metadata:{name:$name}} | .spec.restartPolicy="Never" |
        .spec.containers[0] += $guard')
    sync "$PENDING"
    roster_publish "$ROSTER_START" "$ROSTER_ID"
    uid=$("${KCTL[@]}" create -f - -o json <<< "$pod" | fleet_object |
      roster_writer_uid "$guard")
    roster_publish "$STATE_DIR/fleet-roster.uid" "$uid"
    ready=$("${KCTL[@]}" wait "pod/$ROSTER_POD" --for=condition=Ready --timeout=5m -o json |
      fleet_object | roster_writer_uid "$guard")
    [[ $ready == "$uid" ]] || { echo 'Roster Pod was replaced before attach.' >&2; return 1; }
    printf '%s\n' "$uid" "$ROSTER_JSON" | "${KCTL[@]}" attach -i -q "$ROSTER_POD" -c "$ROSTER_POD" >/dev/null
    "${KCTL[@]}" wait "pod/$ROSTER_POD" --for=jsonpath='{.status.phase}'=Succeeded --timeout=5m >/dev/null
    roster_confirm hydra-postgres-control
  fi
  mv -T "$PENDING" "$RECEIPTS"
  sync "$STATE_DIR"
  delete_owned pods "$ROSTER_POD" "$ROSTER_UID" ||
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
           ! fleet_list pods -l "hydra.io/worker=$name" | jq -e '.items == []' >/dev/null; then
          echo "Drain $name before changing its template." >&2; return 1
        fi
        if [[ $phase == apply ]]; then
          "${KCTL[@]}" patch deployment "$name" --type=json -p "$patch" >/dev/null
        fi
      fi
    fi
  done <<< "$items"
  [[ $phase == apply ]] || return 0
  DEPLOYMENT_UIDS=$(fleet_list deployments | jq -ce --argjson accepted "$accepted" '
    [.items[].metadata | select(.labels["hydra.io/autoscale"] == "true") | {key:.name,value:.uid}] |
    from_entries | if . == $accepted then . else error("Worker identity changed during installation") end')
  # Write once, before creating the scaler. An interrupted control-plane
  # install can resume from this checkpoint without trusting names alone.
  if [[ ! -e $pin ]]; then
    next=$(mktemp "$STATE_DIR/.worker-deployments.XXXXXXXX")
    printf '%s\n' "$DEPLOYMENT_UIDS" > "$next"
    publish_record "$next" "$pin"
  fi
}
