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
  example = lib.importJSON (repo.outPath + "/examples/eks-fleet/example.tfvars.json");
  service_groups = {
    fleet-0 = "us-east-2a";
    fleet-1 = "us-east-2b";
  };
  repository = if native then plan.repository else "example.invalid/hydra";
  pinned = digit: "${repository}@sha256:${lib.concatStrings (lib.replicate 64 digit)}";
  image = pinned "0";
  workerImage = pinned "1";
  inherit (base.shared.inputs) authorities;
  inherit
    (import ./paired.nix {
      inherit lib;
      inherit (repo.lib) eksFleet;
    })
    sources
    ;
  run =
    sharedEvaluation: builderPools: external:
    let
      f = import base.renderer {
        inherit lib sharedEvaluation builderPools;
        portable = native;
      };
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
        zones = if native then plan.zones else builtins.attrValues service_groups;
      };
      builders = f.mkBuilders (
        {
          inherit workerImage warmWorkers receiptA;
          inherit nativeCache;
          cacheImage = if native then pinned "2" else image;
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
  elastic = {
    inherit (example) control_cpu_targets;
    inherit service_groups;
    listener_cpu_targets = null;
  };
  fresh =
    settings:
    let
      grow = (settings.listener_cpu_targets or null) != null;
      bundles =
        if native then
          run plan.shared_evaluation plan.builder_pools grow
        else
          run example.shared_evaluation freshPools grow;
      overlay = import (repo.outPath + "/examples/eks-fleet/control-scaling.nix") {
        inherit lib settings;
      };
    in
    lib.mapAttrs (k: bundle: if k == "builders" then bundle else overlay bundle) bundles;
  profiles = lib.cartesianProduct (
    lib.genAttrs [ "shared" "load" "external" ] (_: [
      true
      false
    ])
  );
  name = args: lib.concatStringsSep "-" (lib.mapAttrsToList (k: v: if v then k else "no${k}") args);
in
if native then
  fresh (plan // { inherit native; })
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
    elastic = fresh elastic;
    listener-growth = fresh (
      elastic
      // {
        listener_cpu_targets = {
          eval-a = 55;
          eval-b = 70;
        };
      }
    );
  }
