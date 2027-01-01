# Provider mocks return arbitrary placeholders for computed VM IDs. Keep
# every configured field from the real plan, including addresses and zones.
{
  repo,
  plan,
  vm ? repo,
  split ? false,
}:
let
  inherit (repo.inputs.nixpkgs) lib;
  inherit (vm.lib) mkCloudFleet;
  inherit (repo.lib) mkCloudReceiver;
  inherit (plan) provider cache;
  azure = provider == "azure";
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
  inherit (group) summary;
  all = group.applicationSystems // group.databaseSystems;
  # On every voter, check these roles exactly, including control1's probes.
  grant =
    db: role: ip:
    "hostssl ${db} hydra_${role} ${ip}/32 scram-sha-256";
  journal = lane: host: grant "journal_${lane}" "eval_${lane}" nodes.${host}.ip;
  selected =
    rule:
    builtins.match "[^ ]+ [^ ]+ (postgres|replicator|hydra_(control|worker|observer)) .*" rule == null;
  expected = [
    (grant "postgres,managed" "admin" nodes.control1.ip)
    (journal "a" "control1")
    (journal "b" "control1")
    (journal "a" "evaluator1")
    (journal "b" "evaluator2")
    (journal "a" "evaluator3")
    (journal "b" "evaluator4")
    (grant "source_a,source_b,ledger_a,ledger_b,managed" "receiver" plan.receiver_ipv4)
  ];
  # Check each role alongside its own toplevel in the bounded harness.
  checked = builtins.mapAttrs (
    name: machine:
    let
      cfg = machine.config;
    in
    assert
      nodes.${name}.role != "database"
      || builtins.filter selected cfg.services.patroni.settings.postgresql.pg_hba == expected;
    assert cfg.services.openssh.enable && !cfg.services.amazon-ssm-agent.enable;
    assert
      name != "control1"
      || (
        cfg.systemd.services.hydra-cloud-tls.unitConfig.ConditionPathExists == "/var/lib/hydra-tls/enabled"
        && !(builtins.elem 8082 cfg.networking.firewall.allowedTCPPorts)
      );
    assert
      name != "worker1"
      || builtins.elem "hydra-cloud-cache.service" cfg.systemd.services.hydra-worker.requires;
    cfg
  ) all;
  fails = v: !(builtins.tryEval (builtins.deepSeq v true)).success;
  # Apply identity counterexamples to the same public constructor as the
  # positive plan. Force the summary, without evaluating extra NixOS hosts.
  rejected = patch: fails (mkCloudFleet (lib.recursiveUpdate deployment patch)).summary;
  physical =
    _: node:
    removeAttrs node [
      "slot"
      "lane"
    ];
  collision = field: { nodes.worker1.${field} = nodes.worker2.${field}; };
in
assert summary.provider == provider && summary.cache == cache && !(summary ? ami);
assert lib.mapAttrs physical (summary.hosts // summary.databases) == nodes;
assert summary.hosts.worker1.slot == "worker-a";
assert summary.hosts.evaluator2.lane == "b";
assert summary.databases == lib.filterAttrs (_: n: n.role == "database") nodes;
assert builtins.attrNames all == builtins.attrNames nodes;
assert !(builtins.hasAttr deployment.receiver_ipv4 summary.hostMap);
assert lib.all rejected (
  [
    { profile = "managed-ec2"; }
    { provider = if provider == "azure" then "gcp" else "azure"; }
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
    (collision "root_volume")
    (collision "resource")
    (collision "instance_id")
    (collision "ip")
    { nodes.worker1.instance_id = "i-0123456789abcdef0"; }
    { nodes.worker1.disk_gib = 2; }
    { nodes.worker1.disk_id = nodes.control1.disk_id; }
    { nodes.worker1.disk_id = 123; }
    { nodes.worker1.disk_id = "18446744073709551616"; }
    { nodes.worker1.source_image_id = "123"; }
  ]
  ++ lib.optional (deployment.profile == "nixos-ha") { nodes.db1.az = nodes.db3.az; }
);
assert fails (vm.lib.mkStaticEc2 deployment).summary;
assert all ? control1 && all ? worker1;
assert split || lib.all (cfg: builtins.seq cfg true) (builtins.attrValues checked);
{
  inherit deployment summary;
  systems = builtins.mapAttrs (_: cfg: cfg.system.build.toplevel.drvPath) checked;
  receivers = import ./receiver.nix {
    mkStaticEc2 = mkCloudFleet;
    mkEc2Receiver = mkCloudReceiver;
    fresh = deployment;
    inherit (group.inventory) endpoints;
    inherit lib fails;
  };
}
