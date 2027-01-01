{ hydra, nixpkgs }:
{
  deployment,
  workload ? null,
}:
let
  inherit (nixpkgs) lib;
  group = import ./inventory.nix {
    inherit lib deployment workload;
    inherit (hydra.lib) groupedPostgres;
  };
  inherit (group) inventory databases;
  settings = deployment;
  patroni = deployment.profile == "nixos-ha";
  native = deployment ? provider;
  addresses = lib.mapAttrs (_: h: h.ip) inventory.hosts;
  applicationRole = import ../nixos/static-role.nix {
    inherit hydra inventory workload;
    inherit (group) fleet;
    inherit (deployment) writer;
    localWriterProxy = patroni;
    inherit (group.summary) cache;
    # Start proxies without DNS; keep signing keys and receipts indexed by name.
    stagingBackends = map (name: addresses.${name}) inventory.staging.hosts;
  };
  writerProxy = import ../nixos/grouped-writer.nix {
    inherit hydra databases;
    inherit (deployment) writer;
  };
  application = name: node: [
    {
      imports = [
        (import ../nixos/cloud.nix { inherit name node settings; })
        (applicationRole name)
      ]
      ++ lib.optional patroni writerProxy
      ++ lib.optional (native && node.role == "worker") (
        import ../nixos/cloud-cache.nix { inherit deployment; }
      )
      ++ lib.optionals (node.role == "control") (
        [
          (import ./ingress.nix { inherit (group.spec) project; })
          (import ./evaluator-pool.nix { inherit inventory addresses; })
        ]
        ++ lib.optional native (import ../nixos/cloud-tls.nix { inherit deployment; })
        ++ lib.optional (!patroni) ./gate.nix
      );
      networking.hosts = group.hostMap;
    }
  ];
  database = name: node: [
    (import ../nixos/ec2.nix { inherit name node settings; })
    (import ../nixos/patroni.nix {
      inherit
        hydra
        name
        settings
        group
        ;
    })
  ];
  systems =
    modulesFor:
    lib.mapAttrs (
      name: node:
      lib.nixosSystem {
        system = "x86_64-linux";
        modules = modulesFor name node;
      }
    );
in
group
// {
  applicationSystems = systems application inventory.hosts;
  databaseSystems = systems database databases;
}
