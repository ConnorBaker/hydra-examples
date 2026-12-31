# Public inputs only. Render on the provisioner after successful fleet canary,
# never by giving the receiver the installation directory or a worker profile.
{ lib, mkStaticEc2 }:
{
  deployment,
  completed,
  keys,
  instanceId,
}:
let
  group = mkStaticEc2 deployment;
  cloud = deployment ? provider;
  provider = deployment.provider or "ec2";
  idPattern = {
    azure = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
    gcp = "[1-9][0-9]{0,19}";
    ec2 = "i-[0-9a-f]{17}";
  };
  route = lib.optionalAttrs cloud { cacheUrl = "http://127.0.0.1:18082/cache"; };
  inherit (group) fleet;
  # Preserve absence for the stock recipe; even a null extra binding is foreign.
  workloadBinding = builtins.intersectAttrs { workload = null; };
  binding = workloadBinding group.summary;
  inherit (completed) record;
  inherit (record.bindings) cache writer;
  # Paired and shared installations can have identical physical endpoints.
  # Bind the receiver to the installed journal assignment as well.
  routingMatches =
    if deployment.shared_evaluation or false then
      (record.evaluationRouting or null) == "shared-v1"
    else
      !(record ? evaluationRouting);
  journals = builtins.listToAttrs (
    lib.zipListsWith lib.nameValuePair fleet.journalSlots record.authorities
  );
  executionGroup = receipt: {
    inherit (receipt.managedWarmQueue) wireHistory scope destination;
  };
  fingerprint = fleet.installationFingerprint {
    receiptA = record.receipt_a;
    receiptB = record.receipt_b;
    inherit (record) authorities;
  };
  profiles = lib.genAttrs fleet.profiles (
    lane:
    let
      receipt = record."receipt_${lane}";
      inherit (receipt.managedWarmQueue) rule evaluator destination;
      # Ask the installed fleet model for the targets the receiver will use.
      # Only the provisioner's live verification can attest the histories.
      expected = fleet.setup {
        inherit lane;
        authority = journals.${fleet.primaryJournal lane};
        firstReceipt = if lane == "a" then null else record.receipt_a;
      };
    in
    assert lib.assertMsg (
      receipt.groupedManaged
      && receipt.project == expected.project
      && receipt.jobset == lane
      && receipt.scalerElection
      && !(receipt.reserveWhileCold or false)
      && receipt.host == expected.host
      && receipt.port == expected.port
      && rule == expected.rule
      && evaluator.registry == expected.source
      && evaluator.ledger == expected.ledger
      && evaluator.invocationRange == expected.invocationRange
      && builtins.toJSON evaluator.resourceLimits == builtins.toJSON expected.evaluationResourceLimits
      && destination.registry == expected.managed
      && destination.ledger == expected.managed
    ) "Expected the installed grouped ${expected.project} receipt for ${lane}";
    fleet.recoveryConfig (
      route
      // {
        inherit receipt;
        inherit (cache) region;
        cacheBucket = cache.bucket;
        trustedPublicKey = keys.artifact;
        receiver = if cloud then "${provider}-canary-${instanceId}" else "ec2-canary-receiver";
        directory = "/var/lib/hydra-ec2-receiver/${lane}";
      }
    )
  );
in
assert lib.assertMsg (
  (!cloud || provider == "azure" || provider == "gcp")
  && builtins.isString instanceId
  && builtins.match idPattern.${provider} instanceId != null
  && (
    !cloud || (builtins.isString (deployment.receiver_ipv4 or null) && deployment.receiver_ipv4 != "")
  )
  && lib.all (
    node: lib.toLower node.instance_id != instanceId && (!cloud || node.ip != deployment.receiver_ipv4)
  ) (builtins.attrValues deployment.nodes)
) "Provide a separate receiver instance";
assert lib.assertMsg (
  record.bindings.keys == keys
  && writer == deployment.writer
  && cache == group.summary.cache
  && !(record.bindings ? site)
  && builtins.toJSON (workloadBinding record.bindings) == builtins.toJSON binding
  && (
    binding ? workload
    -> (
      record.bindings.inputs == lib.mapAttrs (_: builtins.hashString "sha256") binding.workload.inputs
      &&
        record.sources == lib.genAttrs fleet.profiles (lane: {
          source = "/run/hydra-fleet/sources/${lane}.nix";
          inherit (group.spec) evaluationArgs;
        })
    )
  )
  && (
    cloud
    ->
      cache.provider == provider
      && cache == deployment.cache
      && builtins.isString cache.reader
      && cache.reader != ""
      && cache.reader != cache.writer
  )
  && record.bindings.endpoints == group.inventory.endpoints
  && record.bindings.staging == group.inventory.staging
  && routingMatches
  && builtins.length record.authorities == builtins.length fleet.journalSlots
  && lib.unique record.authorities == record.authorities
  && lib.all (
    id: builtins.isString id && builtins.match "hydra-journal-v1:[0-9a-f]{64}" id != null
  ) record.authorities
  && executionGroup record.receipt_a == executionGroup record.receipt_b
  && record.safety_fingerprint == fingerprint
) "Installation, public trust and deployment disagree";
# Refuse a mismatched pair even if a caller selects just one profile.
builtins.deepSeq profiles { inherit instanceId writer profiles; }
// binding
// lib.optionalAttrs cloud {
  inherit provider cache;
  inherit (deployment) account receiver_ipv4;
}
