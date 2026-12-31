# Pure renderer used both before distributing the installation record and on
# each host. The observation must come from the trusted database operator, not
# the role's own login (no application role can read all seven databases).
{
  lib,
  groupedPostgres,
  settings,
  hosts,
  writer,
  staging,
  cache,
  inputs,
  workload ? null,
  controllerIntervalMs ? 1000,
  psql,
  iets,
}:
let
  fleet = (import groupedPostgres).mkFleet (settings // { inherit lib; });
  binding = lib.optionalAttrs (workload != null) { inherit workload; };
  inherit (settings) endpoints;
  inherit (settings.spec) evaluationArgs;
  sources = lib.genAttrs fleet.profiles (lane: {
    source = "/run/hydra-fleet/sources/${lane}.nix";
    inherit evaluationArgs;
  });
  evaluator =
    lane: authority:
    fleet.evaluatorConfig {
      inherit
        authority
        sources
        psql
        iets
        ;
      journalService = "journal_${lane}";
    };
  validKeys =
    keys:
    let
      public = [ keys.artifact ] ++ builtins.attrValues keys.staging;
      parts = map (k: lib.splitString ":" k) public;
      distinct = f: lib.length public == lib.length (lib.unique (map f parts));
    in
    builtins.attrNames keys == [
      "artifact"
      "staging"
    ]
    && builtins.attrNames keys.staging == staging.hosts
    && lib.all (k: builtins.match "[A-Za-z0-9_.-]+:[A-Za-z0-9+/]{43}=" k != null) public
    && distinct builtins.head
    && distinct lib.last;
  installation =
    {
      live,
      keys,
      boot ? null,
      saved ? null,
    }:
    assert lib.assertMsg (validKeys keys)
      "Expected separate publication and per-controller input public keys";
    # The model checks the entire record. Also reject changes of JSON number
    # type within the custom binding (Nix equality accepts 1.0 for 1).
    assert lib.assertMsg (
      saved == null
      || workload == null
      || builtins.toJSON (saved.bindings.workload or null) == builtins.toJSON workload
    ) "Changed installation workload";
    fleet.installation {
      inherit
        live
        sources
        saved
        boot
        ;
      # Bind logical addresses, source contents and public trust, not
      # disposable disks, instance IDs or current controller leadership.
      bindings = {
        inherit
          endpoints
          writer
          staging
          cache
          inputs
          keys
          psql
          iets
          ;
      }
      // binding;
    };
  files =
    name:
    { live, saved }:
    let
      record = installation {
        inherit live saved;
        inherit (saved.bindings) keys;
      };
      receipts = lib.genAttrs fleet.profiles (lane: record."receipt_${lane}");
      # The two jobset receipts can share an initial authority. The listener
      # still belongs to its own physical journal, including the standby.
      journals = builtins.listToAttrs (
        lib.zipListsWith lib.nameValuePair fleet.journalSlots record.authorities
      );
      receipt = receipts.a;
      host = hosts.${name};
    in
    # Force validation even when only one host's projection is requested.
    builtins.deepSeq record
      {
        control =
          fleet.fleetConfigs {
            inherit (record) authorities;
            intervalMs = controllerIntervalMs;
            inherit
              sources
              receipts
              psql
              iets
              ;
          }
          // {
            "host-group.json" = fleet.hostGroupConfig { inherit receipt; };
          };
        evaluator = {
          "evaluator.json" = evaluator host.lane journals.${host.lane};
        };
        worker = {
          "worker.json" = fleet.workerConfig {
            inherit receipt;
            inherit (fleet.slots.${host.slot}) claimant;
            inherit (endpoints.workers.${host.slot}) port;
            directory = "/var/lib/execution";
            signingKeyPath = "/run/hydra-fleet/signing";
            advertisedDerivationCaches.builder = staging.url;
            cacheBucket = cache.bucket;
            cacheUrl = if cache ? provider then "http://127.0.0.1:18082/cache" else null;
            inherit (cache) region;
            cacheEndpoint = cache.endpoint or null;
            compression = cache.compression or null;
          };
        };
      }
      .${host.role};
in
{
  inherit installation files validKeys;
  # Pure reference projections only, with no credentials or service state.
  # Compare a new machine against the pinned controller before provisioning.
  expected =
    {
      names,
      saved,
      live,
    }:
    lib.genAttrs names (name: files name { inherit saved live; });
  inherit (fleet) setup;
  # Validate each journal before creating anything else. Before attaching
  # B, use the same full A and group checks as the installation renderer.
  preparing =
    { live, boot }:
    let
      lanes = builtins.attrNames live.lanes;
    in
    if boot ? receipt_a then
      fleet.firstSetup {
        inherit sources live boot;
        bindings = binding;
      }
    else
      (
        lanes == [ "a" ]
        ||
          lanes == [
            "a"
            "b"
          ]
      )
      && map (lane: live.lanes.${lane}.journal.authority) lanes == boot.authorities
      && lib.unique boot.authorities == boot.authorities
      && lib.all (
        lane:
        let
          inherit (live.lanes.${lane}) journal;
        in
        journal.target == [
          "journal_${lane}"
          settings.serviceFile
        ]
        && journal.epoch == 0
      ) lanes;
  journal = lane: evaluator lane null;
}
