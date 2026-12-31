# shellcheck shell=bash
# nix/release.nix pins the CLI tools and lock digest.
set -euo pipefail

die() { echo "recipes-manifest: $*" >&2; exit 1; }
sha() { sha256sum | cut -d' ' -f1; }

if [[ $# == 2 && $1 == verify && -f $2 ]]; then
  expected=$(sha < "$2")
elif [[ $# != 1 || $1 != create ]]; then
  die 'usage: recipes-manifest create | recipes-manifest verify FILE'
fi

root=$(git rev-parse --show-toplevel)
[[ . -ef $root ]] || die 'run at the Recipes Git root'
rev=$(git rev-parse --verify 'HEAD^{commit}')
status=$(git --no-optional-locks status --porcelain=v1 --untracked-files=normal --ignore-submodules=none)
[[ -z $status ]] || die 'need a clean Git checkout'
lock=$(git show "$rev:flake.lock" | sha)
[[ $lock == "$LOCK_SHA256" && $lock == "$(sha < flake.lock)" ]] || die 'wrong flake.lock for this CLI'

# Evaluate the immutable Git tree, not the working directory or a ref from FILE.
path=$(jq -rn --arg root "$root" '$root | split("/") | map(@uri) | join("/")')
ref="git+file://$path?rev=$rev"
# shellcheck disable=SC2016
manifest=$(nix --extra-experimental-features 'nix-command flakes' eval --json --offline --pure-eval \
  --no-write-lock-file --no-update-lock-file --no-use-registries --no-allow-import-from-derivation \
  --builders '' --max-jobs 0 --cores 1 --expr '
  let
    repo = builtins.getFlake "'"$ref"'";
    system = "x86_64-linux";
    paths = builtins.mapAttrs (_: p: { drv = p.drvPath; out = p.outPath; });
    pin = input: { inherit (input) rev narHash; };
  in {
    schema = 1;
    status = "candidate";
    supported = [];
    source = pin repo // {
      version = "0.0.0-unreleased+git." + repo.rev;
      lockSha256 = builtins.hashFile "sha256" (repo.outPath + "/flake.lock");
    };
    inputs = { hydra = pin repo.inputs.hydra; nixpkgs = pin repo.inputs.nixpkgs; };
    inherit system;
    inherit (builtins) nixVersion;
    packages = paths repo.packages.${system};
    services = paths {
      inherit (repo.inputs.hydra.packages.${system})
        hydra-fleet-initialize hydra-fleet-observe hydra-managed-warm-setup-postgres
        hydra-iets hydra-web-gateway-unwrapped hydra-evaluation-reconciler-postgres hydra-evaluator-worker
        hydra-scheduler-postgres hydra-scheduler-highs hydra-managed-warm-scaler-postgres
        hydra-managed-warm-executor hydra-managed-warm-worker-postgres
        hydra-managed-warm-worker-postgres-pod hydra-managed-warm-issuer-postgres;
    };
  }' | jq -eSc --arg rev "$rev" --arg lock "$lock" --slurpfile file flake.lock '
    def pin: {rev, narHash};
    $file[0].nodes as $nodes |
    $nodes[$nodes[$file[0].root].inputs.hydra] as $hydra |
    select(.source.rev == $rev and .source.lockSha256 == $lock and
           .inputs.hydra == ($hydra.locked | pin) and
           .inputs.nixpkgs == ($nodes[$hydra.inputs.nixpkgs].locked | pin))')

if [[ $1 == create ]]; then
  printf '%s\n' "$manifest"
else
  actual=$(sha <<< "$manifest")
  [[ $actual == "$expected" ]] || die 'candidate manifest mismatch'
fi
