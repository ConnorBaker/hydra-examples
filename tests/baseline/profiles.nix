# Ten deployment profiles measured on a1859a7. Render through the installer's
# allowlist; the ordinary paired and shared projections also cover direct imports.
{
  repo,
  base,
  plan ? null,
}:
let
  inherit (repo.inputs.nixpkgs) lib;
  native = plan != null;
  nativeCache = if native then plan.cache else null;
  inherit (import (repo.outPath + "/tests/fleet/builder-pools.nix") { inherit lib; })
    loadPools
    freshPools
    ;
  inherit
    (import (repo.outPath + "/nix/eks-renderer.nix") {
      inherit lib;
      inherit (repo.inputs.hydra.lib) groupedPostgres groupedKubernetes;
    })
    renderer
    ;
  run =
    sharedEvaluation: builderPools: external:
    let
      f = import renderer {
        inherit lib sharedEvaluation builderPools;
        portable = native;
      };
      inherit
        (import ./paired.nix {
          inherit lib;
          eksFleet = repo.lib.eksFleet;
        })
        sources
        ;
      image = "${
        if native then plan.repository else "example.invalid/hydra"
      }@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
      workerImage = "${
        if native then plan.repository else "example.invalid/hydra"
      }@sha256:${lib.concatStrings (lib.replicate 64 "1")}";
      inherit (base.shared.inputs) authorities;
      setup = f.setupAConfig { authorityA = builtins.head authorities; };
      withRoster =
        r:
        lib.recursiveUpdate r {
          managedWarmQueue = {
            rule.placements = setup.rule.placements;
            destination.resourceLimits = setup.realizationResourceLimits;
          };
        };
      receiptA = withRoster base.paired.receiptA;
      receiptB = withRoster (
        if sharedEvaluation then base.shared.inputs.receiptB else base.paired.receiptB
      );
      albVpcCidr = if external && !native then "10.42.0.0/16" else null;
      warmWorkers = f.baseline;
      deploymentUids = lib.genAttrs (builtins.attrNames f.slots) (n: "uid-${n}");
    in
    {
      foundation = f.mkFoundation {
        inherit image albVpcCidr nativeCache;
        includeBuiltInStaging = !external;
      };
      evals = f.mkEvaluators {
        inherit image sources authorities;
        zones =
          if native then
            plan.zones
          else
            [
              "us-east-2a"
              "us-east-2b"
            ];
      };
      builders = f.mkBuilders (
        {
          inherit workerImage warmWorkers receiptA;
          inherit nativeCache;
          cacheImage =
            if native then "${plan.repository}@sha256:${lib.concatStrings (lib.replicate 64 "2")}" else image;
          cacheBucket = if native then plan.cache_bucket else "hydra-bucket";
          region = if native then plan.region else "us-east-2";
          advertisedDerivationCaches.builder = if external then "https://staging.invalid" else f.stagingUrl;
          trustedPublicKeys = [ "staging-1:AAAA" ];
        }
        // lib.optionalAttrs external {
          inputCacheSecret = "staging-netrc";
          inputCacheCaSecret = "staging-ca";
        }
        // lib.optionalAttrs (external && !native) {
          cacheEndpoint = "https://cache.invalid";
          compression = "none";
          cacheCredentialsSecret = "credentials";
        }
      );
      control = f.mkControlPlane (
        {
          inherit
            image
            authorities
            sources
            receiptA
            receiptB
            deploymentUids
            albVpcCidr
            warmWorkers
            ;
        }
        // lib.optionalAttrs (external && !native) {
          hostname = "hydra.invalid";
          certificateArn = "arn:aws:acm:us-east-2:123456789012:certificate/abc";
        }
      );
    };
  # example.tfvars.json, and its opt-in growth variant. The installer overlays
  # services after rendering; builders must not pass through the overlay.
  fresh =
    grow:
    let
      bundles =
        if native then
          run plan.shared_evaluation plan.builder_pools ((plan.listener_cpu_targets or null) != null)
        else
          run true freshPools grow;
      overlay = import (repo.outPath + "/examples/eks-fleet/control-scaling.nix") {
        inherit lib;
        settings =
          if native then
            plan // { inherit native; }
          else
            {
              service_groups = {
                fleet-0 = "us-east-2a";
                fleet-1 = "us-east-2b";
              };
              control_cpu_targets = {
                gateway = 65;
                highs = 70;
                coordinator = 75;
              };
              listener_cpu_targets =
                if grow then
                  {
                    eval-a = 55;
                    eval-b = 70;
                  }
                else
                  null;
            };
      };
    in
    lib.mapAttrs (k: bundle: if k == "builders" then bundle else overlay bundle) bundles;
  profiles = lib.cartesianProduct {
    shared = [
      true
      false
    ];
    load = [
      true
      false
    ];
    external = [
      true
      false
    ];
  };
  name = args: lib.concatStringsSep "-" (lib.mapAttrsToList (k: v: if v then k else "no${k}") args);
in
if native then
  fresh false
else
  builtins.listToAttrs (
    map (
      args:
      lib.nameValuePair (name args) (
        run args.shared (if args.load then loadPools else null) args.external
      )
    ) profiles
  )
  // {
    elastic = fresh false;
    listener-growth = fresh true;
  }
