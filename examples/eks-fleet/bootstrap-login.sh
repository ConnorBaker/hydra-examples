# Runs inside the non-interactive RDS bootstrap Pod. stdin is bootstrap-rds.sql.
set -eu
login() {
  PGPASSWORD="$3" psql -Xqw -U "$1" -d "$2" -c 'SELECT 1' >/dev/null
}

# Only a role that can authenticate with its old value may change its own
# password. \password sends a verifier, not a plaintext ALTER ROLE statement.
# A previous interrupted repair may already have changed some roles.
repair() {
  old=$3
  canonical=$(printf '%s' "$old")
  if [ "$old" != "$canonical" ] && ! login "$1" "$2" "$canonical" 2>/dev/null; then
    printf '%s\n%s\n' "$canonical" "$canonical" | \
      PGPASSWORD="$old" psql -Xqw -v ON_ERROR_STOP=1 -U "$1" -d "$2" -c '\password'
  fi
  login "$1" "$2" "$canonical"
}

if [ "$HYDRA_DB_MODE" = repair ]; then
  repair hydra_control source_a "$HYDRA_CONTROL_PASSWORD"
  repair hydra_worker managed "$HYDRA_WORKER_PASSWORD"
  repair hydra_eval_a journal_a "$HYDRA_EVAL_A_PASSWORD"
  repair hydra_eval_b journal_b "$HYDRA_EVAL_B_PASSWORD"
else
  psql -Xqw -v ON_ERROR_STOP=1 -U hydra_admin -d postgres
  login hydra_control source_a "$HYDRA_CONTROL_PASSWORD"
  login hydra_worker managed "$HYDRA_WORKER_PASSWORD"
  login hydra_eval_a journal_a "$HYDRA_EVAL_A_PASSWORD"
  login hydra_eval_b journal_b "$HYDRA_EVAL_B_PASSWORD"
fi
