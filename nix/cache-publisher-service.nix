{ cacheUrl, signingKey }:
{
  lib,
  pkgs,
  utils,
  ...
}:
let
  cache = import ./cache-publisher.nix { inherit lib pkgs; };
  name = "hydra-cache-publisher";
in
{
  users.groups.${name} = { };
  users.users.${name} = {
    isSystemUser = true;
    group = name;
  };

  systemd.sockets.hydra-cache-publish = {
    listenStreams = [ cache.socket ];
    socketConfig = {
      Accept = true;
      DirectoryMode = "0700";
      SocketMode = "0600";
      RemoveOnStop = true;
    };
  };

  systemd.services."hydra-cache-publish@" = {
    requires = [ "nix-daemon.socket" ];
    after = [ "nix-daemon.socket" ];
    serviceConfig = {
      Type = "exec";
      User = name;
      Group = name;
      UMask = "0077";
      CacheDirectory = name;
      CacheDirectoryMode = "0700";
      Environment = "HOME=/var/cache/${name}";
      LoadCredential = "signing-key:${signingKey}";
      StandardInput = "socket";
      StandardOutput = "socket";
      StandardError = "journal";
      NoNewPrivileges = true;
      PrivateTmp = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      ExecStart = utils.escapeSystemdExecArgs [
        (lib.getExe cache.publisher)
        "serve"
        "--cache"
        cacheUrl
      ];
    };
  };
}
