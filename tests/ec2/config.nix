{
  hydra,
  system,
  mkEc2Fleet,
  nixosHaFixture,
  pkgs,
}:

let
  hostDecoder = hydra.packages.${system}.hydra-lean-runtime.interpreterFor [
    "services/scheduler-postgres/HydraSchedulerPostgresMain.lean"
  ];
  haFleet = mkEc2Fleet nixosHaFixture;
  managedFleet = mkEc2Fleet {
    profile = "managed-ec2";
    region = "us-east-2";
    cache_bucket = "hydra-fixture-cache";
    writer = "rds.example.internal";
    execution = "10.42.0.20";
    inherit (nixosHaFixture) ssh_public_key;
    nodes = {
      inherit (nixosHaFixture.nodes) execution front1 front2;
    };
  };
  database = haFleet.db1.config;
  execution = haFleet.execution.config;
  frontend = haFleet.front1.config;
in
assert database.services.patroni.settings.bootstrap.dcs.synchronous_mode_strict;
assert database.services.etcd.enable;
assert execution.systemd.services.hydra-cloud-worker.serviceConfig.ExecStart != "";
assert builtins.elem "hydra-cache-publish.socket"
  execution.systemd.services.hydra-cloud-worker.requires;
assert execution.systemd.sockets.hydra-cache-publish.socketConfig.SocketMode == "0600";
assert !(frontend.systemd.sockets ? hydra-cache-publish);
assert frontend.systemd.services.hydra-cloud-controller.serviceConfig.User == "hydra-cloud";
assert builtins.elem 8080 frontend.networking.firewall.allowedTCPPorts;
assert !managedFleet.front1.config.services.haproxy.enable;
assert
  managedFleet.execution.config.systemd.services.hydra-cloud-worker.serviceConfig.ExecStart != "";
pkgs.runCommand "hydra-ec2-config" { } ''
  ${hostDecoder}/bin/hydra-lean --run ${./HostConfig.lean} \
    ${hydra}/docs/manual/HydraDocs/Deployment/Autoscaling.lean
  touch $out
''
