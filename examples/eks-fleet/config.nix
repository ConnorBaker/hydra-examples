{
  lib,
  builderPools ? null,
  sharedEvaluation ? false,
  installer ? false,
  # The disposable PostgreSQL fixture binds its own services and routes.
  # manifests.nix always uses the cluster defaults.
  serviceFile ? null,
  deploymentSpec ? import ../../modules/hydra/demo.nix,
  electedHosts ? false,
  routes ? { },
}:
let
  model = import ../../modules/hydra/grouped;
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
  pgServiceFile = if serviceFile == null then "${pgDir}/pg_service.conf" else serviceFile;
  pgCaPath = "${pgDir}/ca.pem";
  cacheKeySecret = "hydra-cache-key";
  cacheKeyPath = "/run/hydra-cache/signing-key";
  stagingKeySecret = "hydra-staging-key";

  dnsHost = name: "${name}.${namespace}.svc.cluster.local";
  plannerHost = dnsHost plannerName;
  stagingUrl = "http://${dnsHost stagingName}:${toString stagingPort}";

  demo = deploymentSpec;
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
    endpoints = defaultEndpoints // routes;
    serviceFile = pgServiceFile;
    elastic = !electedHosts;
    scalerElection = true;
  };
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
    evaluatorConfig
    bootstrapConfig
    ;
  validWarm = names: fleet.validWarm names && (builderPools == null || names == inventory.baseline);
  inherit (fleet.postgres pgCaPath) pgServiceConf roleServiceConf;
  # A new image may run the original Iets profile, but must not change the
  # meaning of an installed source. Recognise only this exact pair of profiles
  # (including both paths); keep using the saved arguments on both lanes.
  installation =
    args:
    let
      withArgs = evaluationArgs: lib.mapAttrs (_: s: s // { inherit evaluationArgs; }) args.sources;
      legacy = withArgs spec.legacyEvaluationArgs;
      keepLegacy =
        !sharedEvaluation
        && (args.saved or null) != null
        && args.sources == withArgs spec.evaluationArgs
        && args.saved.sources == legacy;
    in
    fleet.installation (args // lib.optionalAttrs keepLegacy { sources = legacy; });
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
  workerConfig =
    args:
    fleet.workerConfig (
      {
        receipt = args.receiptA;
        signingKeyPath = cacheKeyPath;
        port = workerPort;
        directory = "/execution";
      }
      // removeAttrs args [ "receiptA" ]
    );
  recoveryConfig = args: fleet.recoveryConfig ({ receiver = "eks-fleet-receiver"; } // args);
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
      && builtins.length (lib.unique values) == builtins.length workerNames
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
    slots
    validWarm
    bootstrapConfig
    profiles
    profileKeys
    claimants
    workerNames
    evaluatorNames
    evaluatorServices
    fleetDatabases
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
    pgServiceConf
    roleServiceConf
    evaluatorConfig
    installation
    setupAConfig
    setupBConfig
    fleetConfigs
    workerConfig
    scalerConfig
    recoveryConfig
    installationFingerprint
    ;
}
// lib.optionalAttrs installer {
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
