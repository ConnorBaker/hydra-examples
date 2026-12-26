# shellcheck shell=bash
# Packaged EC2 command, synthetic inputs only. All external I/O is stubbed.
set -euo pipefail
export operator=$1
mkdir 'path with spaces'
cd 'path with spaces'
mkdir -p examples/managed-ec2 'operator state'
chmod 700 'operator state'
touch examples/managed-ec2/main.tf
state=.aws-local/managed-ec2
invoke() { "$operator" managed-ec2 "$@"; }
expect_error() {
  local code=$1 status=0
  shift
  invoke "$@" >out 2>err || status=$?
  [[ $status == "$code" && ! -s out ]] || { cat out err >&2; exit 1; }
}

nix() {
  case $3 in
    eval)
      [[ $0 == "$operator" && $HYDRA_SETTINGS == "$PWD/plan with spaces.json" &&
         ${!#} == *'.lib.mkStaticEc2 deployment).summary'* ]] || return 60
      echo inventory >>calls
      echo '{}' ;; # No hosts: the real operators must reject this via stdin.
    build) echo /nix/store/fixture ;;
    copy) echo copy >>calls ;;
    *) return 61 ;;
  esac
}
tofu() {
  case $* in
    '-chdir=examples/managed-ec2 output -json deployment')
      echo '{"profile":"managed-ec2","writer":"db","region":"local","execution":"ip",
        "nodes":{"execution":{"role":"execution","ip":"ip","instance_id":"vm"}}}' ;;
    '-chdir=examples/managed-ec2 output -raw rds_admin_secret_arn') echo fixture ;;
    *) return 62 ;;
  esac
}
aws() { echo '{"password":"synthetic"}'; }
psql() {
  [[ $HYDRA_APP_PASSWORD == app && $(stat -c %a "$PGPASSFILE") == 600 ]] || return 63
  echo "$PGPASSFILE" >passfile
  return 71
}
ssh() {
  [[ $3 == vm && $# == 4 ]] || return 64
  case $4 in
    *'tar --no-same-owner'*) tar -tf - >files; echo tar >>calls ;;
    *'cache-key.'*)
      [[ $(cat) == fixture ]] || return 65
      echo key >>calls
      if [[ $interrupt == yes ]]; then return 72; fi ;;
    *switch-to-configuration*) echo switch >>calls ;;
    *) return 66 ;;
  esac
}
export -f nix tofu aws psql ssh
export interrupt=no

echo '{"profile":"managed-ec2"}' >'plan with spaces.json'
for branch in fleet static; do
  : >calls
  expect_error 1 "$branch" 'plan with spaces.json' 'operator state' verify
  [[ $(<calls) == inventory ]]
  grep -Fq 'operator failed (KeyError)' err
done
# A permissive parent umask must not make settings or a passfile public.
umask 022
invoke fetch
[[ $(stat -c %a "$state") == 700 && $(stat -c %a "$state/deployment.json") == 600 ]]
echo app >"$state/app-password"
expect_error 71 rds-bootstrap
[[ -s passfile && ! -e $(<passfile) ]]
touch "$state/pgpass" "$state/ca.pem"
echo fixture >"$state/cache-signing-key"
: >calls
interrupt=yes expect_error 72 install execution
[[ $(<calls) == $'tar\nkey' && $(<files) == $'ca.pem\npgpass' ]]
: >calls
interrupt=no invoke install execution
[[ $(<calls) == $'tar\nkey\ncopy\nswitch' ]]
echo 'Refused incomplete inventories, cleaned failed bootstrap and withheld activation after interrupted stdin'
