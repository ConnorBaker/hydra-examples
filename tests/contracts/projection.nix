{
  lib,
  hydra,
  renderer,
}:
let
  writer = "writer.invalid";
  cache = {
    bucket = "fixture-cache";
    region = "us-east-2";
  };
  image = "example.invalid/fleet@sha256:${lib.concatStrings (lib.replicate 64 "0")}";
  key = c: "${c}:${lib.concatStrings (lib.replicate 43 c)}=";
  keys = {
    artifact = key "a";
    staging = {
      control1 = key "b";
      control2 = key "c";
    };
  };
  inherit (hydra.lib) groupedPostgres;
  sources = lib.genAttrs [ "a" "b" ] (lane: {
    source = "/run/hydra-fleet/sources/${lane}.nix";
    inherit (hydra.lib.groupedSpec) evaluationArgs;
  });
  rejected = value: !(builtins.tryEval (builtins.deepSeq value true)).success;
  logins =
    pg:
    lib.genAttrs [ "control" "worker" "eval-a" "eval-b" ] (
      role:
      pg.roleServiceConf {
        inherit writer role;
        password = "fixture-only";
      }
    );
  # Go through the grouped managed-EC2 adapter, including role and AZ checks.
  node =
    role: n: offset:
    let
      first = n == 1;
      suffix = lib.fixedWidthNumber 17 (n + offset);
    in
    {
      inherit role;
      az = if first then "us-east-2a" else "us-east-2b";
      ip = "10.42.${if first then "0" else "1"}.${toString (10 + offset)}";
      instance_id = "i-${suffix}";
      root_volume = "vol-${suffix}";
    }
    // lib.optionalAttrs (role == "evaluator") { lane = if first then "a" else "b"; }
    // lib.optionalAttrs (role == "worker") { slot = if first then "worker-a" else "worker-b"; };
  deployment = {
    inherit writer;
    inherit (cache) region;
    profile = "managed-ec2";
    cache_bucket = cache.bucket;
    static_fleet = lib.genAttrs [ "control" "evaluator" "worker" ] (_: {
      count = 2;
    });
    nodes = {
      control1 = node "control" 1 0;
      control2 = node "control" 2 0;
      evaluator1 = node "evaluator" 1 2;
      evaluator2 = node "evaluator" 2 2;
      worker1 = node "worker" 1 4;
      worker2 = node "worker" 2 4;
    };
  };
  inventory =
    d:
    import ../../modules/ec2/inventory.nix {
      inherit lib groupedPostgres;
      deployment = d;
    };
  platform =
    shared: ec2:
    let
      inherit (import ./observations.nix { inherit lib shared ec2; }) boot live;
      inherit (boot) authorities;
      grouped = inventory (deployment // { shared_evaluation = shared; });
      plan = import ../../modules/nixos/static-plan.nix {
        inherit
          lib
          groupedPostgres
          writer
          cache
          ;
        inherit (grouped.inventory) settings hosts staging;
        inputs = {
          a = "input-a";
          b = "input-b";
        };
        psql = "/bin/psql";
        iets = "/bin/iets";
      };
      # Inspect the actual module’s installer input and /etc journal without
      # parsing generated shell or building a NixOS machine.
      role =
        name:
        let
          module =
            import ../../modules/nixos/static-role.nix
              {
                inherit writer cache;
                inherit (grouped) fleet inventory;
                hydra = {
                  inherit (hydra) lib;
                  nixosModules.grouped-fleet = { };
                  packages.x86_64-linux.hydra-iets = "";
                };
              }
              name
              {
                inherit lib;
                config.hydraExamples.controllerIntervalMs = 1000;
                pkgs = {
                  stdenv.hostPlatform.system = "x86_64-linux";
                  postgresql = "";
                  python3 = "";
                  writeShellApplication = lib.id;
                  writeText = _: builtins.hashString "sha256";
                };
              };
          installer = builtins.head module.environment.systemPackages;
          inherit (installer.passthru) spec;
          journal = module.environment.etc."hydra-fleet/journal.json".text or null;
        in
        assert installer.name == "hydra-fleet-install";
        assert lib.hasInfix (builtins.hashString "sha256" (builtins.toJSON spec)) installer.text;
        assert spec.inspect == "${hydra.lib.fleetObserver}/fleet-inspect.sql";
        spec // lib.optionalAttrs (journal != null) { journal = builtins.fromJSON journal; };
      eks = import renderer {
        inherit lib;
        sharedEvaluation = shared;
        installer = true;
      };
      bindings.cluster = "fixture";
      install =
        args:
        if ec2 then
          plan.installation (args // { inherit keys; })
        else
          eks.installation ({ inherit bindings sources; } // args);
      fresh = { inherit boot live; };
      saved = install fresh;
      prefix = {
        inherit sources bindings;
        boot = removeAttrs boot [ "receipt_b" ];
        live = live // {
          lanes = live.lanes // {
            b = { inherit (live.lanes.b) journal; };
          };
        };
      };
      # preparing can either return false or fail an assertion.
      preparing = if ec2 then args: plan.preparing { inherit (args) boot live; } else eks.preparing;
      invalidPrefix = patch: !(builtins.tryEval (preparing (lib.recursiveUpdate prefix patch))).value;
      invalid = patch: rejected (install (lib.recursiveUpdate fresh patch));
      reopen = { inherit saved live; };
      invalidReplay = patch: rejected (install (lib.recursiveUpdate reopen patch));
      invalidRecord = record: rejected (install (reopen // { saved = record; }));
      qa = boot.receipt_a.managedWarmQueue;
      receipt = patch: invalid { boot.receipt_b.managedWarmQueue = patch; };
      oldLimits = [
        {
          name = "cpu";
          maximum = 1;
        }
      ];
      # Exercise agreement on obsolete limits, not just mismatched receipts.
      obsolete = input: {
        ${input}.receipt_b.managedWarmQueue.evaluator.resourceLimits = oldLimits;
        live.lanes.b.ledger.binding = [
          "evaluation"
          oldLimits
        ];
      };
      shortArgs = lib.mapAttrs (_: s: s // { evaluationArgs = lib.take 6 s.evaluationArgs; }) sources;
      receiptA = saved.receipt_a;
      args = {
        inherit sources receiptA authorities;
        receiptB = saved.receipt_b;
      };
    in
    {
      inherit saved live;
      # Child services answer from the synthetic inputs, not the saved record.
      replies = boot;
      prepared = preparing prefix;
      replay = install reopen;
      pg = logins (if ec2 then grouped.fleet.postgres "/run/hydra-fleet/ca.pem" else eks);
      refused = {
        # Check both receipts after the A-only bootstrap gate. A different
        # endpoint cannot become valid by retaining the old fingerprint.
        bootstrapPort = invalid { boot.receipt_a.port = 1; };
        nonIntegerPort = invalid { boot.receipt_b.port = 20060.0; };
        bootstrapHost = invalid { boot.receipt_b.host = "other.invalid"; };
        replayHost = invalidReplay { saved.receipt_a.host = "other.invalid"; };
        replayPort = invalidReplay { saved.receipt_b.port = 1; };
        group = receipt { scope = "foreign"; };
        wire = receipt { wireHistory = "foreign"; };
        election = invalid { boot.receipt_b.scalerElection = false; };
        cold = invalid { boot.receipt_b.reserveWhileCold = ec2; };
        wrongProfile = receipt { rule.profile = "lane-a"; };
        wrongLedger = receipt { evaluator.ledger.service = "ledger_a"; };
        history = receipt { destination.ledgerHistory = "foreign"; };
        placementOrder = receipt { rule.placements = lib.reverseList qa.rule.placements; };
        wrongAuthority = receipt {
          rule.authority = builtins.elemAt authorities (if shared then 1 else 0);
        };
        missingAuthority = invalid { boot.authorities = [ (builtins.head authorities) ]; };
        switchedJournals = invalid { boot.authorities = lib.reverseList authorities; };
        wrongJournal = invalid { live.lanes.b.journal.target = live.lanes.a.journal.target; };
        overlappingRange = invalid { live.lanes.b.source.first = 1000; };
        alteredPolicy = invalid { live.lanes.b.ledger.policy = live.lanes.a.ledger.policy; };
        changedBindings = invalidRecord (saved // { bindings = { }; });
        changedConfigHash = invalidRecord (saved // { safety_fingerprint = "invalid"; });
        firstHost = invalidPrefix { boot.receipt_a.host = "foreign"; };
        firstPort = invalidPrefix { boot.receipt_a.port = 1; };
        firstAuthority = invalidPrefix { boot.authorities = lib.reverseList authorities; };
        firstGroup = invalidPrefix { boot.receipt_a.managedWarmQueue.scope = "foreign"; };
        firstHistory = invalidPrefix { live.managed.wireHistory = "foreign"; };
        firstPolicy = invalidPrefix { live.lanes.a.ledger.policy = live.lanes.b.ledger.policy; };
        firstJournal = invalidPrefix { live.lanes.b.journal.target = live.lanes.a.journal.target; };
        secondReceipt = invalidPrefix { inherit boot; };
        secondHistory = invalidPrefix { inherit live; };
      }
      // lib.optionalAttrs (!ec2) {
        oldLimitsAtBootstrap = invalid (obsolete "boot");
        oldLimitsAtReplay = invalidReplay (obsolete "saved");
        missingBindings = invalidRecord (
          removeAttrs saved [
            "version"
            "bindings"
            "successors"
          ]
        );
        changedArgs = invalidRecord (saved // { sources = shortArgs; });
        changedSource = invalidReplay {
          sources = lib.recursiveUpdate sources { a.source = "other.nix"; };
        };
      }
      // lib.optionalAttrs (!ec2 && shared) {
        peerEndpoint = invalid { boot.receipt_b.host = "eval-b.hydra-fleet.svc.cluster.local"; };
        missingRecovery = rejected (eks.fleetConfigs (removeAttrs args [ "authorities" ]));
        aliasedRecovery = rejected (
          eks.fleetConfigs (args // { authorities = lib.replicate 2 (builtins.head authorities); })
        );
      };
    }
    // (
      if ec2 then
        {
          hosts = lib.genAttrs (builtins.attrNames deployment.nodes) role;
          journals = lib.genAttrs [ "a" "b" ] plan.journal;
          setup = {
            a = plan.setup {
              lane = "a";
              authority = builtins.head authorities;
            };
            b = plan.setup {
              lane = "b";
              firstReceipt = receiptA;
              authority = builtins.elemAt authorities (if shared then 0 else 1);
            };
          };
          files = plan.expected {
            inherit saved live;
            names = builtins.attrNames deployment.nodes;
          };
        }
      else
        {
          attach = eks.setupBConfig {
            inherit receiptA;
            authorityB = builtins.elemAt authorities 1;
          };
          bootstrap = eks.bootstrapConfig { inherit sources; };
          # Public Nix callers forward declared arguments, including sources and both authorities.
          configs = eks.fleetConfigs (builtins.intersectAttrs (builtins.functionArgs eks.fleetConfigs) args);
          objects = lib.concatMap (list: list.items) [
            (eks.mkFoundation { inherit image; })
            (eks.mkEvaluators {
              inherit image sources authorities;
              zones = [
                "us-east-2a"
                "us-east-2b"
              ];
            })
            (eks.mkBuilders {
              inherit receiptA;
              inherit (cache) region;
              cacheBucket = cache.bucket;
              workerImage = image;
              advertisedDerivationCaches.builder = eks.stagingUrl;
              trustedPublicKeys = [ "fixture:AAAA" ];
            })
            (eks.mkControlPlane (
              args
              // {
                inherit image;
                deploymentUids = {
                  worker-a = "uid-a";
                  worker-b = "uid-b";
                };
              }
            ))
          ];
        }
    );
  pair = shared: {
    ec2 = platform shared true;
    eks = platform shared false;
  };
in
{
  paired = pair false;
  shared = pair true;
  refusedFixed = rejected (inventory (deployment // { execution = "builder"; }));
}
