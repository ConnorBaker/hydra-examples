# These are logical identities in persisted histories, not machine identities.
# In particular, do not assign operation/claimant numbers by enumerating a map.
let
  # Each concurrent attempt is charged in the *originating* lane, including
  # an authorized successor on another evaluator. Reserve equal headroom.
  evaluationLimits = [
    {
      name = "cpu";
      maximum = 4;
    }
  ];
  # Iets' process pool adds volatile wallMs to each report. The pinned
  # successor checks the original JSON lines byte-for-byte. Use the
  # single-process path for these small, fixed demo sources. This disables
  # the worker recycling threshold, not a container memory limit.
  legacyEvaluationArgs = [
    "--impure"
    "--workers"
    "1"
    "--force-recurse"
    "--eval-store"
    "daemon"
  ];
in
{
  inherit legacyEvaluationArgs;
  evaluationArgs = legacyEvaluationArgs ++ [
    "--max-memory-size"
    "0"
  ];
  project = "demo";
  laneOrder = [
    "a"
    "b"
  ];
  lanes = {
    a = {
      first = 1;
      last = 1000;
      successor = "b";
      inherit evaluationLimits;
    };
    b = {
      first = 1001;
      last = 2000;
      successor = "a";
      inherit evaluationLimits;
      # Original --attach-group omitted evaluationResourceLimits. This
      # binding is read-only compatibility for a verified saved record.
      legacyEvaluationLimits = [
        {
          name = "cpu";
          maximum = 1;
        }
      ];
    };
  };
  selection = {
    name = [
      "ci"
      "job"
    ];
    output = "out";
  };
  evaluationPlacement = {
    worker = "eval";
    operation = "3";
    claimant = "4";
    demand = [
      {
        name = "cpu";
        units = 1;
      }
    ];
  };
  placementOrder = [
    "worker-a"
    "worker-b"
  ];
  slots = {
    worker-a = {
      operation = "81";
      claimant = "19";
    };
    worker-b = {
      operation = "82";
      claimant = "20";
    };
  };
}
