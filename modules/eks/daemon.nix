# Staging and evaluation share the node's Nix daemon. Builders do not.
let
  host = name: path: mountPath: readOnly: {
    volume = {
      inherit name;
      hostPath = {
        inherit path;
        type = "DirectoryOrCreate";
      };
    };
    mount = { inherit name mountPath readOnly; };
  };
  socket = "/nix/var/nix/daemon-socket";
  roots = "/var/lib/hydra-nix";
  bindings = [
    (host "nix-store" "/nix/store" "/host/nix/store" true)
    (host "nix-socket" socket socket true)
    (host "nix-roots" roots roots false)
  ];
in
{
  volumes = map (b: b.volume) bindings;
  mounts = map (b: b.mount) bindings;
}
