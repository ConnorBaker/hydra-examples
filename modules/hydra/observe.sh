# Read-only adapter for the pinned PostgreSQL schema. Fail closed if a
# singleton disappears, changes shape or cannot be read. Never open/provision
# a Hydra ledger to find out whether this database is already in use.
set -euo pipefail
export PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000'
export PGCONNECT_TIMEOUT=10
export PGSERVICEFILE=${PGSERVICEFILE:-/run/hydra/postgres/pg_service.conf}
query() {
  psql -XqAtw -v ON_ERROR_STOP=1 -d "service=$1" -c "$2" | jq -ces '
    if length == 1 and (.[0] | type) == "object" then .[0] else error("Expected one Hydra binding") end'
}
fresh() {
  for svc in "$@"; do
    query "$svc" "SELECT json_build_object('fresh', NOT EXISTS
      (SELECT FROM pg_namespace WHERE left(nspname, 6) = 'hydra_'))" | jq -e '.fresh' >/dev/null || {
        echo "Cannot establish a fresh $svc; check connectivity and restore the original fleet record." >&2
        exit 1
      }
  done
}
phase=${1:-live}
if [[ $phase == fresh ]]; then
  fresh managed source_a source_b ledger_a ledger_b journal_a journal_b
  exit 0
fi

# These DBA-owned, read-only views expose retained evidence digests, not
# raw reports. Each statement takes its own snapshot, not a global cut.
if [[ ${1:-} == progress ]]; then
  {
    query managed "SELECT json_build_object(
      'managed', ARRAY(SELECT digest FROM fleet_evidence.progress ORDER BY digest),
      'directory', COALESCE((SELECT json_object_agg(identity,json_build_array(revision,digest))
                             FROM fleet_evidence.directory), '{}'::json))"
    for svc in source_a source_b ledger_a ledger_b journal_a journal_b; do
      retirements=''
      if [[ $svc == ledger_* ]]; then
        retirements='UNION ALL SELECT digest FROM fleet_evidence.retirements'
      fi
      query "$svc" "SELECT json_build_object('$svc', ARRAY(SELECT digest FROM fleet_evidence.progress $retirements ORDER BY digest))"
    done
  } | jq -cs 'if length == 7 then add else error("Incomplete progress witness") end'
  exit 0
fi

# A pre-activation backup can predate the operator's DDL intent. Even a
# partial installation on either ledger must prevent a first roster write.
unrostered() {
    query "ledger_$1" "SELECT json_build_object('absent',
      to_regclass('hydra_resource_reserved.report_successors') IS NULL AND
      to_regclass('hydra_resource_reserved.successor_selection') IS NULL AND
      to_regclass('hydra_resource_reserved.successor_delivery') IS NULL AND
      to_regclass('hydra_resource_reserved.trigger_cursor') IS NULL)"
}
if [[ $phase == unrostered ]]; then
  for lane in a b; do
    unrostered "$lane"
  done | jq -cs 'if length == 2 and all(.[]; .absent == true) then {unrostered:true}
    else error("Roster already present or partially installed; reconcile before proceeding") end'
  exit 0
fi

# Pin only the immutable, provisioned trigger scopes. Cursor revisions and
# markers move with work and must not invalidate a controller replacement.
if [[ ${1:-} == roster ]]; then
  for lane in a b; do
    query "ledger_$lane" "SELECT json_build_object('lane', '$lane', 'scope', encode(scope,'hex'))
      FROM hydra_resource_reserved.trigger_cursor JOIN hydra_resource_reserved.pool USING(lineage,binding)
      WHERE to_regclass('hydra_resource_reserved.report_successors') IS NOT NULL
        AND to_regclass('hydra_resource_reserved.successor_selection') IS NOT NULL
        AND to_regclass('hydra_resource_reserved.successor_delivery') IS NOT NULL"
  done | jq -cs 'if length == 2 then . else error("Missing roster") end'
  exit 0
fi

# During prepare there must be no work or roster and the unused databases
# must still be fresh. Do not treat a failed query as an absent object.
empty() {
  query "$1" "SELECT json_build_object('empty', NOT EXISTS (SELECT FROM $2))" | jq -e '.empty' >/dev/null
}
journal() {
  query "journal_$1" "SELECT json_build_object('authority',convert_from(identity,'UTF8'),
    'target',convert_from(target,'UTF8')::json,'epoch',epoch) FROM hydra_evaluation_journal.authority"
}
lanes='{}'
case "$phase" in
  journal-a) fresh managed source_a source_b ledger_a ledger_b journal_b ;;
  journal-b) fresh managed source_a source_b ledger_a ledger_b ;;
  setup-a) fresh source_b ledger_b ;;
  setup-b|live) ;;
  *) echo 'Unknown fleet observation phase' >&2; exit 2 ;;
esac
for lane in a b; do
  if [[ $phase != live ]]; then
    empty "journal_$lane" hydra_evaluation_journal.attempts
  fi
  j=$(journal "$lane")
  lanes=$(jq -c --arg k "$lane" --argjson j "$j" '.[$k] = {journal:$j}' <<< "$lanes")
  if [[ $phase == journal-a ]]; then break; fi
done
if [[ $phase == journal-* ]]; then
  jq -cn --argjson lanes "$lanes" '{lanes:$lanes}'
  exit 0
fi
if [[ $phase != live ]]; then
  empty managed hydra_resource_reserved.recoverable_requests
fi

origin="'evaluationOrigin', encode(evaluation,'hex'), 'realizationOrigin', encode(realization,'hex'),
  'ledgerHistory', encode(ledger,'hex')"
pool="'lineage', replace(lineage::text,'-',''), 'pool', encode(binding,'hex'), 'binding', convert_from(binding,'UTF8')::json"
managed=$(query managed "SELECT json_build_object($origin, $pool,
  'fleetHistory', replace(f.fleet_lineage::text,'-',''), 'fleetBinding', convert_from(f.fleet_binding,'UTF8')::json,
  'wireHistory', encode(f.wire_history,'hex'), 'scope', encode(f.scope,'hex'),
  'scalerElection', EXISTS (SELECT FROM pg_trigger t
      WHERE t.tgrelid = 'hydra_resource_reserved.warm_fleet'::regclass
        AND t.tgname = 'elected_epoch' AND t.tgenabled IN ('O', 'A')
        AND t.tgfoid = to_regprocedure('hydra_resource_reserved.require_election()')),
  'workers', ARRAY(SELECT claimant::text FROM hydra_resource_reserved.warm_workers ORDER BY claimant),
  'claimants', ARRAY(SELECT x::text FROM unnest(f.claimants) AS x),
  'history', encode(p.history,'hex'), 'activation', encode(p.activation,'hex'))
  FROM hydra_jobset_run_registry.queue_origin CROSS JOIN
    (SELECT lineage,binding FROM hydra_resource_reserved.pool) AS r
    CROSS JOIN (SELECT lineage AS fleet_lineage,binding AS fleet_binding,wire_history,scope,claimants
                FROM hydra_resource_reserved.warm_fleet) AS f
    CROSS JOIN hydra_executor_directory.pin p")
for lane in a b; do
  if [[ $phase != live ]]; then
    empty "source_$lane" hydra_jobset_run_registry.runs
    empty "ledger_$lane" hydra_resource_reserved.recoverable_requests
    unrostered "$lane" | jq -e '.absent' >/dev/null
  fi
  source=$(query "source_$lane" "SELECT json_build_object($origin,
    'allocation', convert_from(manifest,'UTF8')::json, 'first', lower_bound, 'last', upper_bound)
    FROM hydra_jobset_run_registry.queue_origin CROSS JOIN hydra_jobset_run_registry.allocation")
  ledger=$(query "ledger_$lane" "SELECT json_build_object($pool,
    'policy',convert_from(policy,'UTF8')::json) FROM hydra_resource_reserved.pool
    JOIN hydra_resource_reserved.report_policy USING (singleton, lineage, binding)")
  lanes=$(jq -c --arg k "$lane" --argjson s "$source" --argjson l "$ledger" \
    '.[$k] += {source:$s, ledger:$l}' <<< "$lanes")
  if [[ $phase == setup-a ]]; then break; fi
done
jq -cn --argjson managed "$managed" --argjson lanes "$lanes" '{managed:$managed,lanes:$lanes}'
