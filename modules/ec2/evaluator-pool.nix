# Import on each control host. Balance connections to peers of ONE protected
# journal only. A failed TCP check is not permission to kill an active session,
# replay a request, retire a producer or select a successor.
{ inventory, addresses }:
{ lib, ... }:
let
  inherit (inventory) evaluatorPools;
  octet = "(0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])";
  valid =
    ip:
    builtins.isString ip
    && ip != "0.0.0.0"
    && !lib.hasPrefix "127." ip
    && builtins.match "${octet}(\\.${octet}){3}" ip != null;
  ips = map (name: addresses.${name} or null) (lib.concatLists (builtins.attrValues evaluatorPools));
  listener =
    lane: names:
    let
      inherit (inventory.endpoints.evaluators.${lane}) host port;
      server = name: "server ${name} ${addresses.${name}}:${toString port}";
    in
    assert lib.assertMsg (host == "127.0.0.1") "Evaluator proxy must bind loopback";
    ''
      listen hydra-evaluator-${lane}
        bind ${host}:${toString port}
        mode tcp
        balance roundrobin
        default-server check inter 1s fall 2 rise 1
        ${lib.concatMapStringsSep "\n  " server names}
    '';
in
{
  config = lib.mkIf inventory.replicatedEvaluators {
    assertions = [
      {
        assertion = lib.all valid ips && lib.length (lib.unique ips) == lib.length ips;
        message = "Expected one distinct IPv4 address per evaluator listener";
      }
    ];
    services.haproxy = {
      enable = true;
      # Separate defaults before grouped-writer's reset (order 1200). Retry
      # failed TCP connects only; keep the gRPC stream opaque end to end.
      config = lib.mkOrder 1100 ''
        defaults
          mode tcp
          timeout connect 2s
          timeout client 1h
          timeout server 1h
          retries 1
          option redispatch 1
        ${lib.concatStringsSep "\n" (lib.mapAttrsToList listener evaluatorPools)}
      '';
    };
  };
}
