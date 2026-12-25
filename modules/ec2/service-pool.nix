# Only grouped controllers with more than two installed control machines.
{
  hydra,
  name,
  inventory,
}:
{ pkgs, lib, ... }:
let
  # Don't assume control2 is in another AZ. Prefer a third zone for the
  # first spare if one exists. The inventory already checked the spread.
  controls = inventory.staging.hosts;
  zone = n: inventory.hosts.${n}.az;
  first = builtins.head controls;
  other = lib.findFirst (n: zone n != zone first) (throw "Missing second controller AZ") controls;
  floor = [
    first
    other
  ];
  overflow = lib.subtractLists floor controls;
  spare = lib.findFirst (
    n: !(builtins.elem (zone n) (map zone floor))
  ) (builtins.head overflow) overflow;
  base = builtins.elem name floor;
  previous = lib.optionals (!base) (floor ++ lib.optional (name != spare) spare);
  lanes = builtins.attrNames inventory.endpoints.evaluators;
  pollers = [ "hydra-scheduler" ] ++ map (lane: "hydra-reconcile-${lane}") lanes;
  managed = [ "hydra-planner" ] ++ pollers;
  observed = managed ++ [
    "hydra-ingress"
    "hydra-gateway"
  ];
  # Use the original executables, flags and installed paths. Wrap only the
  # command, not its dependencies, user, pg.conf binding or restart policy.
  roles = import ../nixos/fleet.nix {
    inherit lib lanes;
    inherit (inventory) endpoints staging;
    packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  };
  armed = "/var/lib/hydra-fleet-install/armed/host";
  supervisor =
    unit:
    let
      inherit (roles.control.systemd.services.${unit}.serviceConfig) ExecStart;
    in
    {
      unitConfig.ConditionPathExists = armed;
      serviceConfig = {
        Type = lib.mkForce "notify";
        NotifyAccess = "main";
        ExecStart = lib.mkForce "${pkgs.python3}/bin/python3 -I -u ${./service_pool.py} supervise ${unit} ${ExecStart}";
      }
      //
        lib.optionalAttrs
          (builtins.elem unit [
            "hydra-planner"
            "hydra-scheduler"
          ])
          {
            RuntimeDirectory = "${unit}-pool";
            RuntimeDirectoryMode = "0700";
          }
      // lib.optionalAttrs (unit == "hydra-planner") {
        KillMode = "mixed";
      };
    };
  controller = pkgs.python3.withPackages (p: [ p.psycopg2 ]);
  dir = "/run/hydra-fleet";
in
{
  systemd.services = lib.optionalAttrs (!base) (lib.genAttrs managed supervisor) // {
    hydra-service-pool = {
      description = "Observe local Hydra health and shared controller demand";
      wantedBy = [ "hydra-fleet.target" ];
      partOf = [ "hydra-fleet.target" ];
      requires = [ "hydra-fleet-config.service" ];
      after = [ "hydra-fleet-config.service" ];
      unitConfig.ConditionPathExists = armed;
      path = [ pkgs.systemd ];
      environment = {
        PGSERVICEFILE = "${dir}/pg.conf";
        HYDRA_POOL_PREVIOUS = lib.concatStringsSep " " previous;
        HYDRA_POOL_OBSERVED = lib.concatStringsSep " " observed;
      };
      serviceConfig = {
        User = "hydra-fleet";
        Group = "hydra-fleet";
        BindReadOnlyPaths = [ "${dir}/private/pg.conf:${dir}/pg.conf" ];
        Type = "exec";
        ExecStart = "${controller}/bin/python3 -I -u ${./service_pool.py} observe ${name}";
        Restart = "always";
        RestartSec = 5;
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        RuntimeDirectory = "hydra-service-pool";
        RuntimeDirectoryMode = "0700";
      };
    };
  };
}
