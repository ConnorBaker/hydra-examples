# Test the shared projection on the actual provider plan (with distinct test
# incarnation IDs). Call once per Azure/GCP profile after remapping mock IDs.
{
  lib,
  deployment,
  groupedPostgres,
}:
let
  project =
    d:
    (import ../../modules/ec2/inventory.nix {
      inherit lib groupedPostgres;
      deployment = d;
    }).summary;
  rejected =
    patch:
    !(builtins.tryEval (builtins.deepSeq (project (lib.recursiveUpdate deployment patch)) true))
    .success;
  summary = project deployment;
  inherit (deployment) nodes cache provider;
  azure = provider == "azure";
  patroni = deployment.profile == "nixos-ha";
in
assert summary.provider == provider && summary.cache == cache && !(summary ? ami);
assert lib.all (
  name:
  removeAttrs (summary.hosts // summary.databases).${name} [
    "slot"
    "lane"
  ] == nodes.${name}
) (builtins.attrNames nodes);
assert summary.hosts.worker1.slot == "worker-a";
assert summary.hosts.evaluator2.lane == "b";
assert summary.databases == lib.filterAttrs (_: n: n.role == "database") nodes;
assert !(builtins.hasAttr deployment.receiver_ipv4 summary.hostMap);
assert lib.all rejected (
  [
    { profile = "managed-ec2"; }
    { provider = if azure then "gcp" else "azure"; }
    { image = "ami-0123456789abcdef0"; }
    { writer = "bad\nuser=admin"; }
    { warm_workers = 33; }
    { ssh_public_key = deployment.ssh_public_key + "\nextra"; }
    { receiver_ipv4 = nodes.control1.ip; }
    { cache.reader = cache.writer; }
    { cache.password = "invalid"; }
    { nodes.control1.ip = "192.0.2.34"; }
    { nodes.evaluator1.lane = "b"; }
    { nodes.evaluator1.az = nodes.evaluator2.az; }
    { nodes.worker1.role = "control"; }
    { nodes.worker1.root_volume = nodes.worker2.root_volume; }
    { nodes.worker1.resource = nodes.worker2.resource; }
    { nodes.worker1.instance_id = nodes.worker2.instance_id; }
    { nodes.worker1.instance_id = "i-0123456789abcdef0"; }
    { nodes.worker1.ip = nodes.worker2.ip; }
    { nodes.worker1.disk_gib = 2; }
    { nodes.worker1.disk_id = nodes.control1.disk_id; }
    { nodes.worker1.disk_id = 123; }
    { nodes.worker1.disk_id = "18446744073709551616"; }
    { nodes.worker1.source_image_id = "123"; }
  ]
  ++ lib.optional patroni { nodes.db1.az = nodes.db3.az; }
);
true
