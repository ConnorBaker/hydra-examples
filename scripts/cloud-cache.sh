# shellcheck shell=bash
if [[ $# != 1 || ! -f $1 ]]; then
  echo 'usage: cloud-cache /path/to/deployment.json' >&2
  exit 2
fi
# Paths are pinned by the package; only data comes from the JSON file.
argv=$(env -i NIX_CONF_DIR="$EMPTY" NIX_USER_CONF_FILES=/dev/null \
  "$NIX" --extra-experimental-features nix-command eval --store dummy:// \
  --raw --arg-from-file deployment "$1" --file - argv <<NIX
{ deployment }: {
  argv = builtins.concatStringsSep "\n" (import $GATEWAY {
    lib = import $LIB;
    cache = (builtins.fromJSON deployment).cache;
    reader = true;
    pod = false;
  });
}
NIX
)
mapfile -t args <<<"$argv"
exec env -i HOME="$EMPTY" SSL_CERT_FILE="$CA" "$RCLONE" "${args[@]}"
