# Runtime boot is gated on an explicit, verified host installation.
{
  hydra,
  nixpkgs,
  deployment,
  group,
}:
let
  inherit (nixpkgs) lib;
  inherit (group) inventory databases;
  system = "x86_64-linux";
  patroni = deployment.profile == "nixos-ha";
  native = deployment ? provider;
  applicationRole = import ../nixos/static-role.nix {
    inherit hydra inventory;
    inherit (group) fleet;
    inherit (deployment) writer;
    localWriterProxy = patroni;
    inherit (group.summary) cache;
    # Use the reserved private addresses directly at proxy startup. No
    # dependency on DNS, and the rendered file can be parsed off-host.
    # Signing keys and receipt bindings stay indexed by logical name.
    stagingBackends = map (name: inventory.hosts.${name}.ip) inventory.staging.hosts;
  };
  writerProxy = import ../nixos/grouped-writer.nix {
    inherit hydra databases;
    inherit (deployment) writer;
  };
  application =
    name:
    let
      node = inventory.hosts.${name};
    in
    {
      imports = [
        (import ../nixos/cloud.nix {
          inherit name node;
          settings = deployment;
        })
        (applicationRole name)
      ]
      ++ lib.optional patroni writerProxy
      ++ lib.optional (native && node.role == "worker") (
        import ../nixos/cloud-cache.nix { inherit deployment; }
      )
      ++ lib.optionals (node.role == "control") (
        [
          ./ingress.nix
          (import ./evaluator-pool.nix {
            inherit inventory;
            addresses = lib.mapAttrs (_: h: h.ip) inventory.hosts;
          })
        ]
        ++ lib.optional native (import ../nixos/cloud-tls.nix { inherit deployment; })
        ++ lib.optional (!patroni) ./gate.nix
        ++ lib.optional (lib.length inventory.staging.hosts > 2) (
          import ./service-pool.nix {
            inherit name inventory;
          }
        )
      );
      networking.hosts = group.hostMap;
    };
in
lib.mapAttrs (
  name: _:
  nixpkgs.lib.nixosSystem {
    inherit system;
    modules = [ (application name) ];
  }
) inventory.hosts
