{
  lib,
  builderPools ? null,
  sharedEvaluation ? false,
  installer ? false,
  portable ? false,
}:
let
  cfg = import ./config.nix {
    inherit
      lib
      builderPools
      sharedEvaluation
      installer
      ;
  };
  constructors = import ../../modules/eks/constructors.nix {
    inherit lib;
    inherit (cfg) namespace;
  };
  common = { inherit lib cfg constructors; };
  networking = import ../../modules/eks/networking.nix common;
  daemon = import ../../modules/eks/daemon.nix { inherit constructors portable; };
in
cfg
// {
  cacheReader =
    { cache, image }:
    import ../../modules/eks/cloud-cache.nix {
      inherit lib cache image;
      reader = true;
    };
  mkFoundation = import ../../modules/eks/foundation.nix (common // { inherit networking daemon; });
  mkEvaluators = import ../../modules/eks/evaluators.nix (common // { inherit daemon; });
  mkBuilders = import ../../modules/eks/builders.nix (common // { pooled = builderPools != null; });
  mkControlPlane = import ../../modules/eks/control-plane.nix {
    inherit cfg constructors networking;
    privatePostgres = import ./private-postgres.nix;
  };
}
