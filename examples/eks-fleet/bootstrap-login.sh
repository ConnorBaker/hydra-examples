# Only the create-only Pod may run the guarded, mounted SQL.
set -eu
login() {
  PGPASSWORD="$3" psql -Xqw -U "$1" -d "$2" -c 'SELECT 1' >/dev/null
}

# Do not log failed CREATE ROLE statements (including expanded passwords).
result=$(psql -XqAtw -v ON_ERROR_STOP=1 -U hydra_admin -d postgres -f /run/pg-secret/bootstrap.sql 2>/dev/null) || {
  echo 'Database bootstrap failed; reconcile with the DBA before proceeding.' >&2; exit 1; }
if [ "$(printf '%s\n' "$result" | tail -n 1)" != initialized ]; then
  echo 'Database or role already present, or initialization unconfirmed. Stop bootstrap.' >&2
  exit 1
fi
login hydra_control source_a "$HYDRA_CONTROL_PASSWORD"
login hydra_worker managed "$HYDRA_WORKER_PASSWORD"
login hydra_eval_a journal_a "$HYDRA_EVAL_A_PASSWORD"
login hydra_eval_b journal_b "$HYDRA_EVAL_B_PASSWORD"
