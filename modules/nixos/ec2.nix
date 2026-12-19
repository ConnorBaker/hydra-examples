{
  hydra,
  settings,
  name,
  node,
}:
{
  lib,
  pkgs,
  utils,
  modulesPath,
  ...
}:
let
  database = node.role == "database";
  frontend = node.role == "frontend";
  execution = node.role == "execution";
  patroni = settings.profile == "nixos-ha";
  user = if frontend then "hydra-cloud" else "root";
  appUnits =
    if frontend then
      [
        "hydra-cloud-web"
        "hydra-cloud-controller"
      ]
    else
      [
        "hydra-cloud-evaluator"
        "hydra-cloud-worker"
      ];
  directory = "/var/lib/hydra-secrets";
  signingKey = "${directory}/cache-signing-key";
  cache = import ./cache-publisher/default.nix { inherit lib pkgs; };
  worker = lib.getExe hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-realization-worker;
  bundle = import (hydra + "/examples/managed-cloud/package.nix") {
    inherit pkgs;
    inherit (settings) writer;
    executor = settings.execution;
  };
  workerConfig = pkgs.writeText "hydra-cloud-cache-worker.json" (
    builtins.toJSON (bundle.profile.worker // { nix = lib.getExe cache.managed; })
  );
  members = lib.mapAttrs (_: host: host.ip) (
    lib.filterAttrs (_: host: host.role == "database") settings.nodes
  );
in
{
  imports = [
    (modulesPath + "/virtualisation/amazon-image.nix")
  ]
  ++ lib.optional execution (
    import ./cache-publisher/service.nix {
      inherit signingKey;
      cacheUrl = "s3://${settings.cache_bucket}?region=${settings.region}";
    }
  );

  # The upstream official x86-64 ext4 AMI uses BIOS. A custom AMI must
  # match the boot profile or supply a local module for its layout.
  system.stateVersion = "26.11";
  time.timeZone = "UTC";
  virtualisation.amazon-init.enable = false;

  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
  users.users.root.openssh.authorizedKeys.keys = [ settings.ssh_public_key ];

  networking = {
    hostName = name;
    useDHCP = true;
    hosts = lib.mkIf (patroni && !database) {
      "127.0.0.1" = [ settings.writer ];
    };
    firewall.allowedTCPPorts =
      if database then
        [
          2379
          2380
          5432
          8008
        ]
      else if frontend then
        [ 8080 ]
      else
        [
          20060
          20070
        ];
  };

  environment.systemPackages = [ pkgs.curl ];
  environment.etc."hydra-cloud/rds-ca.pem" = lib.mkIf (!database) {
    source = "/run/hydra-cloud/ca.pem";
  };

  services = {
    openssh.settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
    };
    haproxy = lib.mkIf (patroni && !database) {
      enable = true;
      config = lib.mkMerge [
        ''
          defaults
            mode tcp
            timeout connect 2s
            timeout client 30s
            timeout server 30s
        ''
        (import (hydra + "/examples/nixos-ha/automatic/writer-proxy.nix") { inherit lib members; })
      ];
    };
  };

  systemd.services = lib.mkIf (!database) (
    {
      hydra-cloud-credentials = {
        requiredBy = map (name: "${name}.service") appUnits;
        before = map (name: "${name}.service") appUnits;
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          RuntimeDirectory = "hydra-cloud";
          RuntimeDirectoryMode = "0755";
        };
        script = ''
          install -m 0644 "${directory}/ca.pem" /run/hydra-cloud/ca.pem
          install -m 0600 -o ${user} "${directory}/pgpass" /run/hydra-cloud/pgpass
        '';
      };
    }
    // lib.optionalAttrs execution {
      hydra-cloud-worker = {
        requires = [ "hydra-cache-publish.socket" ];
        after = [ "hydra-cache-publish.socket" ];
        unitConfig.ConditionPathExists = signingKey;
        serviceConfig.ExecStart = lib.mkForce (
          utils.escapeSystemdExecArgs [
            worker
            workerConfig
            "${settings.execution}:20070"
          ]
        );
      };
      hydra-cloud-initialize = {
        requiredBy = [ "hydra-cloud-worker.service" ];
        before = [ "hydra-cloud-worker.service" ];
        requires = [ "hydra-cloud-credentials.service" ];
        after = [
          "hydra-cloud-credentials.service"
          "nix-daemon.socket"
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          if test ! -e /var/lib/hydra-cloud/execution; then
            hydra-realization-worker --init-managed-nix /var/lib/hydra-cloud/execution
          fi
        '';
        path = [ hydra.packages.${pkgs.stdenv.hostPlatform.system}.hydra-realization-worker ];
      };
      # A unit condition runs after its ordered dependencies. Keep the
      # upstream guard against starting with a missing execution identity.
    }
  );
}
