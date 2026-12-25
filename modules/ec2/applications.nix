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
  applicationRole = import ../nixos/static-role.nix {
    inherit hydra inventory;
    inherit (group) fleet;
    inherit (deployment) writer;
    localWriterProxy = patroni;
    cache = {
      inherit (deployment) region;
      bucket = deployment.cache_bucket;
    };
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
    { modulesPath, ... }:
    {
      imports = [
        (modulesPath + "/virtualisation/amazon-image.nix")
        (applicationRole name)
      ]
      ++ lib.optional patroni writerProxy
      ++ lib.optionals (inventory.hosts.${name}.role == "control") (
        [
          ./ingress.nix
          (import ./evaluator-pool.nix {
            inherit inventory;
            addresses = lib.mapAttrs (_: h: h.ip) inventory.hosts;
          })
        ]
        ++ lib.optional (!patroni) ./gate.nix
        ++ lib.optional (lib.length inventory.staging.hosts > 2) (
          import ./service-pool.nix {
            inherit hydra name inventory;
          }
        )
      );
      system.stateVersion = "26.11";
      virtualisation.amazon-init.enable = false;
      users.users.root.openssh.authorizedKeys.keys = [ deployment.ssh_public_key ];
      networking = {
        hostName = name;
        useDHCP = true;
        hosts = group.hostMap;
      };
      services = {
        amazon-ssm-agent.enable = true;
        openssh.settings = {
          PasswordAuthentication = false;
          KbdInteractiveAuthentication = false;
        };
      };
    };
in
lib.mapAttrs (
  name: _:
  nixpkgs.lib.nixosSystem {
    inherit system;
    modules = [ (application name) ];
  }
) inventory.hosts
