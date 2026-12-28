# Recovery contract of the public constructor. No providers, store writes or hosts.
{
  mkEc2Receiver,
  mkStaticEc2,
  fails,
  fresh,
  endpoints,
}:
let
  native = fresh ? provider;
  # Both roots pass their actual three-controller plan here. Supply the public
  # receiver-facing fields independently of mkStaticEc2 and the installer.
  checkReceiver =
    shared:
    let
      layout =
        useShared:
        if native then
          fresh // { shared_evaluation = useShared; }
        else if useShared then
          fresh
        else
          removeAttrs fresh [ "shared_evaluation" ];
      instanceId =
        if !native then
          "i-00000000000000099"
        else if fresh.provider == "azure" then
          "99999999-9999-9999-9999-999999999999"
        else
          "1914490037000000000";
      digest = builtins.hashString "sha256";
      key = name: "${name}:${builtins.substring 0 42 (digest name)}A=";
      keys = {
        artifact = key "artifacts";
        staging = {
          control1 = key "inputs-control1";
          control2 = key "inputs-control2";
          control3 = key "inputs-control3";
        };
      };
      bindings = {
        inherit keys endpoints;
        inherit (fresh) writer;
        cache =
          if native then
            fresh.cache
          else
            {
              inherit (fresh) region;
              bucket = fresh.cache_bucket;
            };
        staging = {
          hosts = builtins.attrNames keys.staging;
          port = 8081;
          url = "http://127.0.0.1:18081";
        };
      };
      # The same independent receipt data as tests/contracts, not the installer.
      # Use EC2 services, distinct lane origins and a full 64-digit wire history.
      inherit (builtins.fromJSON (builtins.readFile ../baseline/receipts.json)) receiptA receiptB;
      target = service: {
        inherit service;
        serviceFile = "/run/hydra-fleet/pg.conf";
      };
      journalAuthority = slot: "hydra-journal-v1:${digest slot}";
      receipt =
        r:
        let
          q = r.managedWarmQueue;
          slot = if shared then "a" else r.jobset;
        in
        removeAttrs r [ "reserveWhileCold" ]
        // endpoints.evaluators.${slot}
        // {
          managedWarmQueue = q // {
            wireHistory = digest "wire";
            rule = q.rule // {
              authority = journalAuthority slot;
            };
            evaluator = q.evaluator // {
              pool = "evaluation";
              evaluationOrigin = digest "eval-${r.jobset}";
              realizationOrigin = digest "realize-${r.jobset}";
              registry = target "source_${r.jobset}";
              ledger = target "ledger_${r.jobset}";
            };
            destination = q.destination // {
              pool = "warm";
              registry = target "managed";
              ledger = target "managed";
            };
          };
        };
      saved = {
        inherit bindings;
        authorities = [
          (journalAuthority "a")
          (journalAuthority "b")
        ];
        receipt_a = receipt receiptA;
        receipt_b = receipt receiptB;
      }
      // (if shared then { evaluationRouting = "shared-v1"; } else { });
      # The installer, not the receiver, binds both journals to the record.
      record = saved // {
        safety_fingerprint = (mkStaticEc2 (layout shared)).fleet.installationFingerprint {
          inherit (saved) authorities;
          receiptA = saved.receipt_a;
          receiptB = saved.receipt_b;
        };
      };
      args = {
        inherit instanceId keys;
        deployment = layout shared;
        completed = { inherit record; };
      };
      rendered = mkEc2Receiver args;
      expected =
        lane:
        {
          project = "demo";
          jobset = lane;
          groupedManaged = true;
          reserveWhileCold = false;
          inherit (record."receipt_${lane}") managedWarmQueue;
          directory = "/var/lib/hydra-ec2-receiver/${lane}";
          trustedPublicKey = keys.artifact;
        }
        // (
          if native then
            {
              receiver = "${fresh.provider}-canary-${instanceId}";
              cache = "http://127.0.0.1:18082/cache";
            }
          else
            {
              receiver = "ec2-canary-receiver";
              privateS3Cache = bindings.cache;
            }
        );
      # Selecting lane A must still reject a mismatched B receipt.
      refuse = patch: fails (mkEc2Receiver (args // patch)).profiles.a;
      badRecord = patch: refuse { completed.record = record // patch; };
      badBindings = patch: badRecord { bindings = bindings // patch; };
      badB = patch: badRecord { receipt_b = record.receipt_b // patch; };
      qa = record.receipt_a.managedWarmQueue;
      qb = record.receipt_b.managedWarmQueue;
      badQueueField =
        role: patch:
        badB {
          managedWarmQueue = qb // {
            ${role} = qb.${role} // patch;
          };
        };
    in
    # Exact profiles, not worker or publisher settings with extra fields.
    assert
      rendered == (
        {
          inherit instanceId;
          inherit (fresh) writer;
          profiles.a = expected "a";
          profiles.b = expected "b";
        }
        // (
          if native then
            {
              inherit (fresh)
                provider
                cache
                account
                receiver_ipv4
                ;
            }
          else
            { }
        )
      );
    assert builtins.all (node: refuse { instanceId = node.instance_id; }) (
      builtins.attrValues fresh.nodes
    );
    assert refuse { instanceId = "i-123"; };
    assert refuse {
      keys = keys // {
        artifact = keys.staging.control1;
      };
    };
    assert badBindings { writer = "other.invalid"; };
    assert badBindings {
      cache = bindings.cache // {
        bucket = "other-cache";
      };
    };
    assert badBindings {
      endpoints = endpoints // {
        planner.port = 1;
      };
    };
    assert badBindings {
      staging = bindings.staging // {
        hosts = [
          "control1"
          "control2"
        ];
      };
    };
    assert refuse { deployment = layout (!shared); };
    assert badRecord { evaluationRouting = if shared then null else "shared-v1"; };
    assert badRecord {
      authorities = [
        (journalAuthority "b")
        (journalAuthority "a")
      ];
    };
    assert badRecord { authorities = [ (journalAuthority "a") ]; };
    assert badRecord {
      authorities = [
        (journalAuthority "a")
        (journalAuthority "a")
      ];
    };
    assert badRecord { safety_fingerprint = digest "other"; };
    assert badRecord {
      authorities = [
        (journalAuthority "a")
        (journalAuthority "other")
      ];
    };
    assert badRecord {
      authorities = [
        (journalAuthority "a")
        "invalid"
      ];
    };
    assert badB {
      managedWarmQueue = qb // {
        wireHistory = digest "other";
      };
    };
    assert badB {
      managedWarmQueue = qb // {
        scope = digest "other";
      };
    };
    assert badQueueField "destination" { ledgerHistory = "foreign"; };
    assert badB { port = if shared then 20061 else 20060; };
    assert badB { groupedManaged = false; };
    assert badB { jobset = "a"; };
    assert badB { reserveWhileCold = true; };
    assert badB { scalerElection = false; };
    assert badB { project = "other"; };
    assert badQueueField "rule" { inherit (qa.rule) profile; };
    assert badQueueField "evaluator" { inherit (qa.evaluator) registry; };
    assert badQueueField "evaluator" { inherit (qa.evaluator) ledger; };
    assert badQueueField "evaluator" { inherit (qa.evaluator) invocationRange; };
    assert badQueueField "destination" { inherit (qb.evaluator) ledger; };
    assert badQueueField "destination" { inherit (qb.evaluator) registry; };
    rendered;
in
{
  paired = checkReceiver false;
  shared = checkReceiver true;
}
