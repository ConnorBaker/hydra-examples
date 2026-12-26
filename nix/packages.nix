{
  pkgs,
  hydra,
  system,
  config,
  appsPkg,
  nixpkgs,
  fixtures,
}:
let
  inherit (fixtures)
    previousTransfer
    checkpoint
    checkpointPoll
    placement
    expansion
    ;
in
{
  postgres-linkage = import ../tests/fleet/postgres-linkage.nix { inherit hydra pkgs; };
  # Within-v1 recovery and the two v2 refusal checks are all
  # successful builds. A different refusal is not compatibility.
  evaluator-upgrade = previousTransfer true false;
  evaluator-transition = previousTransfer false true;
  evaluator-transition-legacy = previousTransfer true true;
  evaluator-accounting = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    accountingProbe = true;
  };
  # Keep transient roster refusals visible even if the next
  # cycle delivers the exact ordinary request without repair.
  evaluator-prestart = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "strict";
  };
  evaluator-repair-only = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "repair-only";
  };
  # Compare explicit settlement with the published opt-in,
  # from the outset or after the original delivery.
  evaluator-auto-settle = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "auto-settle";
  };
  evaluator-auto-repair = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "auto-repair";
  };
  evaluator-interleaved = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "interleaved";
  };
  evaluator-headroom-control = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "headroom";
  };
  evaluator-exhaustion = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    reverse = "repeat";
  };
  checkpoint-registration = checkpoint "visit-registration";
  checkpoint-report = checkpoint "visit-report";
  checkpoint-poll-registration = checkpointPoll "registration";
  checkpoint-poll-report = checkpointPoll "report";
  checkpoint-poll-unavailable = checkpointPoll "unavailable";
  historical-reads = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    load = true;
    historicalReads = true;
  };
  parallel-transfer = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    parallelJournal = "match";
  };
  parallel-mismatch = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    parallelJournal = "mismatch";
  };
  parallel-unmatched = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    parallelJournal = "unmatched";
  };
  parallel-conflict = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    parallelJournal = "conflict";
  };
  roster-native-refusal = expansion "native";
  roster-held = expansion "held";
  roster-held-zero = expansion "zero";
  roster-revisit = expansion "revisit";
  roster-revisit-zero = expansion "revisit-zero";
  roster-retry = expansion "retry";
  roster-cold = expansion "cold";
  roster-before-install = expansion "before-install";
  scheduler-profile-1 = placement {
    slots = 1;
    demand = 1;
  };
  scheduler-profile-pilot = placement {
    slots = 2;
    runs = 1;
  };
  scheduler-profile-2 = placement { slots = 2; };
  scheduler-profile-4 = placement { slots = 4; };
  scheduler-profile-8 = placement { slots = 8; };
  scheduler-profile-16 = placement { slots = 16; };
  scheduler-profile-32 = placement { slots = 32; };
  scheduler-profile-demand = placement {
    slots = 8;
    demand = 4;
  };
  scheduler-profile-held = placement {
    slots = 8;
    held = 2;
  };
  scheduler-profile-busy = placement {
    slots = 8;
    held = 2;
    occupied = 2;
  };
  scheduler-profile-one-lane = placement {
    slots = 8;
    lanes = 1;
  };
  scheduler-profile-native = placement {
    slots = 8;
    native = 1;
  };
  scheduler-profile-pair = placement {
    slots = 8;
    controllers = 2;
    native = 1;
  };
  scheduler-profile-recovery = placement {
    slots = 8;
    controllers = 2;
    native = 1;
    recovery = 1;
    runs = 6;
  };
  scheduler-profile-cli =
    (import ../tests/fleet/scheduler-timing.nix { inherit hydra pkgs; }).typecheck;
  scheduler-stop = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    shutdownProbe = true;
  };
  charged-stop = import ../examples/eks-fleet/test.nix {
    inherit hydra pkgs;
    chargedStop = true;
  };
  # Twelve VMs; real application work during writer promotion.
  systemd-fleet-patroni = import ../tests/systemd-fleet {
    inherit hydra pkgs;
    patroni = true;
  };
  # Independent install: move the crashes to delivery, placement,
  # publication backpressure and a nonterminal evaluator report.
  systemd-fleet-patroni-boundaries = import ../tests/systemd-fleet {
    inherit hydra pkgs;
    patroni = true;
    boundaries = true;
  };
  # Repeat the full systemd drill losing the other controller.
  systemd-fleet-peer-loss = import ../tests/systemd-fleet {
    inherit hydra pkgs;
    losePeer = true;
  };
  systemd-fleet-capacity = import ../tests/systemd-fleet {
    inherit hydra pkgs;
    capacity = true;
  };
  # Two live K3s service nodes plus PostgreSQL. No builders.
  eks-fleet-k3s-controls = import ../examples/eks-fleet/k3s-test.nix {
    inherit hydra nixpkgs pkgs;
    inherit (appsPkg) deployEksFleet;
    elastic = true;
    load = true;
    eksFleetImage = import ../examples/eks-fleet/image.nix {
      inherit hydra pkgs;
      load = true;
    };
    eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
  };
  # Eleven VMs; opt-in rather than part of every flake check.
  eks-fleet-k3s-load = import ../examples/eks-fleet/k3s-test.nix {
    inherit hydra nixpkgs pkgs;
    inherit (appsPkg) deployEksFleet;
    load = true;
    eksFleetImage = import ../examples/eks-fleet/image.nix {
      inherit hydra pkgs;
      load = true;
    };
    eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
  };
  eks-fleet-image = import ../examples/eks-fleet/image.nix { inherit hydra pkgs; };
  eks-fleet-worker-image = hydra.packages.${system}.hydra-managed-warm-worker-postgres-pod-image;
}
