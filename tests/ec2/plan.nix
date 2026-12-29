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
        && builtins.elem layout.ssh_public_key cfg.users.users.root.openssh.authorizedKeys.keys;
      cfg.system.build.toplevel.drvPath
    ) (machines.applicationSystems // machines.databaseSystems);
  database = databaseSystems.db1.config;
  pg = database.services.patroni.settings;
  allowed =
    db: user: name:
    builtins.elem "hostssl ${db} ${user} ${small.nodes.${name}.ip}/32 scram-sha-256" pg.postgresql.pg_hba;
  patroni = small.profile == "nixos-ha";
  control = applicationSystems.control1.config;
  evaluator = applicationSystems.evaluator2.config;
  worker = applicationSystems.worker1.config;
  ports = machine: builtins.filter (p: p != 22) machine.networking.firewall.allowedTCPPorts;
  writerRoute = machine: (machine.networking.hosts."127.0.0.1" or [ ]) == [ small.writer ];
  extended = mkStaticEc2 large;
  b = extended.summary;
  floor = defaultGroup.applicationSystems.control1.config.systemd.services;
  spare = defaultGroup.applicationSystems.control3.config.systemd.services;
  pooled = [
    "hydra-planner"
    "hydra-scheduler"
    "hydra-reconcile-a"
    "hydra-reconcile-b"
  ];
  edit =
    key: fields:
    small
    // {
      nodes = small.nodes // {
        ${key} = small.nodes.${key} // fields;
      };
    };
  orderedProxy =
    machine: unit:
    let
      service = machine.systemd.services.${unit};
    in
    builtins.elem "haproxy.service" service.after
    && builtins.elem "haproxy.service" service.wants
    && !(builtins.elem "haproxy.service" service.requires);
  controlUnits = [
    "hydra-gateway"
    "hydra-reconcile-a"
    "hydra-reconcile-b"
    "hydra-scheduler"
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
  expectedPool = [
    "listen hydra-evaluator-a"
    "  bind 127.0.0.1:20060"
    "  balance roundrobin"
    "  default-server check inter 1s fall 2 rise 1"
    "  server evaluator1 ${small.nodes.evaluator1.ip}:20060"
    "  server evaluator3 ${small.nodes.evaluator3.ip}:20060"
    "listen hydra-evaluator-b"
    "  bind 127.0.0.1:20061"
    "  balance roundrobin"
    "  default-server check inter 1s fall 2 rise 1"
    "  server evaluator2 ${small.nodes.evaluator2.ip}:20061"
    "  server evaluator4 ${small.nodes.evaluator4.ip}:20061"
  ];
  validControl =
    name:
    let
      machine = applicationSystems.${name}.config;
    in
    machine.services.amazon-ssm-agent.enable
    && machine.services.haproxy.enable
    && poolLines machine == expectedPool
    && builtins.all (orderedProxy machine) controlUnits
    &&
      builtins.sort builtins.lessThan (ports machine) == [
        8080
        8081
        8082
      ];
  validListener =
    name:
    let
      machine = applicationSystems.${name}.config;
      inherit (small.nodes.${name}) lane;
      port = if lane == "a" then 20060 else 20061;
      command = toString machine.systemd.services.hydra-evaluator.serviceConfig.ExecStart;
    in
    ports machine == [ port ]
    &&
      builtins.match ".* --serve-postgres /run/hydra-fleet/evaluator[.]json 0[.]0[.]0[.]0:${toString port}" command
      != null
    && orderedProxy machine "hydra-evaluator" == patroni
    && machine.services.haproxy.enable == patroni
    && (
      !patroni
      || builtins.all (other: allowed "journal_${other}" "hydra_eval_${other}" name == (lane == other)) [
        "a"
        "b"
      ]
    );
  journal = name: applicationSystems.${name}.config.environment.etc."hydra-fleet/journal.json".text;
  journalTarget =
    name:
    (builtins.fromJSON (builtins.unsafeDiscardStringContext (journal name))).postgresJournal.service;
  fails = value: !(builtins.tryEval (builtins.deepSeq value true)).success;
  rejected = d: fails (mkStaticEc2 d).summary;
  endpoint = host: port: { inherit host port; };
  endpoints = {
    planner = endpoint "localhost" 50080;
    evaluators.a = endpoint "127.0.0.1" 20060;
    evaluators.b = endpoint "127.0.0.1" 20061;
    workers.worker-a = endpoint "worker1" 20070;
    workers.worker-b = endpoint "worker2" 20070;
  };

  # Independent provider runs can choose different opaque resource IDs.
  # Vary just the client rule on the receiver plan, not the S3 bucket etc.
  clientPlan = remap plans.static_receiver;
  withReceiver = mkStaticEc2 clientPlan;
  withoutReceiver = mkStaticEc2 (builtins.removeAttrs clientPlan [ "receiver_ipv4" ]);
  receiverHba = "hostssl source_a,source_b,ledger_a,ledger_b,managed hydra_receiver 10.42.1.200/32 scram-sha-256";
  hba = db: db.config.services.patroni.settings.postgresql.pg_hba;
  receivers = import ./receiver.nix {
    inherit
      mkStaticEc2
      mkEc2Receiver
      fails
      fresh
      endpoints
      ;
  };
in
# The grouped deployment has explicit pools, not a nullable single builder.
assert builtins.all (plan: plan ? static_fleet && !(plan ? execution)) [
  plans.static_direct
  small
  fresh
  large
];
# Only the database HBA and the reviewed deployment summary gain an address.
assert !(defaultGroup.summary ? receiver_ipv4);
assert builtins.all (ip: rejected (fresh // { receiver_ipv4 = ip; })) (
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
  ++ (if patroni then [ fresh.nodes.db1.ip ] else [ "10.42.1.200" ])
);
assert
  !patroni
  || (
    withReceiver.summary == withoutReceiver.summary // { receiver_ipv4 = "10.42.1.200"; }
    && builtins.all (
      name:
      let
        original = hba withoutReceiver.databaseSystems.${name};
      in
      builtins.all (rule: builtins.match ".* hydra_receiver .*" rule == null) original
      && hba withReceiver.databaseSystems.${name} == original ++ [ receiverHba ]
    ) (builtins.attrNames withoutReceiver.databaseSystems)
  );
# Database roles are separate from the application's SSH/receipt inventory.
assert
  builtins.attrNames databaseSystems == (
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
    database.services.amazon-ssm-agent.enable
    && database.services.etcd.enable
    && database.services.patroni.enable
    && pg.bootstrap.dcs.synchronous_mode_strict
    && pg.bootstrap.dcs.postgresql.parameters.synchronous_commit == "remote_apply"
    && pg.postgresql.parameters.ssl == "on"
    && allowed "postgres,managed" "hydra_admin" "control1"
    && !(allowed "postgres,managed" "hydra_admin" "worker1")
    && allowed "journal_b" "hydra_eval_b" "evaluator2"
    && !(allowed "journal_b" "hydra_eval_b" "evaluator1")
    && allowed "managed" "hydra_worker" "worker1"
    && !(allowed "hydra" "hydra" "worker1")
    && builtins.all (
      entry:
      entry == "local all postgres trust" || builtins.match "hostssl .* scram-sha-256" entry != null
    ) pg.postgresql.pg_hba
  );
# Evaluate the actual EC2 application modules, not a list of desired ports.
assert builtins.length (builtins.attrNames applicationSystems) == 8;
assert builtins.all validControl [
  "control1"
  "control2"
];
assert builtins.all validListener [
  "evaluator1"
  "evaluator2"
  "evaluator3"
  "evaluator4"
];
assert journal "evaluator1" == journal "evaluator3" && journal "evaluator2" == journal "evaluator4";
assert journal "evaluator1" != journal "evaluator2";
assert journalTarget "evaluator1" == "journal_a";
assert journalTarget "evaluator2" == "journal_b";
assert control.services.amazon-ssm-agent.enable && worker.services.amazon-ssm-agent.enable;
assert builtins.all
  (
    machine:
    machine.services.openssh.enable
    && builtins.elem small.ssh_public_key machine.users.users.root.openssh.authorizedKeys.keys
    && !machine.services.openssh.settings.PasswordAuthentication
  )
  [
    control
    evaluator
    worker
  ];
assert
  defaultGroup.summary.staging.hosts == [
    "control1"
    "control2"
    "control3"
  ];
assert defaultGroup.summary.workerPlacements == a.workerPlacements;
assert defaultGroup.inventory.evaluatorPools == grouped.inventory.evaluatorPools;
assert poolLines defaultGroup.applicationSystems.control3.config == expectedPool;
assert builtins.all (ip: a.hostMap.${ip} == defaultGroup.summary.hostMap.${ip}) (
  builtins.attrNames a.hostMap
);
assert !(control.systemd.services ? hydra-service-pool);
assert
  !(worker.systemd.timers ? hydra-host-group) && !(evaluator.systemd.timers ? hydra-host-group);
assert !(builtins.elem "hydra-fleet.target" worker.systemd.services.hydra-worker.partOf);
assert (control.environment.etc ? "hydra-fleet/gate-interlock") == !patroni;
assert builtins.all
  (
    cfg:
    builtins.elem "hydra-fleet.target" cfg.systemd.timers.hydra-host-group.partOf
    && builtins.all (unit: builtins.elem "hydra-fleet.target" cfg.systemd.services.${unit}.partOf) (
      pooled ++ [ "hydra-gateway" ]
    )
  )
  [
    control
    defaultGroup.applicationSystems.control3.config
  ];
assert spare.hydra-service-pool.serviceConfig.User == "hydra-fleet";
assert spare.hydra-service-pool.environment.HYDRA_POOL_PREVIOUS == "control1 control2";
assert builtins.all (
  unit:
  floor.${unit}.serviceConfig.Type == "exec"
  && spare.${unit}.serviceConfig.Type == "notify"
  && spare.${unit}.serviceConfig.KillMode == "mixed"
) pooled;
assert builtins.all
  (
    node:
    node.hydra-gateway.serviceConfig.Type == "exec"
    && node.hydra-ingress.wantedBy == [ "hydra-fleet.target" ]
  )
  [
    floor
    spare
  ];
assert control.systemd.services ? hydra-gateway && control.systemd.services ? hydra-host-group;
assert evaluator.systemd.services ? hydra-evaluator && worker.systemd.services ? hydra-worker;
assert builtins.all
  (
    machine:
    machine.systemd.services ? hydra-fleet-credentials && machine.systemd.services ? hydra-fleet-config
  )
  [
    control
    evaluator
    worker
  ];
assert builtins.all
  (machine: builtins.elem "multi-user.target" machine.systemd.services.hydra-fleet-autostart.wantedBy)
  [
    control
    evaluator
  ];
assert
  !(worker.systemd.services ? hydra-fleet-autostart)
  && worker.systemd.services.hydra-worker.wantedBy == [ ];
assert builtins.elem "hydra-fleet-config.service" worker.systemd.services.hydra-worker.requires;
assert builtins.elem "hydra-fleet-config.service"
  evaluator.systemd.services.hydra-evaluator.requires;
assert builtins.elem "hydra-planner.service" control.systemd.services.hydra-scheduler.after;
assert orderedProxy worker "hydra-worker";
assert builtins.all (name: orderedProxy directControl name == patroni) controlUnits;
assert !(worker.systemd.services.hydra-worker.environment ? AWS_SHARED_CREDENTIALS_FILE);
assert
  !(worker.systemd.services ? hydra-cloud-worker) && !(control.systemd.services ? hydra-worker);
assert control.systemd.services.hydra-ingress.wantedBy == [ "hydra-fleet.target" ];
assert !(worker.systemd.services ? hydra-ingress) && !(evaluator.systemd.services ? hydra-ingress);
assert a.ami == "ami-00000000000000001" && a.warm_workers == (if patroni then 2 else 1);
assert ports direct.applicationSystems.evaluator2.config == [ 20060 ] && ports worker == [ 20070 ];
assert worker.networking.hosts.${small.nodes.control2.ip} == [ "control2" ];
assert writerRoute worker == patroni && writerRoute evaluator == patroni;
assert directControl.services.haproxy.enable == patroni;
assert !patroni || poolLines directControl == [ ];
assert worker.services.haproxy.enable;
assert
  a.staging.hosts == [
    "control1"
    "control2"
  ];
assert a.writer == small.writer && a.cache.bucket == small.cache_bucket;
assert a.cache.region == small.region;
assert builtins.length a.workerPlacements == 2 && builtins.length b.workerPlacements == 12;
assert builtins.length a.staging.hosts == 2 && builtins.length b.staging.hosts == 3;
# Only the explicit deployment flag enables shared initial evaluation. The
# same listener layout remains valid for a fresh paired installation.
assert
  small.shared_evaluation && a.shared_evaluation && grouped.inventory.settings.sharedEvaluation;
assert defaultGroup.summary.shared_evaluation;
assert !(b ? shared_evaluation) && !(extended.inventory.settings ? sharedEvaluation);
assert paired.summary == builtins.removeAttrs a [ "shared_evaluation" ];
assert
  paired.inventory.settings == builtins.removeAttrs grouped.inventory.settings [ "sharedEvaluation" ];
assert
  sharedBoot.evaluationRouting == "shared-v1"
  && route sharedBoot.setup_a == a.endpoints.evaluators.a
  && route sharedBoot.setup_b == a.endpoints.evaluators.a
  && sharedBoot.setup_a.rule.authority == null
  && sharedBoot.setup_b.rule.authority == null
  && sharedBoot.setup_a.source.service == "source_a"
  && sharedBoot.setup_b.source.service == "source_b"
  && sharedBoot.setup_a.ledger.service == "ledger_a"
  && sharedBoot.setup_b.ledger.service == "ledger_b";
assert
  !(pairedBoot ? evaluationRouting)
  && route pairedBoot.setup_a == a.endpoints.evaluators.a
  && route pairedBoot.setup_b == a.endpoints.evaluators.b;
# The new routes change the endpoint binding, not the logical roster. Keep
# the original two-listener layout direct, even behind the writer proxy.
assert
  direct.summary.endpoints.evaluators == {
    a = {
      host = "evaluator1";
      port = 20060;
    };
    b = {
      host = "evaluator2";
      port = 20060;
    };
  };
assert direct.summary.endpoints.workers == a.endpoints.workers;
assert
  direct.summary.workerPlacements == a.workerPlacements
  && direct.summary.realizationLimits == a.realizationLimits;
assert
  grouped.fleet.profiles == [
    "a"
    "b"
  ];
assert
  grouped.inventory.evaluatorPools == {
    a = [
      "evaluator1"
      "evaluator3"
    ];
    b = [
      "evaluator2"
      "evaluator4"
    ];
  };
assert a.endpoints == endpoints;
assert
  b.endpoints.evaluators == a.endpoints.evaluators
  && b.endpoints.workers.slot-worker10.host == "worker10";
assert builtins.all (ip: direct.summary.hostMap.${ip} == a.hostMap.${ip}) (
  builtins.attrNames direct.summary.hostMap
);
assert builtins.all (n: builtins.elem n b.workerPlacements) a.workerPlacements;
assert builtins.all (ip: a.hostMap.${ip} == b.hostMap.${ip}) (builtins.attrNames a.hostMap);
assert builtins.all rejected [
  (small // { shared_evaluation = null; })
  (small // { shared_evaluation = 1; })
  (small // { shared_evaluation = "true"; })
  (small // { static_fleet = null; })
  (builtins.removeAttrs small [ "static_fleet" ])
  (edit "worker1" { inherit (small.nodes.worker2) instance_id; })
  (edit "worker1" { inherit (small.nodes.worker2) root_volume; })
  (edit "worker1" { inherit (small.nodes.worker2) ip; })
  (edit "worker1" { inherit (small.nodes.worker2) az; })
  (edit "worker1" { slot = "worker-b"; })
  (edit "worker1" { ip = "10.42.1.60"; })
  (edit "control1" { az = "us-east-20a"; })
  (edit "control1" { az = "us-east-2d"; })
  (edit "worker1" { instance_id = ""; })
  (edit "evaluator1" { lane = "b"; })
  (edit "evaluator3" { lane = "b"; })
  (edit "evaluator4" { lane = "a"; })
  (small // { nodes = builtins.removeAttrs small.nodes [ "evaluator4" ]; })
  # Both pairs cross zones, but all listeners for each journal are now in
  # ONE zone. Keep the subnet/AZ correspondence valid in this negative case.
  (
    small
    // {
      nodes = small.nodes // {
        evaluator3 = small.nodes.evaluator3 // {
          ip = "10.42.0.52";
          inherit (small.nodes.evaluator1) az;
        };
        evaluator4 = small.nodes.evaluator4 // {
          ip = "10.42.1.53";
          inherit (small.nodes.evaluator2) az;
        };
      };
    }
  )
  (small // { nodes = builtins.removeAttrs small.nodes [ "worker2" ]; })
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
