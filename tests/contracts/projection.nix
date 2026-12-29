{ lib, hydra }:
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
  # Use the same allowlisted renderer as deploy-eks-fleet, not a flake lookup.
  inherit (import ../../nix/eks-renderer.nix { inherit lib; }) renderer;
  demo = import ../../modules/hydra/demo.nix;
  profiles =
    evaluationArgs:
    lib.genAttrs [ "a" "b" ] (lane: {
      source = "/run/hydra-fleet/sources/${lane}.nix";
      inherit evaluationArgs;
    });
  sources = profiles demo.evaluationArgs;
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
      inherit lib;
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
          writer
          cache
          ;
        groupedPostgres = ../../modules/hydra/grouped;
        inherit (grouped.inventory) settings hosts staging;
        inputs = {
          a = "input-a";
          b = "input-b";
        };
        psql = "/bin/psql";
        iets = "/bin/iets";
      };
      # Read the raw module's installer input and /etc journal without a
      # NixOS evaluation. Capture writeText at the packaging boundary only.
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
                  inputs.iets.packages.x86_64-linux.default = "";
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
                  writeText = _: text: "@@${text}@@";
                };
              };
          installer = builtins.head module.environment.systemPackages;
          spec = builtins.fromJSON (
            builtins.elemAt (lib.splitString "@@" (builtins.unsafeDiscardStringContext installer.text)) 1
          );
          journal = module.environment.etc."hydra-fleet/journal.json".text or null;
        in
        assert installer.name == "hydra-fleet-install";
        assert
          spec.inspect == builtins.unsafeDiscardStringContext "${hydra.lib.fleetObserver}/fleet-inspect.sql";
        spec // lib.optionalAttrs (journal != null) { journal = builtins.fromJSON journal; };
      eks = import renderer {
        inherit lib;
        sharedEvaluation = shared;
        installer = true;
      };
      bindings = {
        cluster = "fixture";
      };
      install =
        args:
        if ec2 then
          plan.installation (args // { inherit keys; })
        else
          eks.installation ({ inherit bindings sources; } // args);
      saved = install { inherit boot live; };
      prefix = {
        inherit sources bindings;
        boot = removeAttrs boot [ "receipt_b" ];
        live = live // {
          lanes = live.lanes // {
            b = { inherit (live.lanes.b) journal; };
          };
        };
      };
      invalidPrefix =
        patch:
        rejected (
          assert eks.preparing (lib.recursiveUpdate prefix patch);
          true
        );
      qa = boot.receipt_a.managedWarmQueue;
      invalid = patch: rejected (install (lib.recursiveUpdate { inherit boot live; } patch));
      receipt = patch: invalid { boot.receipt_b.managedWarmQueue = patch; };
      oldLimits = [
        {
          name = "cpu";
          maximum = 1;
        }
      ];
      legacy = install {
        inherit boot live;
        sources = profiles demo.legacyEvaluationArgs;
      };
      old = lib.recursiveUpdate legacy {
        receipt_b.managedWarmQueue.evaluator.resourceLimits = oldLimits;
      };
      oldLive = lib.recursiveUpdate live {
        lanes.b.ledger.binding = [
          "evaluation"
          oldLimits
        ];
      };
      adopt = {
        inherit live;
        saved = removeAttrs saved [
          "version"
          "bindings"
          "successors"
        ];
        adoptLegacy = true;
      };
      receiptA = saved.receipt_a;
      receiptB = saved.receipt_b;
      args = {
        inherit
          sources
          receiptA
          receiptB
          authorities
          ;
      };
    in
    {
      inherit saved live;
      replay = install { inherit saved live; };
      pg = logins (if ec2 then grouped.fleet.postgres "/run/hydra-fleet/ca.pem" else eks);
      refused = {
        # Check both receipts after the A-only bootstrap gate. A different
        # endpoint cannot become valid by retaining the old fingerprint.
        bootstrapPort = invalid { boot.receipt_a.port = 1; };
        nonIntegerPort = invalid { boot.receipt_b.port = 20060.0; };
        bootstrapHost = invalid { boot.receipt_b.host = "other.invalid"; };
        replayHost = rejected (install {
          inherit live;
          saved = lib.recursiveUpdate saved { receipt_a.host = "other.invalid"; };
        });
        replayPort = rejected (install {
          inherit live;
          saved = lib.recursiveUpdate saved { receipt_b.port = 1; };
        });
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
        changedBindings = rejected (install {
          inherit live;
          saved = saved // {
            bindings = { };
          };
        });
        changedConfigHash = rejected (install {
          inherit live;
          saved = saved // {
            safety_fingerprint = "invalid";
          };
        });
      }
      // lib.optionalAttrs (!ec2) {
        firstHost = invalidPrefix { boot.receipt_a.host = "foreign"; };
        firstPort = invalidPrefix { boot.receipt_a.port = 1; };
        firstAuthority = invalidPrefix { boot.authorities = lib.reverseList authorities; };
        firstGroup = invalidPrefix { boot.receipt_a.managedWarmQueue.scope = "foreign"; };
        firstHistory = invalidPrefix { live.managed.wireHistory = "foreign"; };
        firstPolicy = invalidPrefix { live.lanes.a.ledger.policy = live.lanes.b.ledger.policy; };
        firstJournal = invalidPrefix { live.lanes.b.journal.target = live.lanes.a.journal.target; };
        secondReceipt = invalidPrefix { inherit boot; };
        secondHistory = invalidPrefix { inherit live; };
        oldLimitsAtBootstrap = rejected (install {
          live = oldLive;
          boot = boot // {
            inherit (old) receipt_b;
          };
        });
        legacyWithoutConsent = rejected (install (removeAttrs adopt [ "adoptLegacy" ]));
        changedSource = rejected (install {
          inherit live;
          saved = legacy;
          sources = sources // {
            a = sources.a // {
              source = "other.nix";
            };
          };
        });
      }
      // lib.optionalAttrs (!ec2 && shared) {
        legacyAdoption = rejected (install adopt);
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
          prepared = eks.preparing prefix;
          attach = eks.setupBConfig {
            inherit receiptA;
            authorityB = builtins.elemAt authorities 1;
          };
          bootstrap = eks.bootstrapConfig { inherit sources; };
          configs = eks.fleetConfigs args;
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
        // lib.optionalAttrs (!shared) {
          adopted = install adopt;
          legacy = install {
            saved = old;
            live = oldLive;
          };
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
