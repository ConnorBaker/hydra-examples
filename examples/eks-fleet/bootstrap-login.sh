# Runs inside the non-interactive RDS bootstrap Pod. stdin is bootstrap-rds.sql.
set -eu
login() {
  PGPASSWORD="$3" psql -Xqw -U "$1" -d "$2" -c 'SELECT 1' >/dev/null
}

psql -Xqw -v ON_ERROR_STOP=1 -U hydra_admin -d postgres
login hydra_control source_a "$HYDRA_CONTROL_PASSWORD"
login hydra_worker managed "$HYDRA_WORKER_PASSWORD"
login hydra_eval_a journal_a "$HYDRA_EVAL_A_PASSWORD"
login hydra_eval_b journal_b "$HYDRA_EVAL_B_PASSWORD"
