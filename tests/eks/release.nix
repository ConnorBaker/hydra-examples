# Run the actual operator and chart on a disposable API, without any nodes.
{
  pkgs,
  hydra,
  source,
  eksFleet,
}:
let
  inherit (pkgs) lib;
  repo = {
    inputs = {
      inherit hydra;
      nixpkgs = { inherit lib; };
    };
    outPath = source;
    lib = { inherit eksFleet; };
  };
  base = import ../baseline/projection.nix repo;
  render = plan: import ../baseline/profiles.nix { inherit repo base plan; };
  aws = render null;
  # Include native cache workloads with real sidecars, warm and cold slots.
  native = {
    region = "eastus2";
    repository = "test.azurecr.io/hydra";
    shared_evaluation = true;
    zones = [
      "eastus2-1"
      "eastus2-2"
    ];
    service_groups = {
      service1 = "eastus2-1";
      service2 = "eastus2-2";
    };
    control_cpu_targets = {
      coordinator = 75;
      gateway = 65;
      highs = 70;
    };
    listener_cpu_targets = {
      eval-a = 55;
      eval-b = 70;
    };
    builder_pools = lib.mapAttrs (
      name: pool: pool // { warm_workers = if name == "steady" then 1 else 0; }
    ) (lib.importJSON ../../examples/eks-fleet/example.tfvars.json).builder_pools;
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
in
pkgs.runCommand "hydra-kubernetes-releases" {
  nativeBuildInputs = with pkgs; [
    etcd
    kubernetes
    kubernetes-helm
    kubectl
    openssl
    curl
    python3
  ];
  HYDRA_GROUPED_CHART = hydra.lib.groupedChart;
  operator = ../../examples/eks-fleet/control-install.py;
  budget = ../../examples/eks-fleet/control-capacity.json;
  trial = ./release.py;
  profiles = pkgs.writeText "profiles.json" (
    builtins.toJSON {
      fixed = aws.noexternal-noload-noshared;
      inherit (aws) elastic;
      growth = render native;
      regular = render (
        native
        // {
          control_cpu_targets = null;
          listener_cpu_targets = null;
          builder_pools = lib.mapAttrs (
            _: pool: pool // { capacity_type = "ON_DEMAND"; }
          ) native.builder_pools;
        }
      );
    }
  );
} (builtins.readFile ./release.sh)
