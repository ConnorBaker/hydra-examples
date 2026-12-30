# Exercise the deployment outputs from the mocked OpenTofu plans directly.
# The mock provider repeats a single opaque ID across all for_each instances.
# Substitute distinct synthetic identities *only here*; the actual inventory
# renderer must reject aliases, missing fields and malformed provider IDs.
{
  lib,
  mkStaticEc2,
  mkEc2Receiver,
  plans,
  split ? false,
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
  app = name: applicationSystems.${name}.config;
  control = app "control1";
  evaluator = app "evaluator2";
  worker = app "worker1";
  controlServices = control.systemd.services;
  evaluatorServices = evaluator.systemd.services;
  workerServices = worker.systemd.services;
  workerUnit = workerServices.hydra-worker;
  writerRoute = machine: (machine.networking.hosts."127.0.0.1" or [ ]) == [ small.writer ];
  ports = machine: builtins.filter (p: p != 22) machine.networking.firewall.allowedTCPPorts;
  extended = mkStaticEc2 large;
  b = extended.summary;
  pollers = [
    "hydra-scheduler"
    "hydra-reconcile-a"
    "hydra-reconcile-b"
  ];
  edit =
    changes:
    small
    // {
      nodes = nodes // builtins.mapAttrs (name: patch: nodes.${name} // patch) changes;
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
  proxyClients = pollers ++ [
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
    cfg:
    let
      inherit (cfg.systemd) services targets timers;
      wanted = unit: elem unit targets.hydra-fleet.wants;
      runsWithFleet =
        unit:
        let
          inherit (services.${unit}) partOf requires serviceConfig;
        in
        wanted "${unit}.service"
        && elem "hydra-fleet.target" partOf
        && elem "hydra-fleet-config.service" requires
        && serviceConfig.Type == "exec"
        && serviceConfig.Restart == "on-failure";
    in
    cfg.services.haproxy.enable
    && poolLines cfg == expectedPool
    && all (orderedProxy cfg) proxyClients
    && !(services ? hydra-service-pool)
    &&
      services.hydra-fleet-autostart.unitConfig.ConditionPathExists
      == "/var/lib/hydra-fleet-install/armed/host"
    && all runsWithFleet (
      pollers
      ++ [
        "hydra-planner"
        "hydra-gateway"
      ]
    )
    && all (unit: services.${unit}.serviceConfig.KillMode == "mixed") pollers
    && elem "hydra-planner.service" services.hydra-scheduler.after
    && elem "hydra-planner.service" services.hydra-scheduler.requires
    # Stop the timer with the fleet, not the current one-shot pass.
    && wanted "hydra-host-group.timer"
    && elem "hydra-fleet.target" timers.hydra-host-group.partOf
    && !(elem "hydra-fleet.target" services.hydra-host-group.partOf)
    && services.hydra-host-group.serviceConfig.Type == "oneshot"
    && services.hydra-host-group.serviceConfig.Restart == "no"
    && elem "hydra-fleet.target" services.hydra-ingress.partOf
    && services.hydra-ingress.wantedBy == [ "hydra-fleet.target" ]
    &&
      builtins.sort builtins.lessThan (ports cfg) == [
        8080
        8081
        8082
      ];
  journal = name: (app name).environment.etc."hydra-fleet/journal.json".text;
  validListener =
    lane: name:
    let
      cfg = app name;
      text = journal name;
      config = builtins.fromJSON (builtins.unsafeDiscardStringContext text);
      port = listenerPort lane;
      command = toString cfg.systemd.services.hydra-evaluator.serviceConfig.ExecStart;
    in
    nodes.${name}.lane == lane
    && config.postgresJournal.service == "journal_${lane}"
    && text == journal (builtins.head pools.${lane})
    && ports cfg == [ port ]
    &&
      builtins.match ".* --serve-postgres /run/hydra-fleet/evaluator[.]json 0[.]0[.]0[.]0:${toString port}" command
      != null
    && orderedProxy cfg "hydra-evaluator" == patroni
    && cfg.services.haproxy.enable == patroni
    && (
      !patroni
      || all (other: allowed "journal_${other}" "hydra_eval_${other}" name == (lane == other)) lanes
    );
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
    inherit lib fails fresh;
    inherit (a) endpoints;
  };
  # The harness evaluates each value in a fresh process. Keep cross-host
  # comparisons local to a pair or small role group, not on the result spine.
  checks = {
    database =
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
      true;
    controllers =
      assert all validControl (map app controls);
      assert (control.environment.etc ? "hydra-fleet/gate-interlock") == !patroni;
      true;
    services =
      assert all (
        name: validControl defaultGroup.applicationSystems.${name}.config
      ) defaultGroup.summary.staging.hosts;
      true;
    roles =
      assert !(elem "hydra-fleet.target" workerUnit.partOf);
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
      assert workerUnit.serviceConfig.Restart == "no";
      assert orderedProxy worker "hydra-worker";
      assert !(workerUnit.environment ? AWS_SHARED_CREDENTIALS_FILE);
      assert !(workerServices ? hydra-cloud-worker) && !(controlServices ? hydra-worker);
      assert ports worker == [ 20070 ];
      assert worker.networking.hosts.${nodes.control2.ip} == [ "control2" ];
      assert worker.services.haproxy.enable;
      true;
    direct =
      assert all (name: orderedProxy directControl name == patroni) proxyClients;
      assert ports direct.applicationSystems.evaluator2.config == [ 20060 ];
      assert directControl.services.haproxy.enable == patroni;
      assert !patroni || poolLines directControl == [ ];
      true;
  }
  # Includes both positive and negative pg_hba rules for each journal on HA.
  // builtins.mapAttrs (
    lane: names:
    assert all (validListener lane) names;
    true
  ) pools
  // lib.optionalAttrs patroni (
    builtins.mapAttrs (
      name: db:
      let
        original = hba db;
      in
      assert all (rule: builtins.match ".* hydra_receiver .*" rule == null) original;
      assert hba withReceiver.databaseSystems.${name} == original ++ [ receiverHba ];
      true
    ) withoutReceiver.databaseSystems
  );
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
assert all (ip: rejected (fresh // { receiver_ipv4 = ip; })) [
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
  (if patroni then fresh.nodes.db1.ip else "10.42.1.200")
];
assert
  !patroni || withReceiver.summary == withoutReceiver.summary // { receiver_ipv4 = "10.42.1.200"; };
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
# Evaluate the actual EC2 application modules, not a list of desired ports.
assert builtins.length (attrNames applicationSystems) == 8;
assert split || builtins.deepSeq checks true;
assert grouped.inventory.evaluatorPools == pools;
assert defaultGroup.summary.staging.hosts == controls ++ [ "control3" ];
assert defaultGroup.summary.workerPlacements == a.workerPlacements;
assert defaultGroup.inventory.evaluatorPools == grouped.inventory.evaluatorPools;
assert extendsHosts a defaultGroup.summary;
assert a.ami == "ami-00000000000000001" && a.warm_workers == (if patroni then 2 else 1);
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
assert (split || builtins.seq receivers true) && a.endpoints == defaultGroup.summary.endpoints;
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
// lib.optionalAttrs split { inherit checks; }
