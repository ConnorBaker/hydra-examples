# shellcheck shell=bash
# Trusted, clean Recipes Git checkout only. No VM, registry or cloud access.
set -euo pipefail
umask 077
rev=$(git rev-parse HEAD)
[[ -z $(git status --porcelain) && -f templates/project/project.nix ]]
stock_lock=$PWD/flake.lock
root=$(jq -rn --arg dir "$PWD" '$dir | split("/") | map(@uri) | join("/")')
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export IETS_CACHE=false IETS_NIX_FALLBACK=never
export NIX_CONFIG=$'experimental-features = nix-command flakes\nbuilders =\ncores = 1\nmax-jobs = 1\nsubstitute = false\nsubstituters ='
# The only lock written is a disposable consumer lock. Pin its `recipes`
# input to the Git commit under test. All transitive inputs must be local.
git archive "$rev:templates/project" | tar -xf - -C "$work"
cd "$work"
sed -i "s|github:ConnorBaker/hydra-recipes|git+file://$root?rev=$rev|" flake.nix
nix flake lock --offline
nix eval --offline --no-update-lock-file --json .#lib.identity | jq -e --arg rev "$rev" \
  --slurpfile stock "$stock_lock" --slurpfile project flake.lock '
  $stock[0].nodes.hydra.locked as $hydra | $project[0] as $p |
  $p.nodes[$p.nodes[$p.nodes[$p.root].inputs.recipes].inputs.hydra].locked == $hydra and
  .hydraRevision == $hydra.rev and .recipesRevision == $rev and
  .workload.project == "catalog" and .workload.jobs.b.cpu == 3' >/dev/null
nix eval --offline --json .#lib.lanes | jq -e '. == {manual:"a",index:"b"}' >/dev/null
# Test the local architecture without ever changing the x86 deployment.
cat >check.nix <<'NIX'
let
  project = builtins.getFlake (toString ./.);
  recipes = project.inputs.recipes;
  system = builtins.currentSystem;
  compile = system: recipes.lib.mkWorkload { inherit system; configuration = import ./project.nix; };
  compiled = compile system;
  deployed = compile "x86_64-linux";
  package = project.packages.x86_64-linux.workload-sources;
  identity = project.lib.identity.workload;
  tools = recipes.inputs.hydra.packages.${system};
  inherit (compiled) sources spec;
  profiles = builtins.mapAttrs (slot: _: {
    source = "${sources}/${slot}.nix";
    inherit (spec) evaluationArgs;
  }) spec.lanes;
in
assert package.drvPath == deployed.sources.drvPath && package.outPath == identity.directory;
assert builtins.all (lane: (deployed.job lane).outPath == identity.inputs.${lane}) [ "a" "b" ];
assert builtins.toJSON deployed.workload == builtins.toJSON identity;
{
  inherit sources;
  inherit (tools) hydra-iets hydra-evaluator-worker;
  journal = ((project.lib.mkKubernetes {}).bootstrapConfig {
    sources = profiles;
    iets = "${tools.hydra-iets}/bin/iets";
  }).eval_a;
}
NIX
opts=(--offline --no-link --no-write-lock-file --no-update-lock-file --print-out-paths -j1 --cores 1 --builders '' --option substitute false)
get() { nix build "${opts[@]}" --impure -f check.nix "$1"; }
sources=$(get sources)
iets=$(get hydra-iets)
worker=$(get hydra-evaluator-worker)
nix eval --offline --impure --json -f check.nix journal >journal.json
"$worker/bin/hydra-evaluator-worker" --validate-journal "$PWD/journal.json"
jq -er '.profiles[0].evaluationArgs[]' journal.json >args
mapfile -t args <args
nix key generate-secret --key-name recipe-check >staging.key
nix key convert-secret-to-public <staging.key >public
drvs=() outputs=()
for lane in a b; do
  source=$sources/$lane.nix
  drv=$(nix-instantiate --impure --add-root "$PWD/$lane.drv" "$source" -A ci.job)
  drv=$(realpath "$drv")
  "$iets/bin/iets" eval-jobs "${args[@]}" --eval-store daemon --option allow-import-from-derivation false --max-jobs 0 "$source" >"$lane.report"
  jq -es --arg drv "$drv" 'length == 1 and (.[0] | .attrPath == ["release","artifact"] and
    .drvPath == $drv and (.outputs | keys) == ["out"])' "$lane.report" >/dev/null
  drvs+=("$drv")
done
cache="file://$PWD/inputs"
nix copy --derivation --to "$cache?secret-key=$PWD/staging.key&compression=none" "${drvs[@]}"
rm staging.key
nix store verify --store "$cache" --recursive --sigs-needed 1 --option trusted-public-keys "$(<public)" "${drvs[@]}"
nix path-info --store "$cache" --recursive "${drvs[@]}" >closure
for lane in a b; do
  result=$(nix build "${opts[@]}" "$(realpath "$lane.drv")^out")
  [[ $result == "$(jq -er .outputs.out "$lane.report")" ]]
  if grep -Fxq "$result" closure; then exit 1; fi
  outputs+=("$result")
  cp "$result" "$lane.output"
done
printf '%s\n' '* Reproducible builds (build)' '* Signed storage (storage)' | cmp - a.output
echo '{"build":"Reproducible builds","storage":"Signed storage"}' | cmp - b.output
catalog=$(grep -E '^/nix/store/[a-z0-9]{32}-catalog.json$' closure)
rm "inputs/${catalog:11:32}.narinfo"
if XDG_CACHE_HOME="$work/new" nix path-info --store "$cache" --recursive "${drvs[@]}" >out 2>err; then exit 1; fi
grep -Fq "$catalog" err
# A separate local artifact publication check, not Hydra or provider evidence.
# Drop both private keys before recovery and never trust the publisher store.
for key in publisher wrong; do
  nix key generate-secret --key-name catalog-results >"$key.key"
  nix key convert-secret-to-public <"$key.key" >"$key.pub"
done
artifacts="file://$PWD/artifacts"
nix copy --offline --to "$artifacts?secret-key=$PWD/publisher.key&compression=none" "${outputs[@]}"
rm publisher.key wrong.key
for path in "${outputs[@]}"; do
  if nix store verify --store "$artifacts" --sigs-needed 1 --option trusted-public-keys "$(<wrong.pub)" "$path" >log 2>&1; then exit 1; fi
  if ! grep -Fq "$path" log || ! grep -Eq 'untrusted|signature' log; then
    cat log >&2
    exit 1
  fi
  nix store verify --store "$artifacts" --sigs-needed 1 --option trusted-public-keys "$(<publisher.pub)" "$path"
  reader=$(mktemp -d "$work/reader.XXXXXXXX")
  nix copy --offline --from "$artifacts" --to "local?root=$reader" --option require-sigs true \
    --option trusted-public-keys "$(<publisher.pub)" "$path"
  cmp "$path" "$reader$path"
  original=$(nix hash path --type sha256 "$path")
  restored=$(nix hash path --type sha256 "$reader$path")
  [[ -n $original && $original == "$restored" ]]
done
echo 'Independent catalog consumer: selected derivations, signed inputs, missing input, wrong key and cold output recovery checked'
