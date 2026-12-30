# Native restartable init container (Kubernetes 1.33+). Only this container
# gets the Azure token. GKE uses its per-Pod Workload Identity metadata server.
# No signing key, registry credentials, shared disk or Service for this adapter.
{
  lib,
  cache,
  image,
  reader,
}:
let
  azure = cache.provider == "azure";
  identity = if reader then cache.reader else cache.writer;
  directory = "/var/run/hydra-identity";
  token = "azure-identity";
  probe = {
    exec.command = [
      "/bin/bash"
      "-ec"
      ''[[ "$(/bin/curl --max-time 4 -fsS http://127.0.0.1:18082/cache/nix-cache-info)" == "StoreDir: /nix/store" ]]''
    ];
    timeoutSeconds = 5;
    periodSeconds = 5;
  };
in
assert builtins.match "[a-z0-9.-]+(:[0-9]+)?/[a-z0-9._/-]+@sha256:[a-f0-9]{64}" image != null;
{
  volumes = lib.optional azure {
    name = token;
    projected.sources = [
      {
        serviceAccountToken = {
          audience = "api://AzureADTokenExchange";
          path = "token";
          expirationSeconds = 3600;
        };
      }
    ];
  };
  initContainers = [
    (
      {
        name = "object-cache";
        inherit image;
        command = [ "/bin/native-cache" ];
        args = import ../hydra/cache-gateway.nix {
          inherit lib cache reader;
          pod = true;
        };
        restartPolicy = "Always";
        startupProbe = probe // {
          failureThreshold = 36;
        };
        readinessProbe = probe;
        resources.requests = {
          cpu = "100m";
          memory = "256Mi";
        };
        securityContext = {
          runAsNonRoot = true;
          runAsUser = 1000;
          runAsGroup = 1000;
          allowPrivilegeEscalation = false;
          readOnlyRootFilesystem = true;
          capabilities.drop = [ "ALL" ];
          seccompProfile.type = "RuntimeDefault";
        };
      }
      // lib.optionalAttrs azure {
        env = lib.mapAttrsToList (name: value: { inherit name value; }) {
          AZURE_CLIENT_ID = identity;
          AZURE_TENANT_ID = cache.tenant;
          AZURE_FEDERATED_TOKEN_FILE = "${directory}/token";
          AZURE_TOKEN_CREDENTIALS = "WorkloadIdentityCredential";
        };
        volumeMounts = [
          {
            name = token;
            mountPath = directory;
            readOnly = true;
          }
        ];
      }
    )
  ];
}
