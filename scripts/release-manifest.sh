# shellcheck shell=bash
# nix/release.nix pins the CLI tools and lock digest.
set -euo pipefail
shopt -s inherit_errexit

die() { echo "recipes-manifest: $*" >&2; exit 1; }
sha() { sha256sum | cut -d' ' -f1; }
usage() { die 'usage: recipes-manifest create | verify FILE | create-site PROJECT | verify-site PROJECT FILE'; }

site=false
case ${1-} in
  create) [[ $# == 1 ]] || usage ;;
  verify) [[ $# == 2 && -f $2 ]] || usage ;;
  create-site) [[ $# == 2 ]] || usage; site=true ;;
  verify-site) [[ $# == 3 && -f $3 ]] || usage; site=true ;;
  *) usage ;;
esac
if [[ $1 == verify* ]]; then expected=$(sha < "${!#}"); fi

# Evaluate immutable Git trees, never a working directory or a ref from FILE.
checkout() {
  local dir=$1 name=$2 root revision status digest path
  root=$(git -C "$dir" rev-parse --show-toplevel)
  [[ $dir -ef $root ]] || die "expected the $name Git root"
  revision=$(git -C "$root" rev-parse --verify 'HEAD^{commit}')
  status=$(git -C "$root" --no-optional-locks status --porcelain=v1 --untracked-files=normal --ignore-submodules=none)
  [[ -z $status && $(git -C "$root" rev-parse --is-shallow-repository) == false ]] || die 'need a clean Git checkout with full history'
  [[ -f $root/flake.lock && ! -L $root/flake.lock ]] || die "missing $name flake.lock"
  digest=$(git -C "$root" show "$revision:flake.lock" | sha) || die "untracked $name flake.lock"
  [[ $digest == "$(sha < "$root/flake.lock")" ]] || die "wrong $name flake.lock"
  path=$(jq -rn --arg root "$root" '$root | split("/") | map(@uri) | join("/")')
  printf '%s %s git+file://%s?rev=%s\n' "$revision" "$digest" "$path" "$revision"
}
recipes=$(checkout . Recipes)
read -r rev lock ref <<< "$recipes"
[[ $lock == "$LOCK_SHA256" ]] || die 'wrong flake.lock for this CLI'

siteRef='' siteRev='' siteLock='' siteNar=''
if $site; then
  project=$(checkout "$2" project)
  read -r siteRev siteLock siteRef <<< "$project"
  # Nested locks may rename nodes. Compare the entire Recipes input tree,
  # including follows paths (now relative to the consumer's root).
  siteNar=$(jq -ers --arg rev "$rev" '
    def tree($f; $id; $prefix): $f.nodes[$id] |
      .inputs[]? |= (if type == "array" then $prefix + . else tree($f; .; $prefix) end);
    .[0] as $r | .[1] as $s |
    $s.nodes[$s.nodes[$s.root].inputs.recipes] as $pin |
    select(length == 2 and $s.version == $r.version and
           ($pin.original.type == "git" or $pin.original.type == "github") and
           $pin.locked.type == $pin.original.type and
           $pin.original.rev == $rev and $pin.locked.rev == $rev and
           tree($s; $s.nodes[$s.root].inputs.recipes; []).inputs == tree($r; $r.root; ["recipes"]).inputs) |
    $pin.locked.narHash | select(type == "string")
  ' -- flake.lock "$2/flake.lock") || die 'wrong Recipes pin or input override in project lock'
fi

# shellcheck disable=SC2016
manifest=$(nix --extra-experimental-features 'nix-command flakes' eval --json --offline --pure-eval \
  --no-write-lock-file --no-update-lock-file --no-use-registries --no-allow-import-from-derivation \
  --builders '' --max-jobs 0 --cores 1 --expr '
  let
    repo = builtins.getFlake "'"$ref"'";
    system = "x86_64-linux";
    paths = builtins.mapAttrs (_: p: { drv = p.drvPath; out = p.outPath; });
    pin = input: { inherit (input) rev narHash; };
    source = input: pin input // {
      lockSha256 = builtins.hashFile "sha256" (input.outPath + "/flake.lock");
    };
    project = builtins.getFlake "'"$siteRef"'";
    canonical = repo.lib.mkSite (import (project.outPath + "/project.nix"));
    # Compare JSON in Nix before jq can equate 1 and 1.0. Restrict the
    # projection to the public site roles, not unrelated consumer outputs.
    projectRoles = site: exports: builtins.intersectAttrs canonical.${exports}.${system} site.${exports}.${system};
    # Compare the actual enabled NixOS service, not a function or its name.
    capacity = site: let
      host = repo.inputs.nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [ site.nixosModules.capacity { services.hydra-capacity.enable = true; } ];
      };
    in paths {
      supervisor = host.config.services.hydra-capacity.package;
      unit = host.config.systemd.units."hydra-capacity.service".unit;
    };
    projection = site: {
      inherit (site) identity lanes;
      capacity = capacity site;
      packages = paths (projectRoles site "packages");
      operators = builtins.mapAttrs (_: app: app.program) (projectRoles site "apps");
    };
  in {
    schema = 1;
    status = "candidate";
    supported = [];
    source = source repo // { version = "0.0.0-unreleased+git." + repo.rev; };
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
  } // (if '"$site"' then {
    cli = repo.packages."'"$CLI_SYSTEM"'".recipes-manifest.outPath;
    matches = builtins.toJSON (projection canonical) == builtins.toJSON (projection (project // {
      inherit (project.lib) identity lanes;
    }));
    site = projection canonical // {
      source = source project;
      recipes = pin project.inputs.recipes;
    };
  } else {})' | jq -eSc --arg rev "$rev" --arg lock "$lock" --slurpfile file flake.lock \
    --arg siteRev "$siteRev" --arg siteLock "$siteLock" --arg siteNar "$siteNar" --arg cli "$(realpath "$0")" '
    def pin: {rev, narHash};
    $file[0].nodes as $nodes |
    $nodes[$nodes[$file[0].root].inputs.hydra] as $hydra |
    select(.source.rev == $rev and .source.lockSha256 == $lock and
           .inputs.hydra == ($hydra.locked | pin) and
           .inputs.nixpkgs == ($nodes[$hydra.inputs.nixpkgs].locked | pin)) |
    if $siteRev != "" then
      if .cli + "/bin/recipes-manifest" != $cli then error("recipes-manifest: wrong CLI")
      elif .site.source.rev != $siteRev or .site.source.lockSha256 != $siteLock or
           .site.recipes != (.source | pin) or .source.narHash != $siteNar
      then error("recipes-manifest: wrong project or Recipes source")
      elif .matches != true
      then error("recipes-manifest: site identity or packages mismatch")
      else del(.cli, .matches) end
    else . end') || die 'evaluation or pin mismatch'

if [[ $1 == create* ]]; then
  printf '%s\n' "$manifest"
else
  actual=$(sha <<< "$manifest")
  [[ $actual == "$expected" ]] || die 'candidate manifest mismatch'
fi
