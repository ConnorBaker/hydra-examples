# Opt-in from the independent catalog checkout AFTER realizing and rooting its
# x86_64 workload-sources. Not a flake check: don't make every local evaluation
# depend on those outputs or automatically launch an additional KVM fleet.
{ consumer }:
let
  recipes = consumer.inputs.recipes;
  inherit (recipes.inputs) hydra nixpkgs;
  pkgs = nixpkgs.legacyPackages.x86_64-linux;
  catalog = recipes.lib.mkSite (import ../../templates/project/project.nix);
  inherit (consumer.lib.identity) workload;
  sources = consumer.packages.x86_64-linux.workload-sources;
in
assert builtins.toJSON consumer.lib.identity == builtins.toJSON catalog.identity;
assert consumer.lib.lanes == catalog.lanes;
assert sources.drvPath == catalog.packages.x86_64-linux.workload-sources.drvPath;
import ./. { inherit hydra pkgs workload; }
