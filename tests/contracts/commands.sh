# shellcheck shell=bash
# Both installers run the real Lean initializer. Replace its child services
# and the image's read-only scope query; no PostgreSQL instance or network.
set -euo pipefail
record() {
  jq -c --arg action "$1" '[$action, .]' "$2" >> trace
}
hydra-evaluator-worker() {
  if [[ $1 == --validate-journal ]]; then return 0; fi
  [[ $# == 2 && $1 == --provision-journal ]] || return 1
  record "$1" "$2"
  jq -er --slurpfile cfg "$2" '
    if $cfg[0].postgresJournal.service == "journal_a" then .authorities[0] else .authorities[1] end' replies
}
hydra-managed-warm-setup-postgres() {
  case $1 in
    --validate-*) return 0 ;;
    --inspect-installation) echo '{"status":"uninitialized","resumable":false,"kind":"setup"}'; return ;;
    --inspect-attach-installation) echo '{"status":"uninitialized","resumable":false,"kind":"attach-group"}'; return ;;
  esac
  if [[ $# == 1 ]]; then
    record setup "$1"
    if [[ -e duplicate-receipt ]]; then
      printf '{"host":"other",'
      jq -c .receipt_a replies | cut -c2-
    else
      jq -c .receipt_a replies
    fi
  else
    [[ $# == 2 && $1 == --attach-group ]] || return 1
    record "$1" "$2"
    jq -c .receipt_b replies
  fi
}
hydra-evaluation-reconciler-postgres() {
  if [[ $1 == --validate-roster ]]; then return 0; fi
  [[ $# == 2 ]] || return 1
  record "$1" "$2"
  if [[ -e interrupt && $1 == --install-managed-successor-selection ]]; then return 42; fi
}
# Lean spawns programs directly, without a shell to inherit functions.
if [[ $1 == --prepare ]]; then
  mkdir "$2/bin"
  for name in hydra-evaluator-worker hydra-managed-warm-setup-postgres hydra-evaluation-reconciler-postgres; do
    {
      printf '#!%s\nset -euo pipefail\n' "$BASH"
      declare -f record "$name"
      printf '%s "$@"\n' "$name"
    } >"$2/bin/$name"
    chmod +x "$2/bin/$name"
  done
  exit 0
fi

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
export PATH="$PWD/bin:$PATH"
export PGHOSTADDR=192.0.2.1 PGSERVICEFILE=/unexpected
entry=$1
shift
# shellcheck source=/dev/null
source "$entry"
