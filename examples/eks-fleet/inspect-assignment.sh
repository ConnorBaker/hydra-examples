# This demo has one source database per lane and one selection per trigger.
# The pinned scheduler inspects a single known generation; the operator must
# also refuse extra bindings or generations. Never fall back after a refusal.
set -euo pipefail
[[ $# == 2 && ( $1 == a || $1 == b ) && -n $2 ]] || exit 2
export PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000 -c search_path=pg_catalog'
export PGCONNECT_TIMEOUT=10
export PGSERVICEFILE=${PGSERVICEFILE:-/run/hydra/postgres/pg_service.conf}

# The two services are different databases. Bracket the assignment snapshot
# with the exact same immutable registration, not a latest-run lookup. Never
# pass a trigger through an SQL string or a run ID through floating point.
registration() {
  psql -XqAtw -v ON_ERROR_STOP=1 -d "service=source_$1" -v lane="$1" -v trigger="$2" <<'SQL'
SELECT CASE WHEN scope = convert_to('["demo","' || :'lane' || '"]', 'UTF8') THEN
  invocation::text || ':' || encode(sha256(submission), 'hex') || ':' || encode(sha256(binding), 'hex')
  ELSE 'wrong-scope' END
FROM hydra_jobset_run_registry.runs
WHERE trigger_id = convert_to(:'trigger', 'UTF8')
  AND NOT pg_is_in_recovery() AND current_setting('transaction_read_only') = 'on';
SQL
}
source=$(registration "$@")
[[ $source =~ ^[0-9]+:[0-9a-f]{64}:[0-9a-f]{64}$ ]] || { echo 'Expected one registered trigger.' >&2; exit 1; }
snapshot=$(psql -XqAtw -v ON_ERROR_STOP=1 -d service=managed \
  -v run="${source%%:*}" -v lane="$1" -v trigger="$2" <<'SQL'
SELECT json_build_object(
  'project', 'demo', 'jobset', :'lane', 'trigger', :'trigger', 'invocation', b.invocation::text,
  'request', r.request_id::text, 'generation', r.generation::text,
  'state', r.state, 'winning', r.winning_operation::text,
  'occupied', ARRAY(
    SELECT g.claimant::text
    FROM hydra_resource_reserved.slot_grants s
    LEFT JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation,operation)
    WHERE s.held ORDER BY g.claimant),
  'assignments', ARRAY(
    SELECT json_build_object('assignment', assignment, 'operation', operation::text,
      'claimant', claimant::text, 'held', held, 'launch', l.state,
      'actor', convert_from(l.instance,'UTF8'), 'quiet', convert_from(l.quiet_evidence,'UTF8'))
    FROM hydra_resource_reserved.recoverable_grants g
    FULL JOIN hydra_resource_reserved.slot_grants s USING(request_id,generation,operation)
    LEFT JOIN hydra_resource_reserved.launches l USING(request_id,generation,assignment)
    WHERE request_id=r.request_id AND generation=r.generation
    ORDER BY assignment, operation))
FROM hydra_realization_registration.bindings b
LEFT JOIN hydra_resource_reserved.recoverable_requests r USING(request_id)
WHERE b.invocation = :'run' AND NOT pg_is_in_recovery()
  AND current_setting('transaction_read_only') = 'on';
SQL
)
again=$(registration "$@")
[[ $again == "$source" ]] || { echo 'Registration changed.' >&2; exit 1; }
printf '%s\n' "$snapshot" | jq -ces '
  if length == 1 and .[0].request != null and .[0].generation == "0" then .[0]
  else error("Expected one bound realization") end'
