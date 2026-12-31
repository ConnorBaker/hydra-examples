# Compare public recipe inputs, never installation records or live state.
{ lib }:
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
  name = matches "[A-Za-z0-9+._?=-]+";
  store = matches "/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]+";
  lanes =
    check:
    exact {
      a = check;
      b = check;
    };
  # Accept the public identity and its JSON round-trip. The site factory, not
  # this comparison, is responsible for evaluating and validating the jobs.
  identity = exact {
    schema = v1;
    recipesRevision = revision;
    hydraRevision = revision;
    workload = exact {
      version = v1;
      project = name;
      selection = exact {
        name = path: builtins.isList path && path != [ ] && lib.all name path;
        output = out: out == "out";
      };
      jobs = lanes (exact {
        label = name;
        cpu = n: builtins.isInt n && n > 0;
        name = drv: name drv && !lib.hasSuffix ".drv" drv;
      });
      inputs = lanes store;
      directory = store;
    };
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
    && row.identity.workload.jobs.a.label != row.identity.workload.jobs.b.label
    && row.credentialGenerations != row.trustGenerations
    && lib.allUnique (builtins.attrValues row.roles);
  # A phase-specific history is not an immutable infrastructure change.
  # Compare the independently retained history and preapproved route digest
  # to the proposed commissioning values, never to a newly observed baseline.
  phase = exact {
    history = matches "[0-9a-f]{64}";
    route = digest;
  };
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
  )
) "reviewChange: missing or conflicting commissioning history or route";
{
  inherit changed;
  classification = if changed == [ ] then "unchanged-recipe-inputs" else "fresh-fleet-required";
}
