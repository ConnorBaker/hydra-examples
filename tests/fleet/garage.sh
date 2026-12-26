# shellcheck shell=bash
: "${dir:?}" "${api:?}" "${bucket:?}" "${region:?}"
umask 077

read_field() {
  awk -v key="$2" '$1 == key {print $3}' "$dir/$1"
}

obj_req() {
  local role=$1 object=$2
  shift 2
  local url="$api/$bucket/$object"
  if [[ "$role" == anonymous ]]; then
    curl -q -sS --max-time 30 "$@" "$url"
  else
    printf 'user = "%s:%s"\n' "$(read_field "$role" aws_access_key_id)" \
      "$(read_field "$role" aws_secret_access_key)" |
      curl -q -sS --max-time 30 --config - --aws-sigv4 "aws:amz:$region:s3" "$@" "$url"
  fi
}

obj_status() {
  obj_req "$@" --output /dev/null --write-out '%{http_code}'
}

create_key() {
  local role=$1
  shift
  garage key create "$role" | awk '
    BEGIN {print "[default]"}
    /^Key ID:/ {print "aws_access_key_id = " $NF}
    /^Secret key:/ {print "aws_secret_access_key = " $NF}
  ' > "$dir/$role"
  test -n "$(read_field "$role" aws_access_key_id)"
  test -n "$(read_field "$role" aws_secret_access_key)"
  garage bucket allow "$bucket" --key "$role" "$@"
}

case "$1" in
  provision)
    mkdir -p "$dir"
    node=$(garage node id -q)
    garage layout assign "${node:0:16}" -z test -c 1G
    garage layout apply --version 1
    garage bucket create "$bucket"
    create_key publisher --read --write
    create_key receiver --read
    ;;
  credentials)
    cat "$dir/$2"
    ;;
  check-anonymous)
    test "$(obj_status anonymous "$2")" = 403
    ;;
  read-receiver)
    obj_req receiver "$2" --fail
    ;;
  check-receiver-missing)
    test "$(obj_status receiver "$2")" = 404
    ;;
  check-receiver-write)
    test "$(obj_status receiver reader-probe --request PUT --data-binary probe)" = 403
    ;;
  *) exit 2 ;;
esac
