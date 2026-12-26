# shellcheck shell=bash
# nix/apps.nix supplies the readonly bindings.
set -euo pipefail
umask 077

usage() {
  cat >&2 <<'USAGE'
Usage: nix run .#deploy-ec2 -- {nixos-ha|managed-ec2} COMMAND [ARGS...]
Commands:
  inventory FILE   validate a grouped deployment JSON file without installing
  fleet FILE STATE ACTION [HOST]    distributed EC2, see docs/ec2.md
  static FILE STATE ACTION [--controller NAME] [--worker NAME] [--invocation ID]   experimental grouped operator on already booted roles
  fetch
  ssh HOST [COMMAND...]
  tunnel HOST LOCAL_PORT DESTINATION REMOTE_PORT
  credentials
  install HOST
  rds-bootstrap [LOCAL_PORT]
  smoke [--port 8443]
  cache-verify PATH...
USAGE
  exit 2
}

[[ $# -ge 2 ]] || usage
PROFILE=$1; CMD=$2; shift 2
case "$PROFILE" in
  nixos-ha|managed-ec2) ;;
  *) usage ;;
esac

TF_DIR="examples/$PROFILE"
[[ -f "$TF_DIR/main.tf" ]] || { echo "Run from the repository root." >&2; exit 1; }
local_dir=".aws-local/$PROFILE"
settings="$PWD/$local_dir/deployment.json"
ssh_config="$local_dir/ssh.conf"
export HYDRA_SETTINGS="$settings"

if [[ "$CMD" == "fleet" ]]; then
  [[ $# -ge 3 && $# -le 4 ]] || usage
  HYDRA_SETTINGS=$(realpath "$1")
  "$0" "$PROFILE" inventory "$1" | "$FLEET_OPERATOR" "${@:2}"
  exit 0
fi
if [[ "$CMD" == "static" ]]; then
  [[ $# -ge 3 && $# -le 9 ]] || usage
  "$0" "$PROFILE" inventory "$1" | "$STATIC_OPERATOR" "${@:2}"
  exit 0
fi
if [[ "$CMD" == "inventory" ]]; then
  [[ $# == 1 ]] || usage
  jq -e --arg p "$PROFILE" '.profile == $p' "$1" >/dev/null
  # shellcheck disable=SC2016
  HYDRA_SETTINGS=$(realpath "$1") nix --extra-experimental-features 'nix-command flakes' eval --impure --json --expr '
    let deployment = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_SETTINGS"));
    in ((builtins.getFlake '"$NIX_FLAKE"').lib.mkStaticEc2 deployment).summary
  '
  exit 0
fi

check_fixed() {
  jq -e --arg p "$PROFILE" '.profile == $p and (has("static_fleet") or has("shared_evaluation") | not) and
    .execution == .nodes.execution.ip and .nodes.execution.role == "execution"' "$1" >/dev/null || {
    echo "Expected a fixed $PROFILE deployment. Grouped plans require fleet FILE STATE ACTION, not the fixed installer." >&2
    return 1
  }
}
if [[ "$CMD" == "fetch" ]]; then
  mkdir -p "$local_dir"
  tofu -chdir="$TF_DIR" output -json deployment > "$settings.new"
  check_fixed "$settings.new"
  mv "$settings.new" "$settings"
  {
    printf 'Host %s\n' "$(jq -r '.nodes[].instance_id' "$settings" | paste -sd ' ')"
    printf '  User root\n  ServerAliveInterval 30\n'
    printf '  ProxyCommand aws --region %s ssm start-session --target %%h --document-name AWS-StartSSHSession --parameters portNumber=%%p\n' \
      "$(jq -r .region "$settings")"
  } > "$ssh_config"
  exit 0
fi

test -s "$settings"
check_fixed "$settings"
region=$(jq -r .region "$settings")
writer=$(jq -r .writer "$settings")
export AWS_REGION="$region"
export NIX_SSHOPTS="-F $ssh_config"
cache_key="$local_dir/cache-signing-key"

host_id() { jq -er --arg host "$1" '.nodes[$host].instance_id' "$settings"; }
connect() { local h; h=$(host_id "$1"); shift; ssh -F "$ssh_config" "$h" "$@"; }
gen_pw() { [[ -s "$1" ]] || (set -o noclobber; openssl rand -hex 32 > "$1"); }

case "$CMD" in
  ssh)
    [[ $# -ge 1 ]] || usage
    h=$1; shift
    connect "$h" "$@"
    ;;
  tunnel)
    [[ $# -eq 4 ]] || usage
    ssh -F "$ssh_config" -o ExitOnForwardFailure=yes -N -L "127.0.0.1:$2:$3:$4" "$(host_id "$1")"
    ;;
  credentials)
    if [[ ! -s "$cache_key" ]]; then
      [[ ! -e "$cache_key" && ! -e "$cache_key.pub" ]] || { echo "Restore original cache signing key first." >&2; exit 1; }
      nix --extra-experimental-features nix-command key generate-secret \
        --key-name "$(jq -er .name "$settings")-cache-1" > "$cache_key"
    fi
    nix --extra-experimental-features nix-command key convert-secret-to-public < "$cache_key" > "$cache_key.pub"
    gen_pw "$local_dir/app-password"
    if [[ "$PROFILE" == "nixos-ha" ]]; then
      gen_pw "$local_dir/admin"
      gen_pw "$local_dir/replication"
      if [[ ! -s "$local_dir/server.crt" ]]; then
        openssl req -new -x509 -newkey rsa:3072 -noenc -sha256 -days 365 \
          -subj "/CN=Hydra example CA" -addext "basicConstraints=critical,CA:TRUE" \
          -addext "keyUsage=critical,keyCertSign,cRLSign" \
          -keyout "$local_dir/ca.key" -out "$local_dir/ca.pem"
        openssl req -new -newkey rsa:3072 -noenc -subj "/CN=$writer" \
          -keyout "$local_dir/server.key" -out "$local_dir/server.csr"
        printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n' "$writer" > "$local_dir/cert-extensions"
        openssl x509 -req -in "$local_dir/server.csr" -CA "$local_dir/ca.pem" \
          -CAkey "$local_dir/ca.key" -CAcreateserial -days 365 -sha256 \
          -extfile "$local_dir/cert-extensions" -out "$local_dir/server.crt"
      fi
    elif [[ ! -s "$local_dir/ca.pem" ]]; then
      curl -fsS https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o "$local_dir/ca.pem.new"
      mv "$local_dir/ca.pem.new" "$local_dir/ca.pem"
    fi
    esc_pgpass() { local v=${1//\\/\\\\}; printf '%s' "${v//:/\\:}"; }
    printf '%s:5432:hydra:hydra:%s\n' "$writer" "$(esc_pgpass "$(cat "$local_dir/app-password")")" > "$local_dir/pgpass"
    ;;
  install)
    [[ $# -eq 1 ]] || usage
    node=$1
    host=$(host_id "$node")
    role=$(jq -er --arg host "$node" '.nodes[$host].role' "$settings")
    export HYDRA_HOST="$node"
    # shellcheck disable=SC2016
    closure=$(nix --extra-experimental-features 'nix-command flakes' build --no-link --print-out-paths --impure --expr '
      let
        flake = builtins.getFlake '"$NIX_FLAKE"';
        settings = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_SETTINGS"));
        fleet = flake.lib.mkEc2Fleet settings;
      in fleet.${builtins.getEnv "HYDRA_HOST"}.config.system.build.toplevel
    ')
    if [[ "$role" == database ]]; then
      files=(app-password admin replication server.crt server.key)
    else
      files=(ca.pem pgpass)
    fi
    [[ "$role" != execution ]] || test -s "$cache_key"
    tar -C "$local_dir" -cf - "${files[@]}" |
      connect "$node" 'umask 077; install -d -m 0700 /var/lib/hydra-secrets; tar --no-same-owner -xf - -C /var/lib/hydra-secrets'
    if [[ "$role" == execution ]]; then
      # shellcheck disable=SC2016
      connect "$node" 'set -eu; umask 077; d=/var/lib/hydra-secrets; k=$(mktemp "$d/cache-key.XXXXXXXX"); trap "rm -f $k" EXIT; cat > "$k"; test -s "$k"; mv -- "$k" "$d/cache-signing-key"' < "$cache_key"
    fi
    nix --extra-experimental-features nix-command copy --to "ssh-ng://root@$host" "$closure"
    connect "$node" "nix-env -p /nix/var/nix/profiles/system --set '$closure' && '$closure/bin/switch-to-configuration' switch"
    ;;
  rds-bootstrap)
    [[ "$PROFILE" == "managed-ec2" ]] || { echo "Patroni provisions nixos-ha during first bootstrap." >&2; exit 2; }
    port=${1:-15432}
    secret_arn=$(tofu -chdir="$TF_DIR" output -raw rds_admin_secret_arn)
    password=$(aws secretsmanager get-secret-value --secret-id "$secret_arn" --query SecretString --output text | jq -er .password)
    esc_pgpass() { local v=${1//\\/\\\\}; printf '%s' "${v//:/\\:}"; }
    passfile=$(mktemp "$local_dir/admin-passfile.XXXXXXXX")
    trap 'rm -f "$passfile"' EXIT
    printf '%s:%s:postgres:hydra_admin:%s\n' "$writer" "$port" "$(esc_pgpass "$password")" > "$passfile"
    HYDRA_APP_PASSWORD=$(cat "$local_dir/app-password") \
      PGPASSFILE="$passfile" PGHOST="$writer" PGHOSTADDR=127.0.0.1 PGPORT="$port" \
      PGSSLMODE=verify-full PGSSLROOTCERT="$PWD/$local_dir/ca.pem" PGCONNECT_TIMEOUT=5 \
      psql -X -q -v ON_ERROR_STOP=1 -U hydra_admin -d postgres -f "$TF_DIR/bootstrap-rds.sql"
    ;;
  smoke)
    port=8443
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --port) port=$2; shift 2 ;;
        *) usage ;;
      esac
    done
    hostname=$(tofu -chdir="$TF_DIR" output -raw hydra_hostname)
    jobset="https://$hostname/api/v1/jobsets/demo/hello"
    tid="ec2-smoke-$(openssl rand -hex 8)"
    intent=$(jq -nc --arg tid "$tid" '{ triggerId: $tid, force: false }')
    fixed_get() { curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" "$jobset/$1"; }
    submit() {
      curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" --json "$intent" "$jobset/trigger" |
        jq -esr --argjson replay "$1" '
          if length == 1 and (.[0] | .accepted == true and .durable == true and .replayed == $replay and
            (.runId | type == "number" and . > 0 and floor == .))
          then .[0].runId else error("EC2 smoke: expected a durable registration") end'
    }
    # Another trigger can become .latest before our first read. Pin
    # the epoch before replay and check the same pair afterwards.
    run_epoch() {
      fixed_get runs | jq -esr --arg id "$1" '
        if length == 1 and (.[0] | .project == "demo" and .name == "hello")
        then [.[0].runs[] | select((.id | type == "number") and (.id | tostring) == $id)] else [] end |
        if length == 1 and (.[0].epoch | type == "string" and test("^2[0-9]{1,39}$"))
        then .[0].epoch else error("EC2 smoke: missing or ambiguous historical handle") end'
    }
    run_id=$(submit false)
    epoch=$(run_epoch "$run_id")
    replay=$(submit true)
    replay_epoch=$(run_epoch "$replay")
    [[ $replay == "$run_id" && $replay_epoch == "$epoch" ]] || {
      echo 'EC2 smoke: replay changed the historical handle' >&2; exit 1; }
    out_path=""
    for _ in $(seq 1 180); do
      out_path=$(fixed_get "runs/$epoch/$run_id" | jq -esr --arg epoch "$epoch" --arg id "$run_id" '
        {name:["greeting"],output:"out"} as $s |
        if length != 1 or (.[0] | .project != "demo" or .name != "hello" or .epoch != $epoch or
          (.run.id | type != "number" or tostring != $id) or .selections != [$s])
        then error("EC2 smoke: different historical run") else .[0].run end |
        if any(.status, .evaluation.status, .builds[].status; . == "failed" or . == "cancelled")
        then error("EC2 smoke: evaluation or build failed")
        elif .status != "succeeded" then ""
        elif .evaluation.status == "succeeded" and (.builds | length) == 1 and
          (.builds[0] | .selection == $s and .status == "succeeded" and
            (.reportedPath | type == "string" and test("^/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[^/[:space:]]+$")))
        then .builds[0].reportedPath else error("EC2 smoke: inconsistent successful result") end')
      [[ -z "$out_path" ]] || break
      sleep 2
    done
    [[ -n "$out_path" ]] || { echo "EC2 smoke build did not succeed before timeout." >&2; exit 1; }
    bucket=$(jq -er .cache_bucket "$settings")
    nix --extra-experimental-features nix-command store verify \
      --store "s3://$bucket?region=$region" --option trusted-public-keys "$(cat "$cache_key.pub")" \
      --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
      --recursive --no-contents --sigs-needed 1 -- "$out_path"
    echo "EC2 smoke passed: $out_path verified in s3://$bucket."
    ;;
  cache-verify)
    (( $# > 0 )) || { echo "Supply at least one output path." >&2; exit 2; }
    bucket=$(jq -er .cache_bucket "$settings")
    nix --extra-experimental-features nix-command store verify \
      --store "s3://$bucket?region=$region" --option trusted-public-keys "$(cat "$cache_key.pub")" \
      --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
      --recursive --no-contents --sigs-needed 1 -- "$@"
    ;;
  *) usage ;;
esac
