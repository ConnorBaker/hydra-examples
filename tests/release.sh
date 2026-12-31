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
printf '\n' >>flake.nix
refuse 'need a clean Git checkout' create
git add flake.nix
refuse 'need a clean Git checkout' verify ../candidate.json
git restore --staged --worktree flake.nix
commit --allow-empty
refuse 'candidate manifest mismatch' verify ../candidate.json
printf '\n' >>flake.lock
commit
refuse 'wrong flake.lock' create
refuse 'wrong flake.lock' verify ../candidate.json
echo 'Candidate manifest checks passed'
