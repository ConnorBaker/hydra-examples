# Provider mocks return arbitrary placeholders for computed VM IDs. Keep
# every configured field from the real plan, including addresses and zones.
{ repo, plan }:
let
  inherit (repo.inputs.nixpkgs) lib;
  inherit (repo.lib) mkCloudFleet mkCloudReceiver;
  azure = plan.provider == "azure";
  arm = "/subscriptions/${plan.account}/resourceGroups/mock/providers/Microsoft.Compute";
  nodes = lib.mapAttrs (
    name: node:
    let
      i = lib.last (lib.splitString "." node.ip);
    in
    assert node.instance_id != "" && node.root_volume != "" && node.resource != "";
    node
    // (
      if azure then
        {
          instance_id = "aaaaaaaa-0000-4000-8888-0000000000${i}";
          disk_id = "dddddddd-0000-4000-8888-0000000000${i}";
          root_volume = "${arm}/disks/${name}";
          resource = "${arm}/virtualMachines/${name}";
        }
      else
        assert node ? disk_id && node ? source_image_id;
        {
          instance_id = "10000000000000000${i}";
          disk_id = "20000000000000000${i}";
          source_image_id = "10000000000000000001";
        }
    )
  ) plan.nodes;
  deployment = plan // {
    inherit nodes;
  };
  group = mkCloudFleet deployment;
  all = group.applicationSystems // group.databaseSystems;
  controller = all.control1.config;
  worker = all.worker1.config;
  fails = v: !(builtins.tryEval (builtins.deepSeq v true)).success;
in
assert import ./cloud-inventory.nix {
  inherit lib deployment;
  inherit (repo.inputs.hydra.lib) groupedPostgres;
};
assert fails (repo.lib.mkStaticEc2 deployment).summary;
assert
  controller.systemd.services.hydra-cloud-tls.unitConfig.ConditionPathExists
  == "/var/lib/hydra-tls/enabled";
assert !(builtins.elem 8082 controller.networking.firewall.allowedTCPPorts);
assert builtins.elem "hydra-cloud-cache.service" worker.systemd.services.hydra-worker.requires;
assert lib.all (m: m.config.services.openssh.enable && !m.config.services.amazon-ssm-agent.enable) (
  builtins.attrValues all
);
{
  inherit deployment;
  inherit (group) summary;
  systems = builtins.mapAttrs (_: m: m.config.system.build.toplevel.drvPath) all;
  receivers = import ./receiver.nix {
    mkStaticEc2 = mkCloudFleet;
    mkEc2Receiver = mkCloudReceiver;
    fresh = deployment;
    inherit (group.inventory) endpoints;
    inherit fails;
  };
}
