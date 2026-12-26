# Compatibility experiment only. Reuse the filtered production renderer, not a
# copy of an operator's working directory. Like the headroom test, widen both
# real local policies here, never in an installation made by the pinned CLI.
{
  pkgs,
  renderer,
  hostMode,
  pooled ? true,
}:
let
  model = pkgs.runCommand "hydra-group-budget-renderer" { } ''
    cp -R ${builtins.dirOf renderer}/../.. "$out"
    chmod -R u+w "$out"
    cd "$out/modules/hydra"
    substituteInPlace demo.nix --replace-fail 'maximum = 4;' 'maximum = 8;'
    ${pkgs.lib.optionalString pooled ''
      # Attach and setup must use the same explicit policy. Derive neither
      # the common limit nor the installer expectation from a setup receipt.
      substituteInPlace default.nix \
        --replace-fail 'inherit (spec) evaluationPlacement;' \
          'inherit (spec) evaluationPlacement;
           evaluationGroupBudget = {
             pool = "evaluators";
             resourceLimits = [ { name = "cpu"; maximum = 8; } ];
             maxPerLane = null;
           };' \
        --replace-fail 'inherit (q) rule;' 'inherit (q) rule evaluationGroupBudget;'
      substituteInPlace installation.nix \
        --replace-fail 'inherit (desired) evaluationPlacement rule;' \
          'inherit (desired) evaluationPlacement rule evaluationGroupBudget;'
    ''}
    ${pkgs.lib.optionalString hostMode ''
      # Both EC2 profiles run elected host reconciliation, not Pod actuators.
      substituteInPlace ../../examples/eks-fleet/config.nix \
        --replace-fail 'elastic = true;' 'elastic = false; scalerElection = true;'
    ''}
  '';
in
"${model}/examples/eks-fleet/manifests.nix"
