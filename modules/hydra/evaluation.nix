# Keep the physical evaluator identities independent of the list of sources.
# The a/b names are existing service, PostgreSQL and credential slots. Only
# the paired compatibility layout derives any journal from a jobset name.
{
  lib,
  spec,
  sharedEvaluation,
}:
assert builtins.isBool sharedEvaluation;
let
  primarySlot = "a";
  recoverySlot = "b";
in
{
  shared = sharedEvaluation;
  binding = lib.optionalAttrs sharedEvaluation { evaluationRouting = "shared-v1"; };
  slots =
    if sharedEvaluation then
      [
        primarySlot
        recoverySlot
      ]
    else
      spec.laneOrder;
  primary = lane: if sharedEvaluation then primarySlot else lane;
  successors = lib.mapAttrs (_: l: if sharedEvaluation then recoverySlot else l.successor) spec.lanes;
}
