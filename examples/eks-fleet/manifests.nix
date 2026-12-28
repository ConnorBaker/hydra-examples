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
  networking = import ../../modules/eks/networking.nix { inherit lib cfg constructors; };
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
  mkFoundation = import ../../modules/eks/foundation.nix {
    inherit
      lib
      cfg
      constructors
      networking
      daemon
      ;
  };
  mkEvaluators = import ../../modules/eks/evaluators.nix {
    inherit
      lib
      cfg
      constructors
      daemon
      ;
  };
  mkBuilders = import ../../modules/eks/builders.nix {
    inherit lib cfg constructors;
    pooled = builderPools != null;
  };
  mkControlPlane = import ../../modules/eks/control-plane.nix {
    inherit cfg constructors networking;
    privatePostgres = import ./private-postgres.nix;
  };
}
