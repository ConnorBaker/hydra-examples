# Staging and evaluation share the node's Nix daemon. Builders do not.
{
  volumes = [
    {
      name = "nix-store";
      hostPath = {
        path = "/nix/store";
        type = "DirectoryOrCreate";
      };
    }
    {
      name = "nix-socket";
      hostPath = {
        path = "/nix/var/nix/daemon-socket";
        type = "DirectoryOrCreate";
      };
    }
    {
      name = "nix-roots";
      hostPath = {
        path = "/var/lib/hydra-nix";
        type = "DirectoryOrCreate";
      };
    }
  ];
  mounts = [
    {
      name = "nix-store";
      mountPath = "/host/nix/store";
      readOnly = true;
    }
    {
      name = "nix-socket";
      mountPath = "/nix/var/nix/daemon-socket";
      readOnly = true;
    }
    {
      name = "nix-roots";
      mountPath = "/var/lib/hydra-nix";
      readOnly = false;
    }
  ];
}
