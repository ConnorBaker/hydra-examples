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
  journals = [
    primarySlot
    recoverySlot
  ];
  profiles = spec.laneOrder or null;
in
# Inventory and setup must agree on the first writer even before binding
# endpoints. Only shared routing can add sources to the same journal pair.
assert lib.assertMsg (
  builtins.isList profiles
  && lib.all builtins.isString profiles
  && builtins.isAttrs (spec.lanes or null)
  && (if sharedEvaluation then lib.take 2 profiles else profiles) == journals
  && builtins.attrNames spec.lanes == builtins.sort builtins.lessThan profiles
) "Expected ordered lanes a, b and an exact set of source profiles";
{
  shared = sharedEvaluation;
  binding = lib.optionalAttrs sharedEvaluation { evaluationRouting = "shared-v1"; };
  slots = journals;
  primary = lane: if sharedEvaluation then primarySlot else lane;
  successors = lib.mapAttrs (_: l: if sharedEvaluation then recoverySlot else l.successor) spec.lanes;
}
