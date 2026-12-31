# Package only the site overlay. Both application libraries are sanctioned
# public inputs; never evaluate a live checkout containing operator state.
{
  lib,
  groupedPostgres,
  groupedKubernetes,
  workload ? null,
}:
let
  source = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../examples/eks-fleet/pools.nix
      ../examples/eks-fleet/config.nix
      ../examples/eks-fleet/manifests.nix
      ../modules/eks/cloud-cache.nix
      ../modules/hydra/cache-gateway.nix
      ../modules/hydra/policy.nix
    ];
  };
in
{
  inherit source;
  renderer = builtins.toFile "hydra-site.nix" ''
    args: import ${source}/examples/eks-fleet/manifests.nix (args // {
      groupedPostgres = ${groupedPostgres};
      groupedKubernetes = ${groupedKubernetes};
      workload = builtins.fromJSON ${lib.strings.escapeNixString (builtins.toJSON workload)};
      portable = (args.portable or false) || ${lib.boolToString (workload != null)};
    })
  '';
}
