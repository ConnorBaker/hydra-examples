# Recovery contract of the public constructor. No providers, store writes or hosts.
{
  mkEc2Receiver,
  mkStaticEc2,
  fails,
  fresh,
  endpoints,
}:
let
  # All three providers exercise the same three-controller, two-worker plan.
  # Bind the saved receipts to independent routes, not the renderer under test.
  endpoint = host: port: { inherit host port; };
  routes = {
    planner = endpoint "localhost" 50080;
    evaluators.a = endpoint "127.0.0.1" 20060;
    evaluators.b = endpoint "127.0.0.1" 20061;
    workers.worker-a = endpoint "worker1" 20070;
    workers.worker-b = endpoint "worker2" 20070;
  };
  native = fresh ? provider;
  layout =
    shared:
    if native then
      fresh // { shared_evaluation = shared; }
    else if shared then
      fresh
    else
      removeAttrs fresh [ "shared_evaluation" ];
  instanceId =
    {
      ec2 = "i-00000000000000099";
      azure = "99999999-9999-9999-9999-999999999999";
      gcp = "1914490037000000000";
    }
    .${fresh.provider or "ec2"};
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
    inherit keys;
    inherit (fresh) writer;
    endpoints = routes;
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
  # Use VM services, distinct lane origins and a full 64-digit wire history.
  baseline = builtins.fromJSON (builtins.readFile ../baseline/receipts.json);
  target = service: {
    inherit service;
    serviceFile = "/run/hydra-fleet/pg.conf";
  };
  journal = slot: "hydra-journal-v1:${digest slot}";
  first = journal "a";
  second = journal "b";
  authorities = [
    first
    second
  ];
  receipt =
    shared: r:
    let
      q = r.managedWarmQueue;
      slot = if shared then "a" else r.jobset;
    in
    removeAttrs r [ "reserveWhileCold" ]
    // routes.evaluators.${slot}
    // {
      managedWarmQueue = q // {
        wireHistory = digest "wire";
        rule = q.rule // {
          authority = journal slot;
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
  recovery =
    if native then
      {
        receiver = "${fresh.provider}-canary-${instanceId}";
        cache = "http://127.0.0.1:18082/cache";
      }
    else
      {
        receiver = "ec2-canary-receiver";
        privateS3Cache = bindings.cache;
      };
  cloudFields =
    if native then
      {
        inherit (fresh) provider account receiver_ipv4;
        inherit (bindings) cache;
      }
    else
      { };
  checkReceiver =
    shared:
    let
      deployment = layout shared;
      receiptA = receipt shared baseline.receiptA;
      receiptB = receipt shared baseline.receiptB;
      record = {
        inherit bindings authorities;
        receipt_a = receiptA;
        receipt_b = receiptB;
        # The installer, not the receiver, binds both journals to the record.
        safety_fingerprint = (mkStaticEc2 deployment).fleet.installationFingerprint {
          inherit authorities receiptA receiptB;
        };
      }
      // (if shared then { evaluationRouting = "shared-v1"; } else { });
      args = {
        inherit instanceId keys deployment;
        completed = { inherit record; };
      };
      rendered = mkEc2Receiver args;
      expected =
        lane:
        recovery
        // {
          project = "demo";
          jobset = lane;
          groupedManaged = true;
          reserveWhileCold = false;
          inherit (record."receipt_${lane}") managedWarmQueue;
          directory = "/var/lib/hydra-ec2-receiver/${lane}";
          trustedPublicKey = keys.artifact;
        };
      # Selecting lane A must still reject a mismatched B receipt.
      refuse = patch: fails (mkEc2Receiver (args // patch)).profiles.a;
      badRecord = patch: refuse { completed.record = record // patch; };
      badBindings = patch: badRecord { bindings = bindings // patch; };
      badBinding = name: patch: badBindings { ${name} = bindings.${name} // patch; };
      badB = patch: badRecord { receipt_b = receiptB // patch; };
      qa = receiptA.managedWarmQueue;
      qb = receiptB.managedWarmQueue;
      badQueue = patch: badB { managedWarmQueue = qb // patch; };
      badField = role: patch: badQueue { ${role} = qb.${role} // patch; };
      badPair =
        a: b:
        badRecord {
          authorities = [
            a
            b
          ];
        };
    in
    # Exact profiles, not worker or publisher settings with extra fields.
    assert
      rendered == cloudFields
      // {
        inherit instanceId;
        inherit (fresh) writer;
        profiles.a = expected "a";
        profiles.b = expected "b";
      };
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
    assert badBinding "cache" { bucket = "other-cache"; };
    assert badBinding "endpoints" { planner.port = 1; };
    assert badBinding "staging" {
      hosts = [
        "control1"
        "control2"
      ];
    };
    assert refuse { deployment = layout (!shared); };
    assert badRecord { evaluationRouting = if shared then null else "shared-v1"; };
    assert badRecord { authorities = [ first ]; };
    assert badPair second first;
    assert badPair first first;
    assert badPair first (journal "other");
    assert badPair first "invalid";
    assert badRecord { safety_fingerprint = digest "other"; };
    assert badQueue { wireHistory = digest "other"; };
    assert badQueue { scope = digest "other"; };
    assert badField "destination" { ledgerHistory = "foreign"; };
    assert badB { port = if shared then 20061 else 20060; };
    assert badB { groupedManaged = false; };
    assert badB { jobset = "a"; };
    assert badB { reserveWhileCold = true; };
    assert badB { scalerElection = false; };
    assert badB { project = "other"; };
    assert badField "rule" { inherit (qa.rule) profile; };
    assert badField "evaluator" { inherit (qa.evaluator) registry; };
    assert badField "evaluator" { inherit (qa.evaluator) ledger; };
    assert badField "evaluator" { inherit (qa.evaluator) invocationRange; };
    assert badField "destination" { inherit (qb.evaluator) ledger; };
    assert badField "destination" { inherit (qb.evaluator) registry; };
    rendered;
in
assert endpoints == routes;
{
  paired = checkReceiver false;
  shared = checkReceiver true;
}
