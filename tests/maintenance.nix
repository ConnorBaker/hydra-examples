{ lib }:
let
  review = import ../modules/hydra/maintenance.nix { inherit lib; };
  compare = baseline: proposal: review { inherit baseline proposal; };
  digest = s: "sha256:${builtins.hashString "sha256" s}";
  # Synthetic site and evidence. Store paths here are metadata, not dependencies.
  store = "/nix/store/0123456789abcdfghijklmnpqrsvwxyz-";
  job = label: cpu: {
    inherit label cpu;
    name = "catalog-${label}";
  };
  lockBytes = builtins.readFile ../flake.lock;
  baseline = {
    identity = {
      schema = 1;
      hydraRevision = (builtins.fromJSON lockBytes).nodes.hydra.locked.rev;
      recipesRevision = builtins.hashString "sha1" "recipes";
      workload = {
        version = 1;
        project = "catalog";
        selection.name = [
          "release"
          "artifact"
        ];
        selection.output = "out";
        jobs.a = job "manual" 2;
        jobs.b = job "index" 3;
        inputs.a = "${store}site-a.nix";
        inputs.b = "${store}site-b.nix";
        directory = "${store}hydra-fleet-jobs";
      };
    };
    provider = "aws";
    profile = "kubernetes";
    lock = digest lockBytes;
    release = digest "manifest";
    roles.control = digest "controller";
    roles.worker = digest "builder";
    infrastructure = digest "infrastructure";
    credentialGenerations = digest "credentials";
    trustGenerations = digest "trust";
  };
  unchanged =
    provider: profile: extra:
    let
      row = baseline // {
        inherit provider profile;
        roles = baseline.roles // extra;
      };
    in
    compare (builtins.fromJSON (builtins.toJSON row)) row == {
      classification = "unchanged-recipe-inputs";
      changed = [ ];
    };
  change =
    patch:
    compare baseline (lib.recursiveUpdate baseline patch) == {
      classification = "fresh-fleet-required";
      changed = builtins.attrNames patch;
    };
  retained = {
    history = builtins.hashString "sha256" "installation";
    route = digest "gateway";
  };
  commission =
    requested:
    review {
      inherit baseline;
      proposal = baseline;
      activation = { inherit retained requested; };
    };
  rejected =
    row:
    !(builtins.tryEval (compare baseline row)).success
    && !(builtins.tryEval (compare row baseline)).success;
  cache = {
    cache = digest "adapter";
  };
  ha = {
    evaluator = digest "listener";
    database = digest "db";
  };
  managed = {
    evaluator = digest "listener";
    supervisor = digest "capacity";
  };
in
assert lib.all
  (
    p:
    unchanged p "self-managed" ha
    && unchanged p "managed-vm" managed
    && unchanged p "kubernetes" (lib.optionalAttrs (p != "aws") cache)
  )
  [
    "aws"
    "azure"
    "gcp"
  ];
assert (commission retained).classification == "unchanged-recipe-inputs";
assert lib.all (requested: !(builtins.tryEval (commission requested)).success) [
  (retained // { history = builtins.hashString "sha256" "other"; })
  (retained // { route = digest "foreign"; })
  (removeAttrs retained [ "history" ])
];
assert lib.all change [
  { identity.hydraRevision = builtins.hashString "sha1" "other"; }
  { identity.recipesRevision = builtins.hashString "sha1" "other"; }
  { identity.workload.project = "catalog2"; }
  { identity.workload.inputs.b = "${store}other.nix"; }
  { identity.workload.jobs.a.label = "documentation"; }
  { identity.workload.jobs.a.cpu = 1; }
  { identity.workload.jobs.b.name = "new-name"; }
  { identity.workload.selection.name = [ "other" ]; }
  { identity.workload.directory = "${store}other"; }
  { roles.control = digest "other"; }
  {
    roles.control = baseline.roles.worker;
    roles.worker = baseline.roles.control;
  }
  {
    provider = "azure";
    roles = cache;
  }
  {
    profile = "self-managed";
    roles = ha;
  }
  { lock = digest "other"; }
  { release = digest "other"; }
  { infrastructure = digest "other"; }
  { credentialGenerations = digest "other"; }
  { trustGenerations = digest "other"; }
];
assert lib.all (key: rejected (removeAttrs baseline [ key ])) (builtins.attrNames baseline);
assert rejected (baseline // { identity = removeAttrs baseline.identity [ "recipesRevision" ]; });
assert rejected (baseline // { roles = removeAttrs baseline.roles [ "worker" ]; });
assert lib.all (patch: rejected (lib.recursiveUpdate baseline patch)) [
  { identity.recipesRevision = null; }
  { identity.recipesRevision = "${baseline.identity.recipesRevision}-dirty"; }
  { identity.workload = null; }
  { identity.workload.jobs.extra = job "third" 2; }
  { identity.workload.inputs.a = "site-a.nix"; }
  { identity.workload.jobs.a.label = "index"; }
  { identity.workload.jobs.b.cpu = 3.0; }
  { identity.workload.selection.output = "dev"; }
  { provider = "azure"; }
  { provider = "aws-other"; }
  { profile = "custom"; }
  { roles = cache; }
  { roles.worker = baseline.roles.control; }
  { release = "latest"; }
  { trustGenerations = true; }
  { trustGenerations = baseline.credentialGenerations; }
  { quiescent = true; }
];
true
