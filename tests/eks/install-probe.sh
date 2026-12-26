# shellcheck shell=bash
# K3s-only actions; the packaged helper and installer are loaded by Nix.
umask 077
STATE_DIR=/tmp/installation
mkdir -p "$STATE_DIR"
tmp=$STATE_DIR
KCTL=(k3s kubectl -n hydra-fleet)
SOURCES=$(cat /tmp/sources.json)
ADOPT_LEGACY=false
nix_eval() { render-eks-fleet-manifest "$1"; }
if [[ $1 == invalid-routing ]]; then
  # Hash the same bytes we send, so the image reaches routing validation.
  request=$(nix_eval 'f.bootstrapConfig { sources = builtins.fromJSON (builtins.readFile /tmp/sources.json); }' |
    jq -ce --argjson shared "$SHARED" 'select(has("evaluationRouting") == $shared) | .evaluationRouting = null')
  digest=$(roster_sha <<< "$request")
  run_helper hydra-fleet-invalid "$IMAGE" "" nonroot stdin hydra-postgres-bootstrap \
    bootstrap-fleet-a-v1 "$digest" <<< "$request"
  exit 0
fi
if [[ $1 == create-workers ]]; then
  RECEIPTS=$STATE_DIR/fleet-receipts.json
  check_worker_set
  WORKERS_JSON=$(cat /tmp/builders.json)
  apply_builders preflight
  apply_builders
  exit 0
fi
if [[ $1 == conflict ]]; then
  # Test create-only exclusion against an existing Pod, even after
  # a clean preflight. Never send a mutating command in this control.
  run_helper hydra-fleet-roster "$IMAGE" "" nonroot once hydra-postgres-control sources-v2 < /dev/null
  exit 0
fi
if [[ $1 == historical-pending || $1 == historical-complete ]]; then
  # Test the historical record reader in isolation. This copy has no
  # bootstrap intents and cannot dispatch setup, issue DDL or activate.
  STATE_DIR=$(mktemp -d)
  trap 'rm -r "$STATE_DIR"' EXIT
  tmp=$STATE_DIR
  file=$STATE_DIR/fleet-receipts.json
  if [[ $1 == historical-pending ]]; then file=$STATE_DIR/fleet-receipts.pending.json; fi
  jq -c '.version = 1' /tmp/boot.json > "$file"
  prepare_fleet
  if [[ $1 == historical-pending ]]; then cmp /tmp/boot.json "$file"; else jq -e '.version == 1' "$file"; fi
  [[ ! -e $ROSTER_START && ! -e $ROSTER_DONE ]]
  exit 0
fi
if [[ $1 == stage ]]; then require_unstarted_fleet; fi
bootstrap_preflight
prepare_fleet
if [[ $1 == lose-response ]]; then
  # Break only the operator response after the real writer's exit.
  # A second invocation must not issue any of the six DDL commands.
  roster_confirm() { exit 75; }
fi
if [[ $1 != interrupt ]]; then complete_fleet; fi
if [[ $1 == stage ]]; then confirm_staged_fleet; fi
if [[ $1 == repeat || $1 == change-worker || $1 == update-cold ]]; then
  WORKERS_JSON=$(cat /tmp/builders.json)
  if [[ $1 == change-worker ]]; then
    WORKERS_JSON=$(jq '(.items[] | select(.kind == "Deployment") | .spec.template.spec.nodeSelector["hydra.io/builder"]) = "foreign"' <<< "$WORKERS_JSON")
  elif [[ $1 == update-cold ]]; then
    WORKERS_JSON=$(jq '(.items[] | select(.kind == "Deployment") | .spec.template.metadata.annotations["test/update"]) = "done"' <<< "$WORKERS_JSON")
  fi
  apply_builders preflight
  apply_builders
  jq -e --argjson before "$EXPECTED_UIDS" --argjson count "$WORKER_COUNT" '. == $before and length == $count' <<< "$DEPLOYMENT_UIDS" >/dev/null
fi
