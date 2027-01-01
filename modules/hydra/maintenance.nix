# Compare public recipe inputs, never installation records or live state.
{
  lib,
  groupedPostgres,
  recipesRevision,
}:
{
  baseline,
  proposal,
  activation ? null,
}:
let
  exact =
    checks: value:
    builtins.isAttrs value
    && builtins.attrNames value == builtins.attrNames checks
    && lib.all (key: checks.${key} value.${key}) (builtins.attrNames checks);
  matches = pattern: value: builtins.isString value && builtins.match pattern value != null;
  revision = value: matches "[0-9a-f]{40}" value && !(matches "0{40}" value);
  digest = value: matches "sha256:[0-9a-f]{64}" value && !(matches "sha256:0{64}" value);
  v1 = n: builtins.isInt n && n == 1;
  # Use mkSite's policy for both evaluated identities and retained JSON. Null
  # would select the stock sample, not a custom workload. No job is imported.
  identity = exact {
    schema = v1;
    recipesRevision = revision;
    hydraRevision = revision;
    workload =
      workload:
      builtins.isAttrs workload
      && builtins.seq (import ./policy.nix { inherit lib groupedPostgres workload; }) true;
  };
  roles =
    row:
    if row.profile == "kubernetes" then
      [
        "control"
        "worker"
      ]
      ++ lib.optional (row.provider != "aws") "cache"
    else
      [
        "control"
        "evaluator"
        "worker"
        (if row.profile == "self-managed" then "database" else "supervisor")
      ];
  valid =
    row:
    exact {
      inherit identity;
      provider = matches "aws|azure|gcp";
      profile = matches "self-managed|managed-vm|kubernetes";
      release = digest;
      lock = digest;
      roles = exact (lib.genAttrs (roles row) (_: digest));
      infrastructure = digest;
      credentialGenerations = digest;
      trustGenerations = digest;
    } row
    && row.credentialGenerations != row.trustGenerations
    && lib.allUnique (builtins.attrValues row.roles);
  # A phase-specific history is not an immutable infrastructure change.
  # Compare the independently retained history and preapproved route digest
  # to the proposed commissioning values, never to a newly observed baseline.
  phase = exact {
    history = matches "[0-9a-f]{64}";
    route = digest;
  };
  # Cross-release proposals are comparable. Commission only with the
  # matching Recipes revision, lock and Hydra pin. Not a provenance check.
  lock = builtins.readFile ../../flake.lock;
  changed = builtins.attrNames (lib.filterAttrs (key: value: value != proposal.${key}) baseline);
in
assert lib.assertMsg (valid baseline) "reviewChange: invalid baseline";
assert lib.assertMsg (valid proposal) "reviewChange: invalid proposal";
assert lib.assertMsg (
  activation == null
  || (
    exact {
      retained = phase;
      requested = phase;
    } activation
    && activation.retained == activation.requested
    && changed == [ ]
    && baseline.identity.recipesRevision == recipesRevision
    && baseline.lock == "sha256:${builtins.hashString "sha256" lock}"
    && baseline.identity.hydraRevision == (builtins.fromJSON lock).nodes.hydra.locked.rev
  )
) "reviewChange: commissioning requires this release, unchanged recipe inputs, history and route";
{
  inherit changed;
  classification = if changed == [ ] then "unchanged-recipe-inputs" else "fresh-fleet-required";
}
