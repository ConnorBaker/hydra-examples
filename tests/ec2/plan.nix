# Exercise the deployment outputs from the mocked OpenTofu plans directly.
# The mock provider repeats a single opaque ID across all for_each instances.
# Substitute distinct synthetic identities *only here*; the actual inventory
# renderer must reject aliases, missing fields and malformed provider IDs.
{
  mkStaticEc2,
  mkEc2Receiver,
  plans,
}:
let
  inherit (builtins) all elem attrNames;
  remap =
    d:
    d
    // {
      nodes = builtins.mapAttrs (
        name: node:
        let
          suffix = builtins.substring 0 17 (builtins.hashString "sha256" name);
        in
        assert node.instance_id != "" && node.root_volume != "";
        node
        // {
          instance_id = "i-${suffix}";
          root_volume = "vol-${suffix}";
        }
      ) d.nodes;
    };
  direct = mkStaticEc2 (remap plans.static_direct);
  directControl = direct.applicationSystems.control1.config;
  directEndpoint = host: {
    inherit host;
    port = 20060;
  };
  fresh = remap plans.static_services;
  defaultGroup = mkStaticEc2 fresh;
  small = remap plans.static_small;
  large = remap plans.static_large;
  grouped = mkStaticEc2 small;
  paired = mkStaticEc2 (small // { shared_evaluation = false; });
  templates =
    group:
    group.fleet.bootstrapConfig {
      sources = {
        a.source = "/a.nix";
        b.source = "/b.nix";
      };
    };
  sharedBoot = templates grouped;
  pairedBoot = templates paired;
  route = request: { inherit (request) host port; };
  a = grouped.summary;
  inherit (grouped) applicationSystems databaseSystems;
  inherit (small) nodes;
  controls = [
    "control1"
    "control2"
  ];
  pools = {
    a = [
      "evaluator1"
      "evaluator3"
    ];
    b = [
      "evaluator2"
      "evaluator4"
    ];
  };
  lanes = attrNames pools;
  extendsHosts = old: new: builtins.intersectAttrs old.hostMap new.hostMap == old.hostMap;
  # Check SSM, root keys and disabled SSH passwords on all app and DB hosts.
  # Evaluate the very same toplevel as fleet install, including module
  # assertions and boot settings, without realizing a closure or using AWS.
  systemsFor =
    layout: machines:
    builtins.mapAttrs (
      name: node:
      let
        cfg = node.config;
      in
      assert cfg.networking.hostName == name && cfg.services.amazon-ssm-agent.enable;
      assert
        cfg.services.openssh.enable
        && !cfg.services.openssh.settings.PasswordAuthentication
        && elem layout.ssh_public_key cfg.users.users.root.openssh.authorizedKeys.keys;
      cfg.system.build.toplevel.drvPath
    ) (machines.applicationSystems // machines.databaseSystems);
  database = databaseSystems.db1.config;
  pg = database.services.patroni.settings;
  allowed =
    db: user: name:
    elem "hostssl ${db} ${user} ${nodes.${name}.ip}/32 scram-sha-256" pg.postgresql.pg_hba;
  patroni = small.profile == "nixos-ha";
  control = applicationSystems.control1.config;
  evaluator = applicationSystems.evaluator2.config;
  worker = applicationSystems.worker1.config;
  controlServices = control.systemd.services;
  evaluatorServices = evaluator.systemd.services;
  workerServices = worker.systemd.services;
  workerUnit = workerServices.hydra-worker;
  writerRoute = machine: (machine.networking.hosts."127.0.0.1" or [ ]) == [ small.writer ];
  ports = machine: builtins.filter (p: p != 22) machine.networking.firewall.allowedTCPPorts;
  extended = mkStaticEc2 large;
  b = extended.summary;
  floor = defaultGroup.applicationSystems.control1.config.systemd.services;
  standby = defaultGroup.applicationSystems.control3.config;
  spare = standby.systemd.services;
  schedulerUnits = [
    "hydra-scheduler"
    "hydra-reconcile-a"
    "hydra-reconcile-b"
  ];
  pooled = [ "hydra-planner" ] ++ schedulerUnits;
  edit =
    changes:
    small
    // {
      nodes = small.nodes // builtins.mapAttrs (name: patch: nodes.${name} // patch) changes;
    };
  collision = field: edit { worker1.${field} = nodes.worker2.${field}; };
  orderedProxy =
    machine: unit:
    let
      service = machine.systemd.services.${unit};
    in
    elem "haproxy.service" service.after
    && elem "haproxy.service" service.wants
    && !(elem "haproxy.service" service.requires);
  controlUnits = schedulerUnits ++ [
    "hydra-gateway"
    "hydra-host-group"
  ];
  # Inspect ordered sections, not just the presence of the listener ports:
  # an A/B cross-wire is not permissible even for a protected journal.
  poolLines =
    machine:
    builtins.filter (
      line:
      builtins.isString line
      &&
        builtins.match " *(listen hydra-evaluator-.*|bind .*:2006[01]|balance roundrobin|default-server check .*|server evaluator.*)" line
        != null
    ) (builtins.split "\n" machine.services.haproxy.config);
  listenerPort = lane: if lane == "a" then 20060 else 20061;
  expectedPool = builtins.concatMap (
    lane:
    let
      port = toString (listenerPort lane);
    in
    [
      "listen hydra-evaluator-${lane}"
      "  bind 127.0.0.1:${port}"
      "  balance roundrobin"
      "  default-server check inter 1s fall 2 rise 1"
    ]
    ++ map (name: "  server ${name} ${nodes.${name}.ip}:${port}") pools.${lane}
  ) lanes;
  validControl =
    name:
    let
      machine = applicationSystems.${name}.config;
    in
    machine.services.haproxy.enable
    && poolLines machine == expectedPool
    && all (orderedProxy machine) controlUnits
    &&
      builtins.sort builtins.lessThan (ports machine) == [
        8080
        8081
        8082
      ];
  validListener =
    lane: name:
    let
      machine = applicationSystems.${name}.config;
      port = listenerPort lane;
      command = toString machine.systemd.services.hydra-evaluator.serviceConfig.ExecStart;
    in
    nodes.${name}.lane == lane
    && ports machine == [ port ]
    &&
      builtins.match ".* --serve-postgres /run/hydra-fleet/evaluator[.]json 0[.]0[.]0[.]0:${toString port}" command
      != null
    && orderedProxy machine "hydra-evaluator" == patroni
    && machine.services.haproxy.enable == patroni
    && (
      !patroni
      || all (other: allowed "journal_${other}" "hydra_eval_${other}" name == (lane == other)) lanes
    );
  journal = name: applicationSystems.${name}.config.environment.etc."hydra-fleet/journal.json".text;
  journalTarget =
    name:
    (builtins.fromJSON (builtins.unsafeDiscardStringContext (journal name))).postgresJournal.service;
  fails = value: !(builtins.tryEval (builtins.deepSeq value true)).success;
  rejected = d: fails (mkStaticEc2 d).summary;

  # Independent provider runs can choose different opaque resource IDs.
  # Vary just the client rule on the receiver plan, not the S3 bucket etc.
  clientPlan = remap plans.static_receiver;
  withReceiver = mkStaticEc2 clientPlan;
  withoutReceiver = mkStaticEc2 (removeAttrs clientPlan [ "receiver_ipv4" ]);
  receiverHba = "hostssl source_a,source_b,ledger_a,ledger_b,managed hydra_receiver 10.42.1.200/32 scram-sha-256";
  hba = db: db.config.services.patroni.settings.postgresql.pg_hba;
  receivers = import ./receiver.nix {
    inherit mkStaticEc2 mkEc2Receiver;
    inherit fails fresh;
    inherit (a) endpoints;
  };
in
# The grouped deployment has explicit pools, not a nullable single builder.
assert all (plan: plan ? static_fleet && !(plan ? execution)) [
  plans.static_direct
  small
  fresh
  large
];
# Only the database HBA and the reviewed deployment summary gain an address.
assert !(defaultGroup.summary ? receiver_ipv4);
assert all (ip: rejected (fresh // { receiver_ipv4 = ip; })) (
  [
    null
    0
    "203.0.113.9"
    "10.42.2.02"
    "10.42.0.3"
    "10.42.1.255"
    "10.42.0.99"
    "10.42.3.100"
    fresh.nodes.control1.ip
    fresh.nodes.worker1.ip
  ]
  ++ [ (if patroni then fresh.nodes.db1.ip else "10.42.1.200") ]
);
assert
  !patroni
  || (
    withReceiver.summary == withoutReceiver.summary // { receiver_ipv4 = "10.42.1.200"; }
    && all (
      name:
      let
        original = hba withoutReceiver.databaseSystems.${name};
      in
      all (rule: builtins.match ".* hydra_receiver .*" rule == null) original
      && hba withReceiver.databaseSystems.${name} == original ++ [ receiverHba ]
    ) (attrNames withoutReceiver.databaseSystems)
  );
# Database roles are separate from the application's SSH/receipt inventory.
assert
  attrNames databaseSystems == (
    if patroni then
      [
        "db1"
        "db2"
        "db3"
      ]
    else
      [ ]
  );
assert
  !patroni
  || (
    database.services.etcd.enable
    && database.services.patroni.enable
    && pg.bootstrap.dcs.synchronous_mode_strict
    && pg.bootstrap.dcs.postgresql.parameters.synchronous_commit == "remote_apply"
    && pg.postgresql.parameters.ssl == "on"
    && allowed "postgres,managed" "hydra_admin" "control1"
    && !(allowed "postgres,managed" "hydra_admin" "worker1")
    && allowed "managed" "hydra_worker" "worker1"
    && !(allowed "hydra" "hydra" "worker1")
    && all (
      entry:
      entry == "local all postgres trust" || builtins.match "hostssl .* scram-sha-256" entry != null
    ) pg.postgresql.pg_hba
  );
# Evaluate the actual EC2 application modules, not a list of desired ports.
assert builtins.length (attrNames applicationSystems) == 8;
assert all validControl controls;
assert grouped.inventory.evaluatorPools == pools;
# Includes both positive and negative pg_hba rules for each journal on HA.
assert all (lane: all (validListener lane) pools.${lane}) lanes;
assert journal "evaluator1" == journal "evaluator3" && journal "evaluator2" == journal "evaluator4";
assert journal "evaluator1" != journal "evaluator2";
assert journalTarget "evaluator1" == "journal_a";
assert journalTarget "evaluator2" == "journal_b";
assert defaultGroup.summary.staging.hosts == controls ++ [ "control3" ];
assert defaultGroup.summary.workerPlacements == a.workerPlacements;
assert defaultGroup.inventory.evaluatorPools == grouped.inventory.evaluatorPools;
assert poolLines standby == expectedPool;
assert extendsHosts a defaultGroup.summary;
assert !(controlServices ? hydra-service-pool);
assert !(elem "hydra-fleet.target" workerUnit.partOf);
assert (control.environment.etc ? "hydra-fleet/gate-interlock") == !patroni;
assert all
  (
    cfg:
    elem "hydra-fleet.target" cfg.systemd.timers.hydra-host-group.partOf
    && all (unit: elem "hydra-fleet.target" cfg.systemd.services.${unit}.partOf) (
      pooled ++ [ "hydra-gateway" ]
    )
  )
  [
    control
    standby
  ];
assert spare.hydra-service-pool.serviceConfig.User == "hydra-fleet";
assert spare.hydra-service-pool.environment.HYDRA_POOL_PREVIOUS == "control1 control2";
assert all (
  unit:
  floor.${unit}.serviceConfig.Type == "exec"
  && spare.${unit}.serviceConfig.Type == "notify"
  && spare.${unit}.serviceConfig.KillMode == "mixed"
) pooled;
assert all
  (
    node:
    node.hydra-gateway.serviceConfig.Type == "exec"
    && node.hydra-ingress.wantedBy == [ "hydra-fleet.target" ]
  )
  [
    floor
    spare
  ];
assert controlServices ? hydra-host-group;
assert all (units: units ? hydra-fleet-credentials && units ? hydra-fleet-config) [
  controlServices
  evaluatorServices
  workerServices
];
assert all
  (
    machine:
    !(machine.systemd.timers ? hydra-host-group)
    && !(machine.systemd.services ? hydra-ingress)
    && writerRoute machine == patroni
  )
  [
    evaluator
    worker
  ];
assert all (units: elem "multi-user.target" units.hydra-fleet-autostart.wantedBy) [
  controlServices
  evaluatorServices
];
assert !(workerServices ? hydra-fleet-autostart) && workerUnit.wantedBy == [ ];
assert elem "hydra-fleet-config.service" workerUnit.requires;
assert elem "hydra-fleet-config.service" evaluatorServices.hydra-evaluator.requires;
assert elem "hydra-planner.service" controlServices.hydra-scheduler.after;
assert orderedProxy worker "hydra-worker";
assert all (name: orderedProxy directControl name == patroni) controlUnits;
assert !(workerUnit.environment ? AWS_SHARED_CREDENTIALS_FILE);
assert !(workerServices ? hydra-cloud-worker) && !(controlServices ? hydra-worker);
assert controlServices.hydra-ingress.wantedBy == [ "hydra-fleet.target" ];
assert a.ami == "ami-00000000000000001" && a.warm_workers == (if patroni then 2 else 1);
assert ports direct.applicationSystems.evaluator2.config == [ 20060 ] && ports worker == [ 20070 ];
assert worker.networking.hosts.${nodes.control2.ip} == [ "control2" ];
assert directControl.services.haproxy.enable == patroni;
assert !patroni || poolLines directControl == [ ];
assert worker.services.haproxy.enable;
assert a.staging.hosts == controls;
assert a.writer == small.writer && a.cache.bucket == small.cache_bucket;
assert a.cache.region == small.region;
assert builtins.length a.workerPlacements == 2 && builtins.length b.workerPlacements == 12;
assert builtins.length b.staging.hosts == 3;
# Only the explicit deployment flag enables shared initial evaluation. The
# same listener layout remains valid for a fresh paired installation.
assert
  small.shared_evaluation && a.shared_evaluation && grouped.inventory.settings.sharedEvaluation;
assert defaultGroup.summary.shared_evaluation;
assert !(b ? shared_evaluation) && !(extended.inventory.settings ? sharedEvaluation);
assert paired.summary == removeAttrs a [ "shared_evaluation" ];
assert paired.inventory.settings == removeAttrs grouped.inventory.settings [ "sharedEvaluation" ];
assert sharedBoot.evaluationRouting == "shared-v1" && !(pairedBoot ? evaluationRouting);
assert all (
  lane:
  let
    setup = sharedBoot."setup_${lane}";
  in
  route setup == a.endpoints.evaluators.a
  && setup.rule.authority == null
  && setup.source.service == "source_${lane}"
  && setup.ledger.service == "ledger_${lane}"
  && route pairedBoot."setup_${lane}" == a.endpoints.evaluators.${lane}
) lanes;
# The new routes change the endpoint binding, not the logical roster. Keep
# the original two-listener layout direct, even behind the writer proxy.
assert
  direct.summary.endpoints.evaluators == {
    a = directEndpoint "evaluator1";
    b = directEndpoint "evaluator2";
  };
assert direct.summary.endpoints.workers == a.endpoints.workers;
assert
  direct.summary.workerPlacements == a.workerPlacements
  && direct.summary.realizationLimits == a.realizationLimits;
assert grouped.fleet.profiles == lanes;
# receiver.nix also checks the exact endpoint map against independent fixtures.
assert builtins.seq receivers (a.endpoints == defaultGroup.summary.endpoints);
assert
  b.endpoints.evaluators == a.endpoints.evaluators
  && b.endpoints.workers.slot-worker10.host == "worker10";
assert extendsHosts direct.summary a;
assert all (n: elem n b.workerPlacements) a.workerPlacements;
assert extendsHosts a b;
assert all rejected [
  (small // { shared_evaluation = null; })
  (small // { shared_evaluation = 1; })
  (small // { shared_evaluation = "true"; })
  (small // { static_fleet = null; })
  (removeAttrs small [ "static_fleet" ])
  (collision "instance_id")
  (collision "root_volume")
  (collision "ip")
  (collision "az")
  (edit { worker1.slot = "worker-b"; })
  (edit { worker1.ip = "10.42.1.60"; })
  (edit { control1.az = "us-east-20a"; })
  (edit { control1.az = "us-east-2d"; })
  (edit { worker1.instance_id = ""; })
  (edit { evaluator1.lane = "b"; })
  (edit { evaluator3.lane = "b"; })
  (edit { evaluator4.lane = "a"; })
  (small // { nodes = removeAttrs nodes [ "evaluator4" ]; })
  # Both pairs cross zones, but all listeners for each journal are now in
  # ONE zone. Keep the subnet/AZ correspondence valid in this negative case.
  (edit {
    evaluator3 = {
      ip = "10.42.0.52";
      inherit (nodes.evaluator1) az;
    };
    evaluator4 = {
      ip = "10.42.1.53";
      inherit (nodes.evaluator2) az;
    };
  })
  (small // { nodes = removeAttrs nodes [ "worker2" ]; })
  (small // { execution = "10.42.0.20"; })
];
{
  inherit receivers;
  systems = systemsFor fresh defaultGroup;
  compact = systemsFor small grouped;
  deployment = large;
  summary = b;
  proxies = {
    worker = worker.services.haproxy.config;
    control = control.services.haproxy.config;
  };
}
