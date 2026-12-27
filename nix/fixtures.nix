# Integration scenarios. Keep the independent public expectations in
# tests/fleet/scenarios.json out of this file: they test this wiring.
{
  pkgs,
  hydra,
  nixpkgs,
  appsPkg,
  images,
  postgres ? import ../tests/fleet/postgres,
  systemd ? import ../tests/systemd-fleet,
  k3s ? import ../tests/eks/k3s-test.nix,
  loadImage ? import ../examples/eks-fleet/image.nix {
    inherit hydra pkgs;
    load = true;
  },
}:
let
  # Bind one implementation to all three drivers. Only scenario options vary.
  pinned = { inherit hydra pkgs; };
  pg = options: postgres (options // pinned);
  hosts = options: systemd (options // pinned);
  patroni = options: hosts (options // { patroni = true; });
  cluster =
    options:
    k3s (
      options
      // pinned
      // {
        inherit nixpkgs;
        inherit (appsPkg) deployEksFleet;
        eksFleetImage = if options.load or false then loadImage else images.eks-fleet-image;
        eksFleetWorkerImage = images.eks-fleet-worker-image;
      }
    );
  succession = reverse: pg { inherit reverse; };
  checkpoint = checkpointBarrier: pg { inherit checkpointBarrier; };
  parallel = parallelJournal: pg { inherit parallelJournal; };
  expansion =
    migration:
    pg {
      inherit migration;
      expansionProbe = true;
    };
in
{
  # Extra acceptance guests, separate from the registered scenarios.
  privateGuests = {
    ha-roster = patroni {
      sharedEvaluation = true;
      fullRoster = true;
    };
    eks-roster = cluster {
      sharedEvaluation = true;
      pooled = true;
    };
  };

  checks = {
    evaluator-prestart = succession "strict";
    evaluator-repair-only = succession "repair-only";
    historical-reads = pg {
      load = true;
      historicalReads = true;
    };
    parallel-unmatched = parallel "unmatched";
    parallel-conflict = parallel "conflict";
    roster-held = expansion "held";
    roster-held-zero = expansion "zero";
    roster-revisit = expansion "revisit";
    roster-revisit-zero = expansion "revisit-zero";
    roster-retry = expansion "retry";
    roster-cold = expansion "cold";
    shared-evaluation = pg { sharedEvaluation = true; };
    postgres-client = pg { clientProbe = true; };
    eks-fleet-postgres = pg { inherit (appsPkg) smoke; };
    eks-fleet-postgres-load = pg { load = true; };
    # Bounded safety, not continuous availability.
    evaluator-outage-safety = pg { outage = true; };
    claim-fence = pg { entryProbe = true; };
    fallback-race = pg { fallbackProbe = true; };
    roster-expansion = pg { expansionProbe = true; };
    reverse-succession = succession "current";
    late-evaluator = succession "late";
    reverse-capacity-control = succession "legacy";
    systemd-fleet = hosts { };
    eks-fleet-k3s = cluster { };
  };

  optIn = {
    postgres-linkage = import ../tests/fleet/postgres-linkage.nix pinned;
    evaluator-accounting = pg { accountingProbe = true; };
    evaluator-auto-settle = succession "auto-settle";
    evaluator-auto-repair = succession "auto-repair";
    evaluator-interleaved = succession "interleaved";
    evaluator-headroom-control = succession "headroom";
    evaluator-exhaustion = succession "repeat";
    checkpoint-registration = checkpoint "visit-registration";
    checkpoint-report = checkpoint "visit-report";
    checkpoint-poll-registration = checkpoint "poll-registration";
    checkpoint-poll-report = checkpoint "poll-report";
    checkpoint-poll-unavailable = checkpoint "poll-unavailable";
    parallel-transfer = parallel "match";
    parallel-mismatch = parallel "mismatch";
    roster-native-refusal = expansion "native";
    roster-before-install = expansion "before-install";
    scheduler-stop = pg { shutdownProbe = true; };
    charged-stop = pg { chargedStop = true; };

    # Opt-in guests: each variant starts a fresh installation.
    systemd-fleet-patroni = patroni { };
    systemd-fleet-patroni-shared = patroni { sharedEvaluation = true; };
    systemd-fleet-patroni-boundaries = patroni { boundaries = true; };
    systemd-fleet-peer-loss = hosts { losePeer = true; };
    systemd-fleet-capacity = hosts { capacity = true; };
    eks-fleet-k3s-shared = cluster { sharedEvaluation = true; };
    # Controls use the elastic service image with no builders; load boots eleven VMs.
    eks-fleet-k3s-controls = cluster {
      elastic = true;
      load = true;
    };
    eks-fleet-k3s-load = cluster { load = true; };
  };
}
