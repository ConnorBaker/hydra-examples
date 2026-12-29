# shellcheck shell=bash
# Run the actual image script. Replace only its external Hydra programs and
# the read-only scope query; no kubeconfig, PostgreSQL instance or network.
set -euo pipefail
record() {
  jq -c --arg action "$1" '[$action, .]' "$2" >> trace
}
hydra-evaluator-worker() {
  [[ $# == 2 && $1 == --provision-journal ]] || return 1
  record "$1" "$2"
  jq -er --slurpfile cfg "$2" '
    if $cfg[0].postgresJournal.service == "journal_a" then .authorities[0] else .authorities[1] end' saved
}
hydra-managed-warm-setup-postgres() {
  if [[ $# == 1 ]]; then
    record setup "$1"
    if [[ -e duplicate-receipt ]]; then
      printf '{"host":"other",'
      jq -c .receipt_a saved | cut -c2-
    else
      jq -c .receipt_a saved
    fi
  else
    [[ $# == 2 && $1 == --attach-group ]] || return 1
    record "$1" "$2"
    jq -c .receipt_b saved
  fi
}
hydra-evaluation-reconciler-postgres() {
  [[ $# == 2 ]] || return 1
  record "$1" "$2"
  if [[ -e interrupt && $1 == --install-managed-successor-selection ]]; then return 42; fi
}
psql() {
  [[ $PGOPTIONS == *default_transaction_read_only=on* && -r $FLEET_INSPECT && ! -v PGHOSTADDR &&
     $PGSERVICEFILE == /run/hydra/postgres/pg_service.conf && $PGSYSCONFDIR == /dev/null ]] || return 1
  case "$*" in
    *'service=ledger_a -v fleet_database=ledger_a -v fleet_login=hydra_control -v fleet_kind=ledger -v fleet_check=roster -f '*'/fleet-inspect.sql') echo '{"scope":"aa"}' ;;
    *'service=ledger_b -v fleet_database=ledger_b -v fleet_login=hydra_control -v fleet_kind=ledger -v fleet_check=roster -f '*'/fleet-inspect.sql') echo '{"scope":"bb"}' ;;
    *) exit 1 ;;
  esac
}
export -f psql
export PGHOSTADDR=192.0.2.1 PGSERVICEFILE=/unexpected
entry=$1
shift
# shellcheck source=/dev/null
source "$entry"
