# shellcheck shell=bash
# Shared by the two guests and the packaged bootstrap Pod's TLS check.
set -euo pipefail
: "${PGHOST:?}" "${PGSSLROOTCERT:?}" "${PGPASSWORD:?}"
[[ $PGSSLMODE == verify-full ]]
export LC_ALL=C PGCONNECT_TIMEOUT=5
for role in control worker eval_a eval_b; do
  password=$(<"${DB_PASSWORDS:?}/db-password-${role//_/-}")
  [[ -n $password ]]
  export "HYDRA_${role^^}_PASSWORD=$password"
done
psql=(psql -XqAtw -v ON_ERROR_STOP=1)
if (( $# )); then
  # The systemd guest bootstraps via its operator; K3s starts from empty DBs.
  for marker in initialized occupied; do
    reply=$("${psql[@]}" -U hydra_admin -d postgres -f "$1")
    [[ $reply == "$marker" || $reply == $'\n'"$marker" ]]
  done
fi

denied() {
  local reason=$1 error; shift
  if error=$("${psql[@]}" "$@" 2>&1); then echo 'Unexpected PostgreSQL access' >&2; exit 1; fi
  [[ $error == *"$reason"* ]] || { echo "$error" >&2; exit 1; }
}
for user in hydra_control hydra_worker hydra_managed_owner hydra_eval_a hydra_eval_b; do
  denied 'permission denied to set role' -U hydra_admin -d postgres -c "SET ROLE $user"
done
for db in source_a ledger_a source_b ledger_b managed journal_a journal_b; do
  denied 'permission denied for database' -U hydra_admin -d "$db" -c 'SELECT 1'
  for role in control worker eval_a eval_b; do
    secret=HYDRA_${role^^}_PASSWORD
    case "$role:$db" in
      control:source_*|control:ledger_*|control:managed|worker:managed|eval_a:journal_a|eval_b:journal_b)
        PGPASSWORD=${!secret} "${psql[@]}" -U "hydra_$role" -d "$db" -c 'SELECT 1' >/dev/null ;;
      *) PGPASSWORD=${!secret} denied 'permission denied for database' -U "hydra_$role" -d "$db" -c 'SELECT 1' ;;
    esac
  done
done
echo 'Verified eight application logins and 32 permission denials over TLS'
