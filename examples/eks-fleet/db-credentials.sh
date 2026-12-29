# Embedded in deploy-eks-fleet and the PostgreSQL round-trip check.
db_roles=(control worker eval-a eval-b)

prepare_db_passwords() {
  local mode=$1 role file pw bytes count=0
  for role in "${db_roles[@]}"; do
    if [[ -e "$STATE_DIR/db-password-$role" ]]; then count=$((count + 1)); fi
  done
  # Only a fresh bootstrap generates credentials. Never fill in a partial set.
  if [[ $mode == bootstrap && $count == 0 && ! -e "$STATE_DIR/fleet-receipts.json" && ! -e "$STATE_DIR/fleet-receipts.pending.json" ]]; then
    for role in "${db_roles[@]}"; do
      pw=$(openssl rand -hex 32)
      (umask 077; set -o noclobber; printf '%s' "$pw" > "$STATE_DIR/db-password-$role")
    done
  fi
  for role in "${db_roles[@]}"; do
    file="$STATE_DIR/db-password-$role"
    [[ -f $file ]] || { echo "Missing $file; restore the original credentials." >&2; return 1; }
    # Command substitution strips trailing newlines. Check the file too.
    bytes=$(wc -c < "$file") || return 1
    pw=$(cat "$file") || return 1
    if [[ $bytes != 64 || ! $pw =~ ^[0-9a-f]{64}$ ]]; then
      echo "Expected exactly 64 lowercase hex bytes in $file; restore the original credentials." >&2; return 1
    fi
  done
}

bootstrap_secret() {
  local db_pod=${1:?} pod_uid=${2:?} role
  local args=()
  for role in "${db_roles[@]}"; do
    args+=("--from-file=$role-pw=$STATE_DIR/db-password-$role")
  done
  "${KCTL[@]}" create secret generic "$TMP_SECRET" \
    "--from-file=pgpass=$tmp/pgpass" "--from-file=ca.pem=$STATE_DIR/ca.pem" \
    "--from-file=bootstrap.sql=$BOOTSTRAP_SQL" "${args[@]}" --dry-run=client -o json |
    jq -ce --arg pod "$db_pod" --arg uid "$pod_uid" '
      .immutable = true |
      .metadata.ownerReferences = [{apiVersion:"v1",kind:"Pod",name:$pod,uid:$uid}]'
}

render_db_services() {
  local role
  for role in "${db_roles[@]}"; do
    HYDRA_PW=$(cat "$STATE_DIR/db-password-$role") nix_eval \
      "f.roleServiceConf { writer = \"$WRITER\"; role = \"$role\"; password = builtins.getEnv \"HYDRA_PW\"; }" \
      | jq -ej . > "$tmp/pg-$role.conf"
  done
}

# Queue missing Secrets without publishing them. Compare every byte, not
# only the name of an existing Secret. Never send these files through Nix.
stage_secret() {
  local name=$1 existing expected="$tmp/secret-$1.json"
  shift
  "${KCTL[@]}" create secret generic "$name" "$@" --dry-run=client -o json \
    | jq '.immutable = true' > "$expected"
  existing=$("${KCTL[@]}" get secret "$name" --ignore-not-found -o json) || return 1
  if [[ -z $existing ]]; then
    pending_secrets+=("$expected")
  else
    jq -e --slurpfile wanted "$expected" '.immutable == true and .data == $wanted[0].data' \
      <<< "$existing" >/dev/null || { echo "Restore the original credentials for Secret $name." >&2; return 1; }
  fi
}

bootstrap_pod() {
  local db_pod=${2:?}
  jq -n --arg pod "$db_pod" --arg img "$IMAGE" --arg host "$WRITER" --arg sec "$TMP_SECRET" \
    --rawfile login "$1" '
    { apiVersion:"v1", kind:"Pod", metadata:{name:$pod}, spec: {
        restartPolicy:"Never", activeDeadlineSeconds:300,
        automountServiceAccountToken: false,
        securityContext: { runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000 },
        containers: [{
          name: "bootstrap", image: $img,
          command: ["/bin/sh", "-ec", ("cp /run/pg-secret/pgpass /tmp/pgpass; chmod 0600 /tmp/pgpass; " + $login)],
          env: [
            { name: "PGHOST", value: $host },
            { name: "PGPORT", value: "5432" },
            { name: "PGSSLMODE", value: "verify-full" },
            { name: "PGSSLROOTCERT", value: "/run/pg-secret/ca.pem" },
            { name: "PGPASSFILE", value: "/tmp/pgpass" },
            { name: "HYDRA_CONTROL_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "control-pw" } } },
            { name: "HYDRA_WORKER_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "worker-pw" } } },
            { name: "HYDRA_EVAL_A_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "eval-a-pw" } } },
            { name: "HYDRA_EVAL_B_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "eval-b-pw" } } }
          ],
          volumeMounts: [
            { name: "pg", mountPath: "/run/pg-secret", readOnly: true },
            { name: "tmp", mountPath: "/tmp" }
          ]
        }],
        volumes: [
          { name: "pg", secret: { secretName: $sec, defaultMode: 288 } },
          { name: "tmp", emptyDir: {} }
        ]
      } }'
}
