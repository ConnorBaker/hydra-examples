{ lib }:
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

  profiles = [
    "a"
    "b"
  ];
  profileKeys = [
    "lane-a"
    "lane-b"
  ];
  claimants = [
    "19"
    "20"
  ];
  workerNames = [
    "worker-a"
    "worker-b"
  ];
  evaluatorNames = [
    "eval-a"
    "eval-b"
  ];
  evaluatorServices = [
    "journal_a"
    "journal_b"
  ];
  fleetDatabases = [
    "source_a"
    "ledger_a"
    "source_b"
    "ledger_b"
    "managed"
    "journal_a"
    "journal_b"
  ];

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

  pgTarget = service: serviceFile: { inherit service serviceFile; };

  # libpq parseServiceFile() reads values after '=' literally without backslash
  # unescaping; reject newlines and leading/trailing whitespace.
  pgServiceConf =
    {
      writer,
      password ? null,
      caPath ? pgCaPath,
      user ? "hydra_control",
      databases ? fleetDatabases,
      entries ? null,
      port ? 5432,
      sslmode ? "verify-full",
    }:
    let
      rows =
        if entries != null then
          entries
        else
          lib.genAttrs databases (_: {
            inherit user password;
          });
      renderRow =
        db: entry:
        assert entry.password != null;
        assert !(lib.hasInfix "\n" entry.password) && !(lib.hasInfix "\r" entry.password);
        assert entry.password == lib.strings.trim entry.password;
        lib.concatStringsSep "\n" (
          [
            "[${db}]"
            "host=${writer}"
            "port=${toString port}"
            "user=${entry.user}"
            "password=${entry.password}"
            "dbname=${db}"
            "sslmode=${sslmode}"
          ]
          ++ lib.optional (
            caPath != null && (sslmode == "verify-ca" || sslmode == "verify-full")
          ) "sslrootcert=${caPath}"
        )
        + "\n\n";
    in
    lib.concatStrings (lib.mapAttrsToList renderRow rows);

  invocationRanges = [
    {
      authority = "lane-a";
      first = 1;
      last = 1000;
    }
    {
      authority = "lane-b";
      first = 1001;
      last = 2000;
    }
  ];

  realizationLimits = map (name: {
    inherit name;
    maximum = 1;
  }) workerNames;

  workerPlacements = lib.imap0 (i: name: {
    id = name;
    worker = name;
    operation = toString (81 + i);
    claimant = builtins.elemAt claimants i;
    profile = "builder";
    targetStore = "local";
    demand = [
      {
        inherit name;
        units = 1;
      }
    ];
  }) workerNames;

  evaluationPlacement = {
    worker = "eval";
    operation = "3";
    claimant = "4";
    demand = [
      {
        name = "cpu";
        units = 1;
      }
    ];
  };

  evaluatorConfig =
    {
      journalService,
      sources,
      serviceFile ? pgServiceFile,
      psql ? "/bin/psql",
      iets ? "/bin/iets",
      authority ? null,
      epoch ? 0,
    }:
    {
      postgresJournal = {
        service = journalService;
        inherit serviceFile epoch;
      };
      inherit psql iets;
      profiles = lib.imap0 (
        i: lane: sources.${lane} // { key = builtins.elemAt profileKeys i; }
      ) profiles;
    }
    // lib.optionalAttrs (authority != null) { prelaunchAuthority = authority; };

  setupAConfig =
    {
      authorityA,
      evalHostA ? dnsHost "eval-a",
      serviceFile ? pgServiceFile,
      port ? evalPort,
    }:
    {
      source = pgTarget "source_a" serviceFile;
      ledger = pgTarget "ledger_a" serviceFile;
      managed = pgTarget "managed" serviceFile;
      host = evalHostA;
      inherit port;
      project = "demo";
      jobset = "a";
      groupedManaged = true;
      reserveWhileCold = true;
      scalerElection = true;
      evaluationResourceLimits = [
        {
          name = "cpu";
          maximum = 4;
        }
      ];
      realizationResourceLimits = realizationLimits;
      invocationRange = {
        owner = "lane-a";
        ranges = invocationRanges;
      };
      inherit evaluationPlacement;
      rule = {
        authority = authorityA;
        profile = "lane-a";
        name = [
          "ci"
          "job"
        ];
        output = "out";
        originStore = "local";
        storeDir = "/nix/store";
        placements = workerPlacements;
      };
    };

  setupBConfig =
    {
      authorityB,
      receiptA,
      evalHostB ? dnsHost "eval-b",
      serviceFile ? pgServiceFile,
      port ? evalPort,
    }:
    let
      qa = receiptA.managedWarmQueue;
      da = qa.destination;
    in
    {
      source = pgTarget "source_b" serviceFile;
      ledger = pgTarget "ledger_b" serviceFile;
      managed = pgTarget "managed" serviceFile;
      host = evalHostB;
      inherit port;
      project = "demo";
      jobset = "b";
      groupedManaged = true;
      reserveWhileCold = true;
      scalerElection = true;
      invocationRange = {
        owner = "lane-b";
        ranges = invocationRanges;
      };
      existingManaged = {
        inherit (da)
          evaluationOrigin
          realizationOrigin
          ledgerHistory
          pool
          resourceLimits
          ;
        inherit (qa) wireHistory scope;
      };
      inherit evaluationPlacement;
      rule = {
        authority = authorityB;
        profile = "lane-b";
        name = [
          "ci"
          "job"
        ];
        output = "out";
        originStore = "local";
        storeDir = "/nix/store";
        placements = workerPlacements;
      };
    };

  fleetConfigs =
    {
      receiptA,
      receiptB,
      sources,
      evalHosts ? map dnsHost evaluatorNames,
      evalPorts ? [
        evalPort
        evalPort
      ],
      workerHosts ? map dnsHost workerNames,
      workerPorts ? [
        workerPort
        workerPort
      ],
      plannerHost ? dnsHost plannerName,
      plannerPort ? 50080,
      serviceFile ? pgServiceFile,
      psql ? "/bin/psql",
      iets ? "/bin/iets",
      readinessBudgetMs ? 1000,
      intervalMs ? 1000,
    }:
    let
      qa = receiptA.managedWarmQueue;
      qb = receiptB.managedWarmQueue;
      authA = qa.rule.authority;
      authB = qb.rule.authority;
      gwMember =
        jobset: profileKey: sourceSvc: queue: authority: host: port: succAuthority: succHost: succPort: {
          project = "demo";
          inherit jobset;
          groupedManaged = true;
          reserveWhileCold = true;
          managedSuccessor = {
            authority = succAuthority;
            host = succHost;
            port = succPort;
            maxConcurrent = 2;
          };
          remote = {
            registry = {
              backend = "postgres";
              executable = psql;
              postgres = pgTarget sourceSvc serviceFile;
            };
            managedWarmQueue = queue;
            evaluator = {
              inherit
                authority
                host
                port
                iets
                ;
            };
            profiles = [
              {
                project = "demo";
                inherit jobset;
                profile = profileKey;
              }
            ];
          };
        };
      routes = lib.imap0 (i: claimant: {
        inherit claimant;
        host = builtins.elemAt workerHosts i;
        port = builtins.elemAt workerPorts i;
        timeoutMs = 30000;
      }) claimants;
    in
    {
      "gateway.json" = {
        jobsets = map (lane: {
          project = "demo";
          name = lane;
          source = sources.${lane}.source;
          evaluationArgs = sources.${lane}.evaluationArgs or [ ];
          selections = [
            {
              name = [
                "ci"
                "job"
              ];
              output = "out";
            }
          ];
        }) profiles;
        remote = {
          managedWarmQueues = [
            (gwMember "a" "lane-a" "source_a" qa authA (builtins.elemAt evalHosts 0)
              (builtins.elemAt evalPorts 0)
              authB
              (builtins.elemAt evalHosts 1)
              (builtins.elemAt evalPorts 1)
            )
            (gwMember "b" "lane-b" "source_b" qb authB (builtins.elemAt evalHosts 1)
              (builtins.elemAt evalPorts 1)
              authA
              (builtins.elemAt evalHosts 0)
              (builtins.elemAt evalPorts 0)
            )
          ];
          inherit readinessBudgetMs;
        };
      };
      "shared-schedule.json" = {
        groupedManaged = true;
        reserveWhileCold = true;
        lanes = [
          {
            project = "demo";
            jobset = "a";
            managedWarmQueue = qa;
          }
          {
            project = "demo";
            jobset = "b";
            managedWarmQueue = qb;
          }
        ];
        inherit routes;
        admissionBatch = 4;
        realizationBatch = 8;
        interval = intervalMs;
        remotePlanner = {
          host = plannerHost;
          port = plannerPort;
          timeoutMs = 10000;
        };
      };
      "lane-a-schedule.json" = receiptA // {
        inherit routes;
        admissionBatch = 4;
        realizationBatch = 8;
        interval = intervalMs;
      };
      "lane-b-schedule.json" = receiptB // {
        inherit routes;
        admissionBatch = 4;
        realizationBatch = 8;
        interval = intervalMs;
      };
      "reconcile-a.json" = receiptA // {
        host = builtins.elemAt evalHosts 0;
        port = builtins.elemAt evalPorts 0;
        managedSuccessor = {
          authority = authB;
          host = builtins.elemAt evalHosts 1;
          port = builtins.elemAt evalPorts 1;
          maxConcurrent = 2;
        };
        trustDirectSuccess = true;
        managedSuccessorPolling = "auto-select-group";
      };
      "reconcile-b.json" = receiptB // {
        host = builtins.elemAt evalHosts 1;
        port = builtins.elemAt evalPorts 1;
        managedSuccessor = {
          authority = authA;
          host = builtins.elemAt evalHosts 0;
          port = builtins.elemAt evalPorts 0;
          maxConcurrent = 2;
        };
        trustDirectSuccess = true;
        managedSuccessorPolling = "auto-select-group";
      };
    };

  workerConfig =
    {
      receiptA,
      claimant,
      cacheBucket,
      region,
      signingKeyPath ? cacheKeyPath,
      serviceFile ? pgServiceFile,
      host ? "0.0.0.0",
      port ? workerPort,
      directory ? "/execution",
      advertisedDerivationCaches ? null,
      importAdvertisedSignatures ? (
        advertisedDerivationCaches != null && advertisedDerivationCaches != { }
      ),
      cacheEndpoint ? null,
      compression ? null,
    }:
    let
      qa = receiptA.managedWarmQueue;
      da = qa.destination;
      s3Policy = {
        bucket = cacheBucket;
        inherit region;
      }
      // lib.optionalAttrs (cacheEndpoint != null) { endpoint = cacheEndpoint; }
      // lib.optionalAttrs (compression != null) { inherit compression; };
    in
    {
      postgres = pgTarget "managed" serviceFile;
      history = da.ledgerHistory;
      inherit (qa) wireHistory scope;
      inherit (da) pool resourceLimits;
      inherit
        claimants
        claimant
        host
        port
        directory
        ;
      launchScopes = [
        {
          key = "builder";
          systems = [ "x86_64-linux" ];
        }
      ];
      publicationCache = {
        privateS3Cache = s3Policy;
        signingKey = signingKeyPath;
      };
    }
    // lib.optionalAttrs (advertisedDerivationCaches != null && advertisedDerivationCaches != { }) {
      inherit advertisedDerivationCaches importAdvertisedSignatures;
    };

  scalerConfig =
    {
      receiptA,
      deploymentUids,
      warmWorkers ? [ ],
      serviceFile ? pgServiceFile,
      kubectl ? "/bin/kubectl",
      kubeconfig ? "/run/hydra/scaler/kubeconfig",
      intervalMs ? 1000,
      graceMs ? 30000,
      electionQuietMs ? 10000,
      parallelism ? 2,
    }:
    let
      qa = receiptA.managedWarmQueue;
      da = qa.destination;
    in
    {
      postgres = pgTarget "managed" serviceFile;
      history = da.ledgerHistory;
      inherit (qa) wireHistory scope;
      inherit (da) pool resourceLimits;
      inherit
        parallelism
        intervalMs
        graceMs
        electionQuietMs
        ;
      kubernetes = { inherit kubectl kubeconfig namespace; };
      workers = lib.imap0 (i: name: {
        inherit name;
        uid = builtins.elemAt deploymentUids i;
        claimant = builtins.elemAt claimants i;
        baseline = builtins.elem name warmWorkers;
      }) workerNames;
    };

  recoveryConfig =
    {
      receipt,
      cacheBucket,
      region,
      trustedPublicKey,
      directory ? "/tmp/recovery",
      receiver ? "eks-fleet-receiver",
      cacheEndpoint ? null,
      compression ? null,
    }:
    let
      s3Policy = {
        bucket = cacheBucket;
        inherit region;
      }
      // lib.optionalAttrs (cacheEndpoint != null) { endpoint = cacheEndpoint; }
      // lib.optionalAttrs (compression != null) { inherit compression; };
    in
    {
      groupedManaged = true;
      reserveWhileCold = true;
      inherit (receipt) project jobset managedWarmQueue;
      inherit receiver directory;
      trustedPublicKey = lib.strings.trim trustedPublicKey;
      privateS3Cache = s3Policy;
    };

  safetyFingerprint =
    receiptA: receiptB:
    let
      qa = receiptA.managedWarmQueue;
    in
    builtins.hashString "sha256" (
      builtins.toJSON {
        inherit (qa) wireHistory scope;
        destination = {
          inherit (qa.destination)
            ledgerHistory
            evaluationOrigin
            realizationOrigin
            pool
            resourceLimits
            ;
        };
        lanes =
          map
            (
              r:
              let
                q = r.managedWarmQueue;
              in
              {
                inherit (r) project jobset;
                evaluatorLedgerHistory = q.evaluator.ledgerHistory;
                invocationRange = q.evaluator.invocationRange or null;
                inherit (q) rule;
              }
            )
            [
              receiptA
              receiptB
            ];
      }
    );
in
{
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
    evaluatorConfig
    setupAConfig
    setupBConfig
    fleetConfigs
    workerConfig
    scalerConfig
    recoveryConfig
    safetyFingerprint
    ;
}
