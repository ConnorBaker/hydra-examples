# Opt-in overlay on the standard renderer, not a second set of Pod specs.
# Supply only the service bundles (foundation, evaluators, control plane).
{
  lib,
  settings,
  budget ? lib.importJSON ./control-capacity.json,
}:
let
  controls = settings.control_cpu_targets or null;
  growth = settings.listener_cpu_targets or null;
  grow = growth != null;
  targets = controls // lib.optionalAttrs grow growth;
  ceilings = budget.maxReplicas // lib.optionalAttrs grow budget.listenerMax;
  groups = settings.service_groups;
  roles = [
    "coordinator"
    "gateway"
    "highs"
  ];
  listeners = [
    "eval-a"
    "eval-b"
  ];
  fixed = [
    "scaler"
    "staging-cache"
  ];
  managed = {
    "hydra.io/control-scaling" = "cpu-v1";
  };
  hpa =
    dep:
    let
      inherit (dep.metadata) name namespace;
      listener = builtins.elem name listeners;
    in
    {
      apiVersion = "autoscaling/v2";
      kind = "HorizontalPodAutoscaler";
      metadata = {
        inherit name namespace;
        labels = managed;
      };
      spec = {
        scaleTargetRef = {
          inherit (dep) apiVersion kind;
          inherit name;
        };
        minReplicas = 2;
        maxReplicas = ceilings.${name};
        # Utilization is relative to summed container CPU requests. In
        # particular, the coordinator is ONE complete four-client group.
        metrics = [
          {
            type = "Resource";
            resource = {
              name = "cpu";
              target = {
                type = "Utilization";
                averageUtilization = targets.${name};
              };
            };
          }
        ];
        behavior = {
          scaleUp = {
            stabilizationWindowSeconds = 0;
            policies = [
              {
                type = "Pods";
                value = 1;
                periodSeconds = 60;
              }
            ];
          };
          # A listener may own an outstanding Begin even with near-zero CPU.
          # Kubernetes does not use the eviction API when reducing replicas.
          scaleDown =
            if listener then
              { selectPolicy = "Disabled"; }
            else
              {
                stabilizationWindowSeconds = 600;
                policies = [
                  {
                    type = "Pods";
                    value = 1;
                    periodSeconds = 120;
                  }
                ];
              };
        };
      };
    };
  overlay =
    o:
    if o.kind != "Deployment" then
      [ o ]
    else
      let
        inherit (o.metadata) name;
        pod = o.spec.template.spec;
        affinity = pod.affinity or { };
        nodes = affinity.nodeAffinity or { };
        scaled = builtins.hasAttr name ceilings;
        listener = builtins.elem name listeners;
        placement = {
          # Do not count scale-from-zero builder nodes, including during
          # service AZ loss. Keep both evaluators' existing soft preferences.
          affinity = affinity // {
            nodeAffinity = nodes // {
              requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms = [
                {
                  matchExpressions = [
                    {
                      key = if settings.native or false then "hydra.io/service" else "eks.amazonaws.com/nodegroup";
                      operator = "In";
                      values = builtins.attrNames groups;
                    }
                  ];
                }
              ];
            };
          };
          # Count only eligible domains. An empty AZ or one excluded by a
          # NoSchedule taint must not cap the survivor at a single replica.
          topologySpreadConstraints = [
            {
              labelSelector = o.spec.selector;
              topologyKey = "topology.kubernetes.io/zone";
              maxSkew = 1;
              whenUnsatisfiable = "DoNotSchedule";
              nodeAffinityPolicy = "Honor";
              nodeTaintsPolicy = "Honor";
            }
          ];
        };
        dep = o // {
          metadata = o.metadata // {
            labels = (o.metadata.labels or { }) // managed;
          };
          # First creation seeds the floor separately. Subsequent applies
          # must never write /scale or acquire ownership of spec.replicas.
          spec =
            removeAttrs o.spec (lib.optional scaled "replicas")
            // {
              template =
                o.spec.template
                // {
                  spec = pod // placement;
                }
                // lib.optionalAttrs listener {
                  metadata = o.spec.template.metadata // {
                    annotations = (o.spec.template.metadata.annotations or { }) // {
                      "cluster-autoscaler.kubernetes.io/safe-to-evict" = "false";
                    };
                  };
                };
            }
            // lib.optionalAttrs scaled { minReadySeconds = 15; }
            // lib.optionalAttrs (listener && !scaled) { replicas = 2; };
        };
        # Each listener can also own an active producer. Refuse *all*
        # voluntary evictions; the installer never rolls this template.
        protect = {
          apiVersion = "policy/v1";
          kind = "PodDisruptionBudget";
          inherit (dep) metadata;
          spec = {
            maxUnavailable = 0;
            inherit (dep.spec) selector;
          };
        };
      in
      assert lib.assertMsg (
        !(grow && name == "staging-cache")
      ) "Growing evaluators requires external staging";
      assert lib.assertMsg (listener || scaled || builtins.elem name fixed) "Not a service: ${name}";
      assert !(nodes ? requiredDuringSchedulingIgnoredDuringExecution);
      assert
        if listener then
          o.spec.strategy.type == "Recreate" && o.spec.replicas == 1
        else
          o.spec.strategy.type == "RollingUpdate" && o.spec.replicas == 2;
      [ dep ] ++ lib.optional scaled (hpa dep) ++ lib.optional listener protect;
in
bundle:
assert !grow || controls != null;
if controls == null then
  bundle
else
  assert builtins.attrNames controls == roles && builtins.attrNames budget.maxReplicas == roles;
  assert
    !grow
    || (builtins.attrNames growth == listeners && builtins.attrNames budget.listenerMax == listeners);
  assert lib.all (v: builtins.isInt v && v >= 40 && v <= 90) (builtins.attrValues targets);
  assert builtins.length (builtins.attrNames groups) == 2;
  assert builtins.length (lib.unique (builtins.attrValues groups)) == 2;
  bundle // { items = lib.concatMap overlay bundle.items; }
