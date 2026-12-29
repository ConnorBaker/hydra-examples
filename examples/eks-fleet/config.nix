{
  lib,
  groupedPostgres,
  builderPools ? null,
  sharedEvaluation ? false,
  installer ? false,
}:
let
  model = import groupedPostgres;
  namespace = "hydra-fleet";
  plannerName = "highs";
  gatewayName = "gateway";
  coordinatorName = "coordinator";
  scalerName = "scaler";
  stagingName = "staging-cache";

  evalPort = 20060;
  workerPort = 20070;
  plannerPort = 50080;
  stagingPort = 8081;

  pgSecretControl = "hydra-postgres-control";
  pgSecretWorker = "hydra-postgres-worker";
  pgSecretEvalA = "hydra-postgres-eval-a";
  pgSecretEvalB = "hydra-postgres-eval-b";
  pgSecretBootstrap = "hydra-postgres-bootstrap";
  pgDir = "/run/hydra/postgres";
  pgServiceFile = "${pgDir}/pg_service.conf";
  pgCaPath = "${pgDir}/ca.pem";
  cacheKeySecret = "hydra-cache-key";
  cacheKeyPath = "/run/hydra-cache/signing-key";
  stagingKeySecret = "hydra-staging-key";

  dnsHost = name: "${name}.${namespace}.svc.cluster.local";
  plannerHost = dnsHost plannerName;
  stagingUrl = "http://${dnsHost stagingName}:${toString stagingPort}";

  demo = (import groupedPostgres).exampleSpec;
  inventory =
    if builderPools == null then
      {
        inherit (demo) placementOrder slots;
        poolFor = lib.genAttrs demo.placementOrder lib.id;
        baseline = [ ];
      }
    else
      import ./pools.nix {
        inherit lib;
        pools = builderPools;
      };
  spec = demo // {
    inherit (inventory) placementOrder slots;
  };
  journalSlots = model.journalSlots { inherit lib spec sharedEvaluation; };
  defaultEndpoints = {
    planner = {
      host = plannerHost;
      port = plannerPort;
    };
    evaluators = lib.genAttrs journalSlots (slot: {
      host = dnsHost "eval-${slot}";
      port = evalPort;
    });
    workers = lib.mapAttrs (name: _: {
      host = dnsHost name;
      port = workerPort;
    }) spec.slots;
  };
  fleet = model.mkFleet {
    inherit lib spec sharedEvaluation;
    endpoints = defaultEndpoints;
    serviceFile = pgServiceFile;
    elastic = true;
    scalerElection = true;
  };
  inherit (fleet) slots workerNames;
  validWarm = names: fleet.validWarm names && (builderPools == null || names == inventory.baseline);
  setupAConfig =
    { authorityA }:
    fleet.setup {
      lane = "a";
      authority = authorityA;
    };
  setupBConfig =
    { authorityB, receiptA }:
    assert !sharedEvaluation || receiptA.managedWarmQueue.rule.authority != authorityB;
    fleet.setup {
      lane = "b";
      authority = if sharedEvaluation then receiptA.managedWarmQueue.rule.authority else authorityB;
      firstReceipt = receiptA;
    };
  fleetConfigs =
    {
      receiptA,
      receiptB,
      authorities ? null,
      sources,
      psql ? "/bin/psql",
      iets ? "/bin/iets",
      readinessBudgetMs ? 1000,
      intervalMs ? 1000,
    }:
    fleet.fleetConfigs {
      receipts = {
        a = receiptA;
        b = receiptB;
      };
      inherit
        sources
        authorities
        psql
        iets
        readinessBudgetMs
        intervalMs
        ;
    };
  # Only the provider-authenticated sidecar may use HTTP publication here.
  validCache =
    args:
    builtins.elem (args.cacheUrl or null) [
      null
      "http://127.0.0.1:18082/cache"
    ];
  workerConfig =
    args:
    assert validCache args;
    fleet.workerConfig (
      {
        receipt = args.receiptA;
        signingKeyPath = cacheKeyPath;
        port = workerPort;
        directory = "/execution";
      }
      // removeAttrs args [ "receiptA" ]
    );
  recoveryConfig =
    args:
    assert validCache args;
    fleet.recoveryConfig ({ receiver = "eks-fleet-receiver"; } // args);
  scalerConfig =
    {
      receiptA,
      deploymentUids,
      warmWorkers ? inventory.baseline,
      kubectl ? "/bin/kubectl",
      kubeconfig ? "/run/hydra/scaler/kubeconfig",
      intervalMs ? 1000,
      graceMs ? 30000,
      electionQuietMs ? 10000,
      parallelism ? 2,
    }:
    let
      values = builtins.attrValues deploymentUids;
    in
    assert lib.assertMsg (validWarm warmWorkers) "Invalid warm baseline";
    assert lib.assertMsg (
      builtins.isAttrs deploymentUids
      && builtins.attrNames deploymentUids == builtins.sort builtins.lessThan workerNames
      && lib.allUnique values
      && lib.all (uid: builtins.isString uid && builtins.match "[a-zA-Z0-9-]+" uid != null) values
    ) "Invalid worker Deployment UIDs";
    fleet.poolConfig receiptA
    // {
      inherit
        parallelism
        intervalMs
        graceMs
        electionQuietMs
        ;
      kubernetes = { inherit kubectl kubeconfig namespace; };
      workers = map (name: {
        inherit name;
        uid = deploymentUids.${name};
        inherit (slots.${name}) claimant;
        baseline = builtins.elem name warmWorkers;
      }) workerNames;
    };

in
{
  inherit (fleet.postgres pgCaPath) pgServiceConf roleServiceConf;
  inherit (fleet)
    profiles
    profileKeys
    claimants
    workerNames
    evaluatorNames
    evaluatorServices
    fleetDatabases
    slots
    installationFingerprint
    installation
    evaluatorConfig
    bootstrapConfig
    ;
  inherit (inventory) poolFor baseline;
  inherit
    namespace
    plannerName
    gatewayName
    coordinatorName
    scalerName
    stagingName
    evalPort
    workerPort
    plannerPort
    stagingPort
    validWarm
    pgSecretControl
    pgSecretWorker
    pgSecretEvalA
    pgSecretEvalB
    pgSecretBootstrap
    pgDir
    pgServiceFile
    pgCaPath
    cacheKeySecret
    cacheKeyPath
    stagingKeySecret
    dnsHost
    plannerHost
    stagingUrl
    setupAConfig
    setupBConfig
    fleetConfigs
    workerConfig
    scalerConfig
    recoveryConfig
    ;
}
// lib.optionalAttrs installer {
  inherit (fleet) validCacheSelector;
  # Only the deployment helper needs the A-only validator. A full or
  # partially written B must never be mistaken for a clean prefix.
  preparing =
    args@{
      boot,
      live,
      sources,
      bindings,
    }:
    let
      desired = setupAConfig { authorityA = builtins.head boot.authorities; };
    in
    builtins.attrNames boot == [
      "authorities"
      "receipt_a"
    ]
    && builtins.attrNames live.lanes.b == [ "journal" ]
    && { inherit (boot.receipt_a) host port; } == { inherit (desired) host port; }
    && fleet.firstSetup args;
}
