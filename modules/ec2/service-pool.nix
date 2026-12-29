# Only grouped controllers with more than two installed control machines.
{ name, inventory }:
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
  # Only these two supervisors exchange standby and readiness files.
  coordinated = [
    "hydra-planner"
    "hydra-scheduler"
  ];
  managed = coordinated ++ map (lane: "hydra-reconcile-${lane}") lanes;
  observed = managed ++ [
    "hydra-ingress"
    "hydra-gateway"
  ];
  armed = "/var/lib/hydra-fleet-install/armed/host";
  supervisor =
    unit:
    { hydraCommand, ... }:
    {
      unitConfig.ConditionPathExists = armed;
      serviceConfig = {
        Type = lib.mkForce "notify";
        NotifyAccess = "main";
        ExecStart = lib.mkForce "${pkgs.python3}/bin/python3 -I -u ${monitor} supervise ${unit} ${hydraCommand}";
      }
      // lib.optionalAttrs (builtins.elem unit coordinated) {
        RuntimeDirectory = "${unit}-pool";
        RuntimeDirectoryMode = "0700";
      }
      // lib.optionalAttrs (unit == "hydra-planner") {
        KillMode = "mixed";
      };
    };
  monitor = pkgs.linkFarm "hydra-service-pool" {
    "__main__.py" = ./service_pool.py;
    "host_identity.py" = ./host_identity.py;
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
        LEAN_NUM_THREADS = "2";
        PGSERVICEFILE = "${dir}/pg.conf";
        HYDRA_POOL_PREVIOUS = lib.concatStringsSep " " previous;
        HYDRA_POOL_OBSERVED = lib.concatStringsSep " " observed;
      };
      serviceConfig = {
        User = "hydra-fleet";
        Group = "hydra-fleet";
        BindReadOnlyPaths = [ "${dir}/private/pg.conf:${dir}/pg.conf" ];
        Type = "exec";
        ExecStart = "${controller}/bin/python3 -I -u ${monitor} observe ${name}";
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
