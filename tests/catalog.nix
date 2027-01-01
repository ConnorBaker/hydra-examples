# The independent consumer must match the release catalog on *both* the
# deployment platform and the requested test host. A project.nix can branch
# on pkgs, so checking only the x86_64 identity is not enough on ARM.
{ consumer, system }:
let
  recipes = consumer.inputs.recipes;
  template = import ../templates/project/project.nix;
  config = import (consumer.outPath + "/project.nix");
  site = recipes.lib.mkSite template;
  compile = system: configuration: recipes.lib.mkWorkload { inherit system configuration; };
  deployment = compile "x86_64-linux" config;
  package = consumer.packages.x86_64-linux.workload-sources;
  identity = consumer.lib.identity.workload;
  compiled = compile system config;
  inherit (compiled) sources spec;
  tools = recipes.inputs.hydra.packages.${system};
in
assert builtins.elem system [
  "x86_64-linux"
  "aarch64-linux"
];
assert builtins.toJSON consumer.lib.identity == builtins.toJSON site.identity;
assert consumer.lib.lanes == site.lanes;
assert package.drvPath == site.packages.x86_64-linux.workload-sources.drvPath;
assert package.drvPath == deployment.sources.drvPath && package.outPath == identity.directory;
assert builtins.all (lane: (deployment.job lane).outPath == identity.inputs.${lane}) [
  "a"
  "b"
];
assert builtins.toJSON deployment.workload == builtins.toJSON identity;
assert builtins.toJSON compiled.workload == builtins.toJSON (compile system template).workload;
{
  inherit sources;
  workload = builtins.fromJSON (
    builtins.unsafeDiscardStringContext (builtins.toJSON compiled.workload)
  );
  inherit (tools) hydra-iets hydra-evaluator-worker;
  journal =
    ((consumer.lib.mkKubernetes { }).bootstrapConfig {
      sources = builtins.mapAttrs (slot: _: {
        source = "${sources}/${slot}.nix";
        inherit (spec) evaluationArgs;
      }) spec.lanes;
      iets = "${tools.hydra-iets}/bin/iets";
    }).eval_a;
}
