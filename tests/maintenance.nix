{ lib, groupedPostgres }:
let
  recipesRevision = builtins.hashString "sha1" "recipes";
  review = import ../modules/hydra/maintenance.nix { inherit lib groupedPostgres recipesRevision; };
  compare = baseline: proposal: review { inherit baseline proposal; };
  digest = s: "sha256:${builtins.hashString "sha256" s}";
  # Synthetic site and evidence. Store paths here are metadata, not dependencies.
  store = "/nix/store/0123456789abcdfghijklmnpqrsvwxyz-";
  other = "/nix/store/1123456789abcdfghijklmnpqrsvwxyz-";
  job = label: cpu: {
    inherit label cpu;
    name = "catalog-${label}";
  };
  lockBytes = builtins.readFile ../flake.lock;
  baseline = {
    identity = {
      schema = 1;
      hydraRevision = (builtins.fromJSON lockBytes).nodes.hydra.locked.rev;
      inherit recipesRevision;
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
  retained = {
    history = builtins.hashString "sha256" "installation";
    route = digest "gateway";
  };
  commission =
    proposal: requested:
    review {
      inherit baseline proposal;
      activation = { inherit retained requested; };
    };
  # A bad binding is still bad if repeated verbatim on both sides.
  matching =
    row: phase:
    review {
      baseline = row;
      proposal = row;
      activation = {
        retained = phase;
        requested = phase;
      };
    };
  # A valid proposal can be reviewed but not commissioned as a phase
  # of the old installation, even with exactly matching history and route.
  change =
    patch:
    let
      proposal = lib.recursiveUpdate baseline patch;
    in
    !(builtins.tryEval (commission proposal retained)).success
    &&
      compare baseline proposal == {
        classification = "fresh-fleet-required";
        changed = builtins.attrNames patch;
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
assert (commission baseline retained).classification == "unchanged-recipe-inputs";
assert (matching baseline retained).classification == "unchanged-recipe-inputs";
assert lib.all (phase: !(builtins.tryEval (matching baseline phase)).success) [
  (retained // { history = retained.route; })
  (retained // { route = retained.history; })
  (removeAttrs retained [ "history" ])
  (removeAttrs retained [ "route" ])
  (retained // { extra = true; })
];
assert lib.all (requested: !(builtins.tryEval (commission baseline requested)).success) [
  (retained // { history = builtins.hashString "sha256" "other"; })
  (retained // { route = digest "foreign"; })
];
assert lib.all
  (patch: !(builtins.tryEval (matching (lib.recursiveUpdate baseline patch) retained)).success)
  [
    { lock = digest "foreign"; }
    { identity.hydraRevision = builtins.hashString "sha1" "foreign"; }
    { identity.recipesRevision = builtins.hashString "sha1" "foreign"; }
  ];
assert lib.all change [
  { identity.hydraRevision = builtins.hashString "sha1" "other"; }
  { identity.recipesRevision = builtins.hashString "sha1" "other"; }
  {
    identity.workload = {
      project = "catalog2";
      jobs.a.name = "catalog2-manual";
      jobs.b.name = "catalog2-index";
    };
  }
  { identity.workload.inputs.b = "${other}site-b.nix"; }
  { identity.workload.jobs.a = job "documentation" 2; }
  { identity.workload.jobs.a.cpu = 1; }
  { identity.workload.selection.name = [ "other" ]; }
  { identity.workload.directory = "${other}hydra-fleet-jobs"; }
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
  {
    credentialGenerations = baseline.trustGenerations;
    trustGenerations = baseline.credentialGenerations;
  }
];
assert lib.all (key: rejected (removeAttrs baseline [ key ])) (builtins.attrNames baseline);
assert rejected (baseline // { identity = removeAttrs baseline.identity [ "recipesRevision" ]; });
assert rejected (baseline // { roles = removeAttrs baseline.roles [ "worker" ]; });
assert lib.all (patch: rejected (lib.recursiveUpdate baseline patch)) [
  { identity.recipesRevision = null; }
  { identity.recipesRevision = "${baseline.identity.recipesRevision}-dirty"; }
  { identity.hydraRevision = null; }
  { identity.schema = 1.0; }
  { identity.workload = null; }
  { identity.workload.version = 1.0; }
  { identity.workload.project = "foreign"; }
  { identity.workload.jobs.a = job "Manual" 2; }
  { identity.workload.jobs.b.name = "catalog-manual"; }
  { identity.workload.jobs.b.name = "new-name"; }
  { identity.workload.jobs.extra = job "third" 2; }
  { identity.workload.inputs.a = "site-a.nix"; }
  { identity.workload.inputs.a = baseline.identity.workload.inputs.b; }
  { identity.workload.inputs.b = "${store}other.nix"; }
  { identity.workload.directory = "${store}other"; }
  { identity.workload.jobs.a = job "index" 2; }
  { identity.workload.jobs.b.cpu = 3.0; }
  { identity.workload.selection.name = [ "__functor" ]; }
  { identity.workload.selection.name = [ "release.artifact" ]; }
  { identity.workload.selection.name = lib.replicate 17 "job"; }
  { identity.workload.selection.output = "dev"; }
  { provider = "azure"; }
  { provider = "aws-other"; }
  { profile = "custom"; }
  { roles = cache; }
  { roles.worker = baseline.roles.control; }
  { release = "latest"; }
  { credentialGenerations = "sha256:${lib.concatStrings (lib.replicate 64 "0")}"; }
  { trustGenerations = true; }
  { trustGenerations = baseline.credentialGenerations; }
  { quiescent = true; }
];
true
