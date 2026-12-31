# Only the filtered port is reachable through the grouped EC2 security group.
{ project }:
{ pkgs, ... }:
let
  python = pkgs.python3.withPackages (p: [ p.aiohttp ]);
  program = pkgs.linkFarm "hydra-ingress-python" {
    "__main__.py" = ./ingress.py;
    "runner.py" = ../hydra/runner.py;
  };
in
{
  networking.firewall.allowedTCPPorts = [ 8082 ];
  systemd.services.hydra-ingress = {
    environment.PROJECT = project;
    wantedBy = [ "hydra-fleet.target" ];
    partOf = [ "hydra-fleet.target" ];
    requires = [ "hydra-fleet-config.service" ];
    after = [
      "hydra-fleet-config.service"
      "hydra-gateway.service"
    ];
    serviceConfig = {
      DynamicUser = true;
      NoNewPrivileges = true;
      PrivateTmp = true;
      ProtectSystem = "strict";
      LoadCredential = "group:/run/hydra-fleet/host-group.json";
      Restart = "on-failure";
      ExecStart = "${python}/bin/python3 -I ${program}";
    };
  };
}
