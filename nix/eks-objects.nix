{ image }:
let
  namespace = "hydra";
  labels.app = "hydra";
  container = name: {
    inherit name image;
    args = [ name ];
    resources.requests = {
      cpu = "100m";
      memory = "128Mi";
    };
    securityContext = {
      allowPrivilegeEscalation = false;
      readOnlyRootFilesystem = true;
      capabilities.drop = [ "ALL" ];
    };
    volumeMounts = [
      {
        name = "tmp-${name}";
        mountPath = "/tmp";
      }
    ]
    ++ (
      if name == "proxy" then
        [ ]
      else
        [
          {
            name = "db";
            mountPath = "/etc/hydra-secrets";
            readOnly = true;
          }
          {
            name = "run-${name}";
            mountPath = "/run/hydra-cloud";
          }
        ]
    );
  };
  probe.httpGet = {
    path = "/api/v1/jobsets";
    port = 8080;
  };
in
{
  apiVersion = "v1";
  kind = "List";
  items = [
    {
      apiVersion = "v1";
      kind = "Namespace";
      metadata.name = namespace;
    }
    {
      apiVersion = "apps/v1";
      kind = "Deployment";
      metadata = {
        inherit namespace;
        name = "hydra";
      };
      spec = {
        replicas = 2;
        selector.matchLabels = labels;
        strategy.rollingUpdate = {
          maxSurge = 1;
          maxUnavailable = 0;
        };
        template = {
          metadata = { inherit labels; };
          spec = {
            automountServiceAccountToken = false;
            securityContext = {
              runAsNonRoot = true;
              runAsUser = 1000;
              runAsGroup = 1000;
              fsGroup = 1000;
              seccompProfile.type = "RuntimeDefault";
            };
            topologySpreadConstraints = [
              {
                maxSkew = 1;
                topologyKey = "topology.kubernetes.io/zone";
                whenUnsatisfiable = "ScheduleAnyway";
                labelSelector.matchLabels = labels;
              }
            ];
            containers = [
              (
                (container "proxy")
                // {
                  ports = [
                    {
                      name = "http";
                      containerPort = 8080;
                    }
                  ];
                  readinessProbe = probe;
                }
              )
              (container "web")
              (container "controller")
            ];
            volumes = [
              {
                name = "db";
                secret.secretName = "hydra-db";
              }
            ]
            ++
              map
                (name: {
                  inherit name;
                  emptyDir = { };
                })
                [
                  "tmp-proxy"
                  "tmp-web"
                  "tmp-controller"
                  "run-web"
                  "run-controller"
                ];
          };
        };
      };
    }
    {
      apiVersion = "policy/v1";
      kind = "PodDisruptionBudget";
      metadata = {
        inherit namespace;
        name = "hydra";
      };
      spec = {
        minAvailable = 1;
        selector.matchLabels = labels;
      };
    }
    {
      apiVersion = "v1";
      kind = "Service";
      metadata = {
        inherit namespace;
        name = "hydra";
      };
      spec = {
        selector = labels;
        ports = [
          {
            name = "http";
            port = 8080;
            targetPort = "http";
          }
        ];
      };
    }
  ];
}
