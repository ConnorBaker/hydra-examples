# Real grouped database and proxy modules, with disposable credentials only.
{
  hydra,
  pkgs,
  nodes,
  clients,
}:
let
  inherit (pkgs) lib;
  inherit (import ./infra.nix { inherit pkgs; }) tlsCerts writer;
  databases = lib.genAttrs [ "db1" "db2" "db3" ] (name: {
    role = "database";
    ip = nodes.${name}.networking.primaryIPAddress;
  });
  settings = {
    static_fleet = { };
    nodes = databases // clients;
  };
  database = name: _: {
    imports = [
      (import ../../modules/nixos/patroni.nix {
        inherit hydra name settings;
        interface = "eth1";
      })
    ];
    virtualisation.memorySize = 1536;
    boot.kernel.sysctl."vm.overcommit_memory" = 1;
    environment.systemPackages = [ pkgs.postgresql ];
    # Fixture material only. Exercise the real /var -> /run preparation.
    systemd.services.hydra-patroni-credentials.preStart = ''
      umask 077
      cd /var/lib
      mkdir -p hydra-secrets
      cd hydra-secrets
      cp ${tlsCerts}/server.{crt,key} .
      printf %s fixture-admin >admin
      printf %s fixture-replication >replication
    '';
  };
in
{
  nodes = lib.mapAttrs database databases;
  proxy = import ../../modules/nixos/grouped-writer.nix { inherit hydra databases writer; };
  driver = ''
    db_addresses = ${builtins.toJSON (lib.mapAttrs (_: d: d.ip) databases)}
    db_nodes = {node.name: node for node in (db1, db2, db3)}
  ''
  + builtins.readFile ./patroni.py;
}
