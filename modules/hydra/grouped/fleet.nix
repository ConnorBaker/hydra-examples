# Common Hydra wire configuration. No platform-specific inventory or actuator.
{
  lib,
  spec,
  elastic,
  sharedEvaluation ? false,
  # Persistent hosts can still have competing lifecycle controllers.
  scalerElection ? elastic,
  endpoints,
  serviceFile,
}:
let
  routing = import ./evaluation.nix { inherit lib spec sharedEvaluation; };
  topology = import ./topology.nix {
    inherit
      lib
      spec
      endpoints
      routing
      ;
  };
  inherit (topology)
    profiles
    claimants
    workerNames
    realizationLimits
    workerPlacements
    ;
  inherit (spec) project selection;
  validAuthorities =
    ids:
    builtins.isList ids
    && lib.length ids == 2
    && lib.length (lib.unique ids) == 2
    && lib.all (
      id: builtins.isString id && builtins.match "hydra-journal-v1:[0-9a-f]{64}" id != null
    ) ids;
  primaryEndpoint = lane: endpoints.evaluators.${routing.primary lane};
  pgTarget = service: { inherit service serviceFile; };
  mode = {
    groupedManaged = true;
    reserveWhileCold = elastic;
  };
  # Routes describe where a slot can be reached, not authorization to add
  # slots. Even consumers that render directly (without the EKS installer)
  # must use the ordered placements belonging to the provisioned group.
  matchesRoster =
    q: q.rule.placements == workerPlacements && q.destination.resourceLimits == realizationLimits;
  group = q: { inherit (q) wireHistory scope destination; };
  # Image defaults. Host-based callers pass their packaged executable paths.
  defaultPsql = "/bin/psql";
  defaultIets = "/bin/iets";
  evaluatorConfig =
    {
      journalService,
      sources,
      psql ? defaultPsql,
      iets ? defaultIets,
      authority ? null,
      epoch ? 0,
    }:
    assert lib.assertMsg (topology.exact profiles sources) "Unexpected evaluator profiles";
    {
      postgresJournal = {
        service = journalService;
        inherit serviceFile epoch;
      };
      inherit psql iets;
      profiles = map (lane: sources.${lane} // { key = "lane-${lane}"; }) profiles;
    }
    // lib.optionalAttrs (authority != null) { prelaunchAuthority = authority; };

  # The operator renders the template and then resolves these seven fields
  # from the independently checked A receipt before invoking the B writer.
  attachPaths =
    lib.genAttrs [ "wireHistory" "scope" ] (k: [
      "managedWarmQueue"
      k
    ])
    //
      lib.genAttrs [ "evaluationOrigin" "realizationOrigin" "ledgerHistory" "pool" "resourceLimits" ]
        (k: [
          "managedWarmQueue"
          "destination"
          k
        ]);
  setup =
    {
      lane,
      authority,
      firstReceipt ? null,
    }:
    let
      first = lane == builtins.head profiles;
      endpoint = primaryEndpoint lane;
    in
    assert lib.assertMsg (
      builtins.elem lane profiles && first == (firstReceipt == null)
    ) "Only lane a starts the group; other configured lanes must attach";
    # Bootstrap templates have no authority until both journals exist.
    assert lib.assertMsg (
      !sharedEvaluation
      || first
      || authority == null
      || (
        authority == firstReceipt.managedWarmQueue.rule.authority
        && endpoint == { inherit (firstReceipt) host port; }
      )
    ) "Attachment would split the shared evaluator";
    mode
    // {
      source = pgTarget "source_${lane}";
      ledger = pgTarget "ledger_${lane}";
      managed = pgTarget "managed";
      inherit (endpoint) host port;
      inherit project;
      jobset = lane;
      inherit scalerElection;
      invocationRange = {
        owner = "lane-${lane}";
        ranges = topology.invocationRanges;
      };
      inherit (spec) evaluationPlacement;
      rule = selection // {
        inherit authority;
        profile = "lane-${lane}";
        originStore = "local";
        storeDir = "/nix/store";
        placements = workerPlacements;
      };
    }
    // lib.optionalAttrs (spec ? evaluationGroupBudget) {
      # The native receipt echoes this policy (including limit order) and
      # encodes the absent fairness cap as null.
      evaluationGroupBudget = {
        maxPerLane = null;
      }
      // spec.evaluationGroupBudget;
    }
    // lib.optionalAttrs (spec.lanes.${lane} ? evaluationLimits) {
      evaluationResourceLimits = topology.evaluationLimits.${lane};
    }
    // (
      if first then
        {
          realizationResourceLimits = realizationLimits;
        }
      else
        {
          existingManaged = lib.mapAttrs (_: path: lib.getAttrFromPath path firstReceipt) attachPaths;
        }
    );
  bootstrapConfig =
    {
      sources,
      psql ? defaultPsql,
      iets ? defaultIets,
    }:
    let
      # The attach template contains only paths, not fabricated history IDs.
      projection = lib.foldl' lib.recursiveUpdate { } (
        map (path: lib.setAttrByPath path path) (builtins.attrValues attachPaths)
      );
    in
    routing.binding
    // lib.mergeAttrsList (
      map (slot: {
        "eval_${slot}" = evaluatorConfig {
          journalService = "journal_${slot}";
          inherit sources psql iets;
        };
      }) routing.slots
    )
    // lib.mergeAttrsList (
      map (lane: {
        "setup_${lane}" = setup {
          inherit lane;
          authority = null;
          firstReceipt = if lane == builtins.head profiles then null else projection;
        };
      }) profiles
    );

  fleetConfigs =
    {
      receipts,
      authorities ? null,
      sources,
      psql ? defaultPsql,
      iets ? defaultIets,
      readinessBudgetMs ? 1000,
      intervalMs ? 1000,
    }:
    let
      queue = lane: receipts.${lane}.managedWarmQueue;
      successor =
        lane:
        let
          peer = routing.successors.${lane};
        in
        endpoints.evaluators.${peer}
        // {
          # In shared mode neither jobset receipt names the fallback. Never
          # infer it from another jobset or accept the primary as its own peer.
          authority = if sharedEvaluation then builtins.elemAt authorities 1 else (queue peer).rule.authority;
          maxConcurrent = 2;
        };
      gwMember =
        lane:
        mode
        // {
          inherit project;
          jobset = lane;
          managedSuccessor = successor lane;
          remote = {
            registry = {
              backend = "postgres";
              executable = psql;
              postgres = pgTarget "source_${lane}";
            };
            managedWarmQueue = queue lane;
            evaluator = primaryEndpoint lane // {
              inherit iets;
              authority = (queue lane).rule.authority;
            };
            profiles = [
              {
                inherit project;
                jobset = lane;
                profile = "lane-${lane}";
              }
            ];
          };
        };
      schedule = {
        routes = map (
          id:
          endpoints.workers.${id}
          // {
            inherit (spec.slots.${id}) claimant;
            timeoutMs = 30000;
          }
        ) workerNames;
        admissionBatch = 4;
        realizationBatch = 8;
        interval = intervalMs;
      };
    in
    assert lib.assertMsg (
      builtins.isInt intervalMs && intervalMs > 0 && intervalMs < 4294967296
    ) "intervalMs must be a positive UInt32";
    assert lib.assertMsg (
      builtins.isInt readinessBudgetMs && readinessBudgetMs > 0
    ) "readinessBudgetMs must be a positive integer";
    assert lib.assertMsg (
      topology.exact profiles receipts && topology.exact profiles sources
    ) "Unexpected fleet profiles";
    assert lib.assertMsg (
      if sharedEvaluation then
        let
          histories = map (lane: (queue lane).evaluator) profiles ++ [
            (queue (builtins.head profiles)).destination
          ];
          # Same pairwise exclusions as the gateway: sharing a journal is
          # not permission to alias a ledger or a registration origin.
          distinct = xs: lib.length xs == lib.length (lib.unique xs);
        in
        validAuthorities authorities
        && distinct (map (h: h.ledgerHistory) histories)
        && distinct (
          lib.concatMap (h: [
            h.evaluationOrigin
            h.realizationOrigin
          ]) histories
        )
        && lib.all (
          lane:
          let
            q = queue lane;
          in
          {
            inherit (receipts.${lane}) host port;
          } == primaryEndpoint lane
          && q.rule.authority == builtins.head authorities
          && q.rule.profile == "lane-${lane}"
          &&
            q.evaluator.invocationRange == {
              owner = "lane-${lane}";
              ranges = topology.invocationRanges;
            }
          && q.evaluator.registry == pgTarget "source_${lane}"
          && q.evaluator.ledger == pgTarget "ledger_${lane}"
        ) profiles
      else
        lib.all (
          lane: (queue lane).rule.authority != (queue routing.successors.${lane}).rule.authority
        ) profiles
    ) "Invalid evaluator journal, profile or invocation allocation";
    assert lib.assertMsg (lib.all (
      lane:
      let
        r = receipts.${lane};
        q = queue lane;
      in
      r.project == project
      && r.jobset == lane
      && matchesRoster q
      && group q == group (queue (builtins.head profiles))
    ) profiles) "Receipts do not match the requested placements or shared execution group";
    {
      "gateway.json" = {
        jobsets = map (lane: {
          inherit project;
          name = lane;
          inherit (sources.${lane}) source;
          evaluationArgs = sources.${lane}.evaluationArgs or [ ];
          selections = [ selection ];
        }) profiles;
        remote = {
          managedWarmQueues = map gwMember profiles;
          inherit readinessBudgetMs;
        };
      };
      "shared-schedule.json" =
        schedule
        // mode
        // {
          lanes = map (lane: {
            inherit project;
            jobset = lane;
            managedWarmQueue = queue lane;
          }) profiles;
          remotePlanner = endpoints.planner // {
            timeoutMs = 10000;
          };
        };
    }
    // lib.mergeAttrsList (
      map (lane: {
        "lane-${lane}-schedule.json" = receipts.${lane} // schedule;
        "reconcile-${lane}.json" =
          receipts.${lane}
          // primaryEndpoint lane
          // {
            managedSuccessor = successor lane;
            trustDirectSuccess = true;
            managedSuccessorPolicy = {
              repair = true;
              autoSelect = true;
              autoSettle = false;
            };
          };
      }) profiles
    );

  poolConfig =
    receipt:
    let
      q = receipt.managedWarmQueue;
    in
    assert lib.assertMsg (matchesRoster q) "Worker roster does not match the managed pool";
    {
      postgres = pgTarget "managed";
      history = q.destination.ledgerHistory;
      inherit (q) wireHistory scope;
      inherit (q.destination) pool resourceLimits;
    };
  hostGroupConfig =
    {
      receipt,
      drain ? [ ],
      # Off by default: reopening a known invocation must be a deliberate
      # release of a drain, with the same policy on every controller.
      allowReopen ? false,
      quietMs ? 2000,
    }:
    assert lib.assertMsg (
      !elastic
      && scalerElection
      && (receipt.groupedManaged or false)
      && (receipt.scalerElection or false)
      && !(receipt.reserveWhileCold or false)
    ) "Host reconciliation requires a fixed, elected fleet";
    assert lib.assertMsg (topology.validWarm drain) "Unknown or duplicate drain target";
    assert builtins.isBool allowReopen && builtins.isInt quietMs && quietMs > 0;
    poolConfig receipt
    // {
      inherit claimants quietMs allowReopen;
      allowDrain = true;
      members = map (id: {
        inherit (spec.slots.${id}) claimant;
        inherit (endpoints.workers.${id}) host port;
        timeoutMs = 3000;
        drainRequested = builtins.elem id drain;
      }) workerNames;
    };
  # Common runtime identity, independent of publication and staging settings.
  workerBase =
    {
      receipt,
      claimant,
      directory,
      host ? "0.0.0.0",
      port,
    }:
    assert lib.assertMsg (builtins.elem claimant claimants) "Unknown realization claimant";
    poolConfig receipt
    // {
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
    };
  cachePolicy =
    {
      cacheBucket,
      region,
      cacheUrl ? null,
      cacheEndpoint ? null,
      compression ? null,
      ...
    }:
    if cacheUrl != null then
      # This is an in-host adapter, not a caller-selected upload destination.
      assert cacheUrl == "http://127.0.0.1:18082/cache" && cacheEndpoint == null && compression == null;
      {
        cache = cacheUrl;
      }
    else
      {
        privateS3Cache = {
          bucket = cacheBucket;
          inherit region;
        }
        // lib.optionalAttrs (cacheEndpoint != null) { endpoint = cacheEndpoint; }
        // lib.optionalAttrs (compression != null) { inherit compression; };
      };
  # Match the worker's HTTP(S) and absolute file cache forms. No query,
  # fragment or escaped controls. The worker still parses the complete URI.
  validCacheSelector =
    selector:
    let
      web = builtins.match "https?://([^/@]+@)?([[:alnum:]._~-]+|[[][[:xdigit:]:.]+[]])(:([0-9]{1,5}))?(/.*)?" selector;
      portText = builtins.elemAt web 3;
      port = lib.strings.toIntBase10 portText;
      validComponent =
        text:
        text == null
        || (
          builtins.match "([[:alnum:]._~!$&'()*+,;=:@/-]|%[[:xdigit:]]{2})*" text != null
          && builtins.match ".*%([01][[:xdigit:]]|7[fF]|[fF][5-9a-fA-F]).*" text == null
        );
    in
    builtins.isString selector
    && (
      if lib.hasPrefix "file:///" selector then
        validComponent (lib.removePrefix "file://" selector)
      else
        web != null
        && validComponent (builtins.elemAt web 0)
        && (portText == null || (port > 0 && port <= 65535))
        && validComponent (builtins.elemAt web 4)
    );
  hasAdvertisedCaches = caches: caches != null && caches != { };
  workerConfig =
    args@{
      receipt,
      claimant,
      directory,
      host ? "0.0.0.0",
      port,
      cacheBucket,
      region,
      signingKeyPath,
      advertisedDerivationCaches ? null,
      # Grouped workers default to importing signatures for advertised inputs.
      importAdvertisedSignatures ? hasAdvertisedCaches advertisedDerivationCaches,
      cacheUrl ? null,
      cacheEndpoint ? null,
      compression ? null,
    }:
    let
      base = workerBase {
        inherit
          receipt
          claimant
          directory
          host
          port
          ;
      };
      validCache =
        name:
        lib.any (scope: scope.key == name) base.launchScopes
        && validCacheSelector advertisedDerivationCaches.${name};
    in
    assert lib.assertMsg (
      advertisedDerivationCaches == null
      || (
        builtins.isAttrs advertisedDerivationCaches
        && lib.all validCache (builtins.attrNames advertisedDerivationCaches)
      )
    ) "Expected advertisedDerivationCaches keyed by launch scope with valid binary cache selectors";
    assert lib.assertMsg (builtins.isBool importAdvertisedSignatures)
      "importAdvertisedSignatures must be a boolean";
    assert lib.assertMsg (
      importAdvertisedSignatures -> hasAdvertisedCaches advertisedDerivationCaches
    ) "importAdvertisedSignatures requires at least one advertisedDerivationCaches entry";
    base
    // {
      publicationCache = cachePolicy args // {
        signingKey = signingKeyPath;
      };
    }
    // lib.optionalAttrs (hasAdvertisedCaches advertisedDerivationCaches) {
      inherit advertisedDerivationCaches importAdvertisedSignatures;
    };
  recoveryConfig =
    args@{
      receipt,
      cacheBucket,
      region,
      trustedPublicKey,
      directory ? "/tmp/recovery",
      receiver,
      cacheUrl ? null,
      cacheEndpoint ? null,
      compression ? null,
    }:
    mode
    // {
      inherit (receipt) project jobset managedWarmQueue;
      inherit receiver directory;
      trustedPublicKey = lib.strings.trim trustedPublicKey;
    }
    // cachePolicy args;
  pairedFingerprint =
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
              // lib.optionalAttrs (q ? evaluationGroupBudget) { inherit (q) evaluationGroupBudget; }
            )
            [
              receiptA
              receiptB
            ];
      }
    );
  # The old fingerprint covered both authorities through the two rules.
  # In shared-v1 the recovery authority must be bound independently.
  installationFingerprint =
    {
      receiptA,
      receiptB,
      authorities ? null,
    }:
    let
      original = pairedFingerprint receiptA receiptB;
    in
    if !sharedEvaluation then
      original
    else
      assert lib.assertMsg (
        validAuthorities authorities
        && lib.all (r: r.managedWarmQueue.rule.authority == builtins.head authorities) [
          receiptA
          receiptB
        ]
      ) "Expected shared primary and distinct recovery journals";
      builtins.hashString "sha256" (
        builtins.toJSON (routing.binding // { inherit original authorities; })
      );
  validate =
    firstOnly:
    import ./installation.nix {
      inherit firstOnly;
      inherit
        lib
        spec
        topology
        serviceFile
        scalerElection
        setup
        installationFingerprint
        routing
        validAuthorities
        ;
    };
in
# Export the supported deployment projections, not internal validation helpers.
builtins.seq topology {
  inherit (topology)
    workerNames
    profiles
    profileKeys
    evaluatorNames
    evaluatorServices
    fleetDatabases
    roleDatabases
    invocationRanges
    claimants
    evaluationLimits
    realizationLimits
    workerPlacements
    validWarm
    slots
    ;
  journalSlots = routing.slots;
  primaryJournal = routing.primary;
  inherit
    setup
    evaluatorConfig
    bootstrapConfig
    fleetConfigs
    poolConfig
    hostGroupConfig
    workerBase
    workerConfig
    recoveryConfig
    installationFingerprint
    ;
  installation = validate false;
  # A partial check is only an attachment precondition, never a record.
  firstSetup = validate true;
  postgres =
    pgCaPath:
    import ./postgres.nix {
      inherit lib pgCaPath;
      inherit (topology) fleetDatabases roleDatabases;
    };
}
