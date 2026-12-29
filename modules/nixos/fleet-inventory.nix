# Static application hosts, one role per machine. Names are stable private
# DNS labels, not EC2 instance IDs or versions of worker incarnations. The
# provider must resolve them and supply the real failure domain of each VM.
{
  lib,
  groupedPostgres,
  hosts,
  sharedEvaluation ? false,
  spec ? (import groupedPostgres).exampleSpec,
}:
let
  journalSlots = (import groupedPostgres).journalSlots { inherit lib spec sharedEvaluation; };
  validHost =
    name: h:
    builtins.match "[a-z][a-z0-9-]{0,61}[a-z0-9]" name != null
    && name != "localhost"
    && builtins.isString (h.az or null)
    && lib.strings.trim h.az == h.az
    && h.az != ""
    && builtins.elem (h.role or null) [
      "control"
      "evaluator"
      "worker"
    ]
    && (h ? lane) == (h.role == "evaluator")
    && (h.role != "evaluator" || builtins.elem h.lane journalSlots)
    && (h ? slot) == (h.role == "worker");
  ofRole = role: lib.filterAttrs (_: host: host.role == role) hosts;
  members = role: builtins.attrNames (ofRole role);
  spread = names: lib.length (lib.unique (map (name: hosts.${name}.az) names)) >= 2;

  # A slot identifies exactly one worker. Check the multiset before indexing:
  # listToAttrs alone would silently drop an extra worker for the same slot.
  workerSlots = map (name: hosts.${name}.slot) (members "worker");
  workerRoutes = lib.mapAttrs' (
    name: h:
    lib.nameValuePair h.slot {
      host = name;
      port = 20070;
    }
  ) (ofRole "worker");

  # Host.lane identifies a journal slot, not a jobset. Keep all of its listeners,
  # ordered by name. A new pair adds no journal, grant or successor identity.
  evaluatorPools = builtins.groupBy (name: hosts.${name}.lane) (members "evaluator");
  replicas = lib.length (evaluatorPools.${builtins.head journalSlots} or [ ]);
  replicatedEvaluators = replicas > 1;
  poolPorts = {
    a = 20060;
    b = 20061;
  };
  validPool =
    lane:
    let
      names = evaluatorPools.${lane};
      # Spread the corresponding replica of the *other journal*, not
      # the successor of any particular jobset.
      peer =
        if sharedEvaluation then
          builtins.head (lib.remove lane journalSlots)
        else
          spec.lanes.${lane}.successor;
      peers = evaluatorPools.${peer};
    in
    lib.length names == replicas
    && (!replicatedEvaluators || spread names)
    && lib.all lib.id (lib.zipListsWith (x: y: hosts.${x}.az != hosts.${y}.az) names peers);
  endpoints = {
    planner = {
      host = "localhost";
      port = 50080;
    };
    evaluators = lib.mapAttrs (
      lane: names:
      if replicatedEvaluators then
        {
          host = "127.0.0.1";
          port = poolPorts.${lane};
        }
      else
        {
          # Preserve existing single-listener receipt bindings, including B.
          host = builtins.head names;
          port = 20060;
        }
    ) evaluatorPools;
    workers = workerRoutes;
  };
in
assert lib.assertMsg (lib.all (name: validHost name hosts.${name}) (
  builtins.attrNames hosts
)) "Invalid application host, role, lane, slot or failure domain";
assert lib.assertMsg (
  journalSlots != [ ]
  && builtins.attrNames evaluatorPools == builtins.sort builtins.lessThan journalSlots
  && (
    !replicatedEvaluators
    || (builtins.attrNames evaluatorPools == builtins.attrNames poolPorts && replicas <= 4)
  )
  && lib.all validPool journalSlots
) "Expected balanced evaluator pools, spread per journal and across successor pairs";
assert lib.assertMsg (
  builtins.sort builtins.lessThan workerSlots == builtins.sort builtins.lessThan spec.placementOrder
) "Expected one host per realization slot";
assert lib.assertMsg (
  spread (members "control") && spread (members "worker")
) "Control and worker capacity must each span failure domains";
{
  inherit hosts evaluatorPools replicatedEvaluators;
  # A worker uses the same loopback URL before and after a control failure.
  # The HTTP health check is for routing only; Nix must verify signatures.
  staging = {
    hosts = members "control";
    port = 8081;
    url = "http://127.0.0.1:18081";
  };
  inherit endpoints;
  # Reuse this same JSON-safe specification for the operator renderer and
  # the local, offline boot verifier. Never put credentials in these settings.
  settings = lib.optionalAttrs sharedEvaluation { inherit sharedEvaluation; } // {
    inherit spec endpoints;
    elastic = false;
    scalerElection = true;
    serviceFile = "/run/hydra-fleet/pg.conf";
  };
}
