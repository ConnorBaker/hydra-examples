# Run the actual operator and chart on a disposable API, without any nodes.
{
  pkgs,
  hydra,
  render,
  eksFiles,
}:
let
  inherit (pkgs) lib;
  aws = render null;
  example = lib.importJSON ../../examples/eks-fleet/example.tfvars.json;
  fixed = {
    control_cpu_targets = null;
    listener_cpu_targets = null;
  };
  elastic = {
    inherit (example) control_cpu_targets;
    listener_cpu_targets = null;
    service_groups = {
      fleet-0 = "us-east-2a";
      fleet-1 = "us-east-2b";
    };
  };
  service_groups = {
    service1 = "eastus2-1";
    service2 = "eastus2-2";
  };
  # Include native cache workloads with real sidecars, warm and cold slots.
  native = {
    region = "eastus2";
    repository = "test.azurecr.io/hydra";
    inherit (example) shared_evaluation control_cpu_targets;
    inherit service_groups;
    zones = builtins.attrValues service_groups;
    listener_cpu_targets = {
      eval-a = 55;
      eval-b = 70;
    };
    builder_pools = lib.mapAttrs (
      name: pool: pool // { warm_workers = if name == "steady" then 1 else 0; }
    ) example.builder_pools;
    cache_bucket = "hydra";
    cache = {
      provider = "azure";
      account = "examplecache";
      bucket = "hydra";
      region = "eastus2";
      reader = "22222222-2222-2222-2222-222222222222";
      writer = "55555555-5555-5555-5555-555555555555";
      tenant = "33333333-3333-3333-3333-333333333333";
    };
  };
  regular =
    native
    // fixed
    // {
      builder_pools = lib.mapAttrs (
        _: pool: pool // { capacity_type = "ON_DEMAND"; }
      ) native.builder_pools;
    };
  # Match HYDRA_CONTROL in deploy-eks-fleet, independently of replica ceilings.
  profile = plan: fleet: {
    inherit fleet;
    settings = {
      inherit (plan) control_cpu_targets listener_cpu_targets service_groups;
      native = (plan.cache or null) != null;
    };
  };
  portable = plan: profile plan (render plan);
in
pkgs.runCommand "hydra-kubernetes-releases" {
  nativeBuildInputs = with pkgs; [
    etcd
    kubernetes
    kubernetes-helm
    kubectl
    openssl
    curl
    jq
    python3
  ];
  HYDRA_GROUPED_CHART = hydra.lib.groupedChart;
  EKS_FILES = eksFiles;
  FLEET_OBJECT = hydra.lib.groupedJSON;
  workerTrial = ./workers.sh;
  operator = "${eksFiles}/control-install.py";
  budget = "${eksFiles}/control-capacity.json";
  trial = ./release.py;
  profiles = pkgs.writeText "profiles.json" (
    builtins.toJSON {
      fixed = profile (elastic // fixed) aws.noexternal-noload-noshared;
      elastic = profile elastic aws.elastic;
      growth = portable native;
      regular = portable regular;
    }
  );
} (builtins.readFile ./release.sh)
