# shellcheck shell=bash
# Use the packaged CLI against an isolated copy of the Git index. No signing.
set -euo pipefail
umask 077
cli=$(realpath "${1:?pass the path to bin/recipes-manifest}")
tmp=$(mktemp -d)
tmp=$(realpath "$tmp")
trap 'rm -rf -- "$tmp"' EXIT
git checkout-index --all --prefix="$tmp/source/"
# A caller's GIT_DIR or GIT_INDEX_FILE must never redirect fixture commits.
mapfile -t git_env < <(git rev-parse --local-env-vars)
unset "${git_env[@]}"
cd "$tmp/source"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init -q --template=
commit() {
  git add -A
  git -c user.name=Fixture -c user.email=test@example.invalid commit -qm fixture "$@"
}
refuse() {
  local reason=$1; shift
  if "$cli" "$@" >../stdout 2>../stderr; then
    echo "Unexpected success: $*" >&2
    exit 1
  fi
  grep -Fq "recipes-manifest: $reason" ../stderr || { cat ../stderr >&2; exit 1; }
}

commit
"$cli" create >../candidate.json
"$cli" verify ../candidate.json
jq -e --arg rev "$(git rev-parse HEAD)" --arg hash "$(sha256sum flake.lock | cut -d' ' -f1)" \
  --slurpfile lock flake.lock '
  .status == "candidate" and .supported == [] and .system == "x86_64-linux" and
  .source.rev == $rev and .source.lockSha256 == $hash and
  .source.version == ("0.0.0-unreleased+git." + $rev) and
  .inputs.hydra.rev == $lock[0].nodes.hydra.locked.rev and
  .inputs.nixpkgs.narHash == $lock[0].nodes.nixpkgs.locked.narHash and
  (.services["hydra-evaluator-worker"].drv | endswith(".drv")) and
  (.packages as $p | all("grouped-chart","cloud-fleet-image","eks-fleet-image",
      "eks-fleet-worker-image","cloud-cache-image","recipes-manifest";
    ($p[.].drv | endswith(".drv")) and ($p[.].out | startswith("/nix/store/"))))
' ../candidate.json >/dev/null

for change in '.source.rev' '.source.lockSha256' '.inputs.hydra.rev' '.inputs.nixpkgs.narHash' \
              '.packages["eks-fleet-worker-image"].out'; do
  jq -cS "$change = \"altered\"" ../candidate.json >../changed
  refuse 'candidate manifest mismatch' verify ../changed
done
cp ../candidate.json ../changed
printf '\n' >>../changed
refuse 'candidate manifest mismatch' verify ../changed

# The only generated lock is in the independent, disposable template.
project=$tmp/project
cp -R templates/project "$project"
url=$(jq -rn --arg d "$PWD" '$d | split("/") | map(@uri) | join("/")')
rev=$(git rev-parse HEAD)
(
  cd "$project"
  sed -i "s|github:ConnorBaker/hydra-recipes|git+file://$url?rev=$rev|" flake.nix
  nix --extra-experimental-features 'nix-command flakes' flake lock --offline --builders '' --max-jobs 0
  git init -q --template=
  commit
)
siteRev=$(git -C "$project" rev-parse HEAD)
"$cli" create-site "$project" >../site.json
"$cli" verify-site "$project" ../site.json
jq -e --arg rev "$siteRev" --arg lock "$(sha256sum < "$project/flake.lock" | cut -d' ' -f1)" \
  --slurpfile stock ../candidate.json '
  del(.site) == $stock[0] and .site.source.rev == $rev and .site.source.lockSha256 == $lock and
  .site.recipes == (.source | {rev,narHash}) and .site.identity.recipesRevision == .source.rev and
  .site.identity.hydraRevision == .inputs.hydra.rev and .site.identity.workload.project == "catalog" and
  .site.lanes == {manual:"a",index:"b"} and (.site.operators | keys) == ["kubernetes","vm"] and
  (.site.capacity.supervisor.drv | endswith("-hydra-fleet-operator.drv")) and
  (.site.capacity.unit.drv | endswith("-unit-hydra-capacity.service.drv")) and
  .site.packages["workload-sources"].out == .site.identity.workload.directory and
  .site.packages["worker-image"] == .packages["eks-fleet-worker-image"] and
  .site.packages["controller-image"].drv != .packages["cloud-fleet-image"].drv
' ../site.json >/dev/null
jq -cS '.site.packages["controller-image"] = .site.packages["worker-image"]' ../site.json >../changed
refuse 'candidate manifest mismatch' verify-site "$project" ../changed
cp "$cli" ../copied-cli
cli=../copied-cli refuse 'wrong CLI' create
cli=../copied-cli refuse 'wrong CLI' verify ../candidate.json
cli=../copied-cli refuse 'wrong CLI' create-site "$project"
cli=../copied-cli refuse 'wrong CLI' verify-site "$project" ../site.json
printf '\n' >>"$project/project.nix"
refuse 'need a clean Git checkout' create-site "$project"
# Extra consumer outputs are not Hydra roles and must not be represented as verified.
(
  cd "$project"
  git restore --source="$siteRev" -- project.nix
  sed -i 's|inherit (site) packages apps nixosModules;|inherit (site) apps nixosModules; packages = site.packages // { x86_64-linux = site.packages.x86_64-linux // { default = site.packages.x86_64-linux.controller-image; }; };|' flake.nix
  commit
)
"$cli" create-site "$project" | jq -e --slurpfile original ../site.json '
  .site.packages == $original[0].site.packages and .site.operators == $original[0].site.operators and
  .site.capacity == $original[0].site.capacity' >/dev/null
# Substitution must fail even when creating a *new* manifest on a clean tree.
for field in 'identity = built.identity // { recipesRevision = "wrong"; };' \
             'identity = built.identity // { schema = 1.0; };' \
             'nixosModules.capacity = recipes.nixosModules.ec2-capacity;' \
             'nixosModules.capacity = { imports = [ built.nixosModules.capacity ]; systemd.services.hydra-capacity.environment.SITE = "other"; };' \
             'apps.x86_64-linux = built.apps.x86_64-linux // { vm = built.apps.x86_64-linux.kubernetes; };' \
             'packages.x86_64-linux = built.packages.x86_64-linux // { controller-image = built.packages.x86_64-linux.worker-image; };'; do
  (
    cd "$project"
    git restore --source="$siteRev" -- project.nix flake.nix
    sed -i "s|site = recipes.lib.mkSite (import ./project.nix);|built = recipes.lib.mkSite (import ./project.nix); site = built // { $field };|" flake.nix
    commit
  )
  refuse 'site identity or packages mismatch' create-site "$project"
done
(
  cd "$project"
  git restore --source="$siteRev" -- flake.nix
  jq '.nodes[.nodes[.nodes[.root].inputs.recipes].inputs.hydra].locked.lastModified += 1' flake.lock >changed
  mv changed flake.lock
  commit
)
refuse 'wrong Recipes pin or input override' create-site "$project"
# Restore the original project; a new Recipes commit with identical files is not its pin.
(cd "$project"; git restore --source="$siteRev" -- flake.lock; commit)

printf '\n' >>flake.nix
refuse 'need a clean Git checkout' create
git add flake.nix
refuse 'need a clean Git checkout' verify ../candidate.json
git restore --staged --worktree flake.nix
commit --allow-empty
refuse 'wrong Recipes pin or input override' verify-site "$project" ../site.json
refuse 'candidate manifest mismatch' verify ../candidate.json
printf '\n' >>flake.lock
commit
refuse 'wrong flake.lock' create
refuse 'wrong flake.lock' verify ../candidate.json
echo 'Stock and site candidate manifest checks passed'
