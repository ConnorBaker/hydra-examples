# Controllers only. Keep the optional TLS listener independent of staging
# nginx and the writer/evaluator HAProxy: neither needs a certificate.
{ deployment }:
{ lib, pkgs, ... }:
let
  inherit (deployment)
    provider
    hostname
    gateway_ip
    client_cidr
    ;
  gce = provider == "gcp";
  port = if gce then "443" else "8443";
  address = if gce then gateway_ip else "0.0.0.0";
  probe = if gce then "35.191.0.0/16" else "168.63.129.16/32";
  pem = "/var/lib/hydra-tls/gateway.pem";
  # Check the interpolated strings even with provider-side validation.
  octet = "(0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])";
  private = "(10[.]${octet}|172[.](1[6-9]|2[0-9]|3[01])|192[.]168)([.]${octet}){2}";
  # Reject masks extending beyond the private range (e.g. 172.16.0.0/8).
  prefix =
    if lib.hasPrefix "10." client_cidr then
      8
    else if lib.hasPrefix "172." client_cidr then
      12
    else
      16;
  label = "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?";
  proxy = pkgs.replaceVars ./cloud-tls.cfg {
    inherit
      address
      port
      client_cidr
      hostname
      probe
      ;
  };
in
assert gce || provider == "azure";
assert (
  builtins.match "${label}([.]${label})+" hostname != null
  && builtins.stringLength hostname <= 253
  && builtins.match "${private}/(8|9|[12][0-9]|3[0-2])" client_cidr != null
  && lib.toInt (lib.last (lib.splitString "/" client_cidr)) >= prefix
  && builtins.match private gateway_ip != null
);
{
  # The shared guard also serves the EC2 ALB, so it binds wildcard. Keep
  # both cleartext ports local even with ingress off or the GCE image.
  networking.firewall = {
    enable = true;
    extraCommands = ''
      ip46tables -I nixos-fw ! -i lo -p tcp -m multiport --dports 8080,8082 -j DROP
      iptables -A nixos-fw -p tcp --dport ${port} -s ${client_cidr} -j nixos-fw-accept
      iptables -A nixos-fw -p tcp --dport ${port} -s ${probe} -j nixos-fw-accept
    '';
  };
  networking.interfaces = lib.mkIf gce {
    lo.useDHCP = false;
    lo.ipv4.routes = [
      {
        type = "local";
        address = gateway_ip;
        prefixLength = 32;
        options.table = "local";
      }
    ];
  };
  # Preinstall the unit while both the provider and this root-only marker
  # are still closed. Opening the LB does not redeploy a running fleet.
  systemd.services.hydra-cloud-tls = {
    description = "Private Hydra HTTPS";
    wantedBy = [ "hydra-fleet.target" ];
    partOf = [ "hydra-fleet.target" ];
    wants = [ "network-online.target" ];
    requisite = [ "hydra-ingress.service" ];
    after = [
      "network-online.target"
      "hydra-ingress.service"
    ];
    unitConfig.ConditionPathExists = "/var/lib/hydra-tls/enabled";
    serviceConfig = {
      Type = "exec";
      DynamicUser = true;
      LoadCredential = "gateway.pem:${pem}";
      ExecStartPre = "${lib.getExe pkgs.curl} --noproxy '*' -fsS --max-time 4 -o /dev/null http://127.0.0.1:8082/api/v1/ready";
      ExecStart = "${lib.getExe pkgs.haproxy} -db -f ${proxy}";
      AmbientCapabilities = lib.optional gce "CAP_NET_BIND_SERVICE";
      PrivateTmp = true;
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      LimitCORE = 0;
      Restart = "on-failure";
      RestartSec = 5;
    };
  };
}
