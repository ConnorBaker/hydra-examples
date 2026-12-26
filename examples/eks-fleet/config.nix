{
  lib,
  builderPools ? null,
  sharedEvaluation ? false,
  installer ? false,
}:
let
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

  pgSecret = "hydra-postgres-control";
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

  demo = import ../../modules/hydra/demo.nix;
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
  routing = import ../../modules/hydra/evaluation.nix { inherit lib spec sharedEvaluation; };
  defaultEndpoints = {
    planner = {
      host = plannerHost;
      port = plannerPort;
    };
    evaluators = lib.genAttrs routing.slots (slot: {
      host = dnsHost "eval-${slot}";
      port = evalPort;
    });
    workers = lib.mapAttrs (name: _: {
      host = dnsHost name;
      port = workerPort;
    }) spec.slots;
  };
  model =
    serviceFile: endpoints:
    import ../../modules/hydra {
      inherit
        lib
        spec
        endpoints
        sharedEvaluation
        serviceFile
        ;
      elastic = true;
    };
  withService = args: model (args.serviceFile or pgServiceFile) defaultEndpoints;
  fleet = withService { };
  inherit (fleet)
    profiles
    profileKeys
    claimants
    workerNames
    evaluatorNames
    evaluatorServices
    fleetDatabases
    slots
    safetyFingerprint
    installationFingerprint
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
    # The local PostgreSQL harness supplies explicit ephemeral listener
    # ports, never taken from the receipt being verified. EKS uses DNS.
    (model (args.serviceFile or pgServiceFile) (
      defaultEndpoints
      // {
        evaluators = legacyEndpoints defaultEndpoints.evaluators routing.slots (args.evalHosts or null) (
          args.evalPorts or null
        );
      }
    )).installation
      (
        removeAttrs args [
          "serviceFile"
          "evalHosts"
          "evalPorts"
        ]
        // lib.optionalAttrs keepLegacy { sources = legacy; }
      );
  evaluatorConfig = args: (withService args).evaluatorConfig (removeAttrs args [ "serviceFile" ]);
  setupAConfig =
    {
      authorityA,
      evalHostA ? dnsHost "eval-a",
      serviceFile ? pgServiceFile,
      port ? evalPort,
    }:
    (withService { inherit serviceFile; }).setup {
      lane = "a";
      authority = authorityA;
      endpoint = {
        host = evalHostA;
        inherit port;
      };
    };
  setupBConfig =
    {
      authorityB,
      receiptA,
      evalHostB ? dnsHost (if sharedEvaluation then "eval-a" else "eval-b"),
      serviceFile ? pgServiceFile,
      port ? evalPort,
    }:
    assert !sharedEvaluation || receiptA.managedWarmQueue.rule.authority != authorityB;
    (withService { inherit serviceFile; }).setup {
      lane = "b";
      authority = if sharedEvaluation then receiptA.managedWarmQueue.rule.authority else authorityB;
      firstReceipt = receiptA;
      endpoint = {
        host = evalHostB;
        inherit port;
      };
    };

  # Compatibility for the original two-slot lib.eksFleet API only. Legacy
  # lists always denote these exact names, never the current placement order.
  oldWorkers = [
    "worker-a"
    "worker-b"
  ];
  legacyMap =
    names: xs:
    assert builtins.length names == builtins.length xs;
    builtins.listToAttrs (lib.zipListsWith lib.nameValuePair names xs);
  legacyEndpoints =
    defaults: names: hosts: ports:
    let
      asMap =
        values: key:
        if values == null then lib.mapAttrs (_: e: e.${key}) defaults else legacyMap names values;
      h = asMap hosts "host";
      p = asMap ports "port";
    in
    lib.mapAttrs (name: _: {
      host = h.${name};
      port = p.${name};
    }) defaults;
  fleetConfigs =
    {
      receiptA,
      receiptB,
      authorities ? null,
      sources,
      evalHosts ? null,
      evalPorts ? null,
      workerHosts ? null,
      workerPorts ? null,
      plannerHost ? dnsHost plannerName,
      plannerPort ? 50080,
      serviceFile ? pgServiceFile,
      psql ? "/bin/psql",
      iets ? "/bin/iets",
      readinessBudgetMs ? 1000,
      intervalMs ? 1000,
    }:
    (model serviceFile {
      evaluators = legacyEndpoints defaultEndpoints.evaluators routing.slots evalHosts evalPorts;
      workers = legacyEndpoints defaultEndpoints.workers oldWorkers workerHosts workerPorts;
      planner = {
        host = plannerHost;
        port = plannerPort;
      };
    }).fleetConfigs
      {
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
    (withService args).workerConfig (
      {
        receipt = args.receiptA;
        signingKeyPath = cacheKeyPath;
        port = workerPort;
        directory = "/execution";
      }
      // removeAttrs args [
        "serviceFile"
        "receiptA"
      ]
    );
  recoveryConfig = args: fleet.recoveryConfig ({ receiver = "eks-fleet-receiver"; } // args);
  scalerConfig =
    {
      receiptA,
      deploymentUids,
      warmWorkers ? inventory.baseline,
      serviceFile ? pgServiceFile,
      kubectl ? "/bin/kubectl",
      kubeconfig ? "/run/hydra/scaler/kubeconfig",
      intervalMs ? 1000,
      graceMs ? 30000,
      electionQuietMs ? 10000,
      parallelism ? 2,
    }:
    let
      uids =
        if builtins.isList deploymentUids then legacyMap oldWorkers deploymentUids else deploymentUids;
      values = builtins.attrValues uids;
    in
    assert lib.assertMsg (validWarm warmWorkers) "Invalid warm baseline";
    assert lib.assertMsg (
      fleet.exact workerNames uids
      && builtins.length (lib.unique values) == builtins.length workerNames
      && lib.all (uid: builtins.isString uid && builtins.match "[a-zA-Z0-9-]+" uid != null) values
    ) "Invalid worker Deployment UIDs";
    (withService { inherit serviceFile; }).poolConfig receiptA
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
        uid = uids.${name};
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
    pgSecret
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
    safetyFingerprint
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
