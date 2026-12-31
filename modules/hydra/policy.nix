# Site policy is a projection of Hydra's public two-lane model. Physical
# journals, operation identities and run allocations are not user labels.
{
  lib,
  groupedPostgres,
  workload ? null,
}:
let
  base = (import groupedPostgres).exampleSpec;
  exact = names: value: builtins.isAttrs value && builtins.attrNames value == names;
  matches = re: s: builtins.isString s && builtins.match re s != null;
  slug = matches "[a-z]([a-z0-9-]{0,61}[a-z0-9])?";
  path = file: matches "/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-${file}";
  valid =
    lane:
    let
      job = workload.jobs.${lane};
    in
    exact [ "cpu" "label" "name" ] job
    && slug job.label
    && job.name == "${workload.project}-${job.label}"
    && lib.types.ints.positive.check job.cpu
    && path "site-${lane}[.]nix" workload.inputs.${lane};
  inherit (workload) selection;
  # The upstream staging command always selects ci.job. Use the native
  # Iets projection to publish *that very derivation* at the requested path.
  attr = lib.concatMapStringsSep "." builtins.toJSON selection.name;
in
if workload == null then
  base
else
  assert lib.assertMsg (
    exact [ "directory" "inputs" "jobs" "project" "selection" "version" ] workload
    && builtins.isInt workload.version
    && workload.version == 1
    && slug workload.project
    && exact [ "name" "output" ] selection
    && selection.output == "out"
    && builtins.isList selection.name
    && selection.name != [ ]
    && builtins.length selection.name <= 16
    && !(builtins.elem "__functor" selection.name)
    && lib.all (matches "[a-zA-Z_][a-zA-Z0-9_-]{0,62}") selection.name
    && path "hydra-fleet-jobs" workload.directory
    && exact base.laneOrder workload.inputs
    && exact base.laneOrder workload.jobs
    && lib.all valid base.laneOrder
    && workload.jobs.a.label != workload.jobs.b.label
  ) "Invalid site workload, lane binding, evaluation limit or selection";
  base
  // {
    inherit (workload) project selection;
    evaluationArgs = base.evaluationArgs ++ [
      "--select"
      "jobs: { ${attr} = jobs.ci.job; }"
    ];
    lanes = lib.mapAttrs (
      lane: config:
      config
      // {
        evaluationLimits = [
          {
            name = "cpu";
            maximum = workload.jobs.${lane}.cpu;
          }
        ];
      }
    ) base.lanes;
  }
