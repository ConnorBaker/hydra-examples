{
  hydra,
  pkgs,
  load ? false,
}:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  packages = hydra.packages.${system};
  # On an older coordinator the same unflagged argv can fence a live
  # worker. Dispatch only through this new executable in the target Pod;
  # a version read in a different exec would leave a race across rollout.
  replan =
    action:
    pkgs.writeShellScriptBin "hydra-replan-${action}-v2" ''
      exec ${lib.getExe packages.hydra-scheduler-postgres} replan-${action}-managed-warm-group "$@"
    '';
  programs = [
    (replan "unused")
    (replan "lost")
    (replan "quiesced")
    packages.hydra-scheduler-postgres
    packages.hydra-scheduler-highs
    packages.hydra-evaluator-worker
    packages.hydra-evaluation-reconciler-postgres
    packages.hydra-managed-warm-setup-postgres
    packages.hydra-managed-warm-scaler-postgres
    packages.hydra-managed-warm-issuer-postgres
    hydra.inputs.iets.packages.${system}.default
    packages.hydra-lean-runtime.components.hydra-web-gateway
    pkgs.nix
    pkgs.nginx
    pkgs.postgresql
    pkgs.kubectl
    pkgs.grpc-health-probe
    pkgs.bash
    pkgs.coreutils
    pkgs.curl
    pkgs.gzip
    pkgs.jq
    pkgs.socat
  ];
  job = import ../../modules/hydra/demo-job.nix { inherit pkgs; };
  jobs = [
    "a"
    "b"
  ]
  ++ lib.optionals load (map (i: "load-${toString i}") (lib.range 0 10));
  sources = pkgs.linkFarm "hydra-fleet-jobs" (
    builtins.listToAttrs (map (lane: lib.nameValuePair "${lane}.nix" (job lane)) jobs)
  );
  stagingNginx = pkgs.writeText "hydra-staging-nginx.conf" ''
    daemon off;
    master_process off;
    user root root;
    pid /tmp/nginx.pid;
    error_log stderr;
    events {}
    http {
      access_log off;
      client_body_temp_path /tmp/nginx-body;
      proxy_temp_path /tmp/nginx-proxy;
      fastcgi_temp_path /tmp/nginx-fastcgi;
      uwsgi_temp_path /tmp/nginx-uwsgi;
      scgi_temp_path /tmp/nginx-scgi;
      server {
        listen 8081;
        root /tmp/staging-cache;
        location / {
          try_files $uri =404;
        }
      }
    }
  '';
  run = pkgs.writeShellScriptBin "hydra-fleet" (
    ''
      readonly SOURCES_DIR=${lib.escapeShellArg "${sources}"}
      readonly BASH_IN=${lib.escapeShellArg (builtins.unsafeDiscardStringContext (toString pkgs.bash))}
      readonly COREUTILS_IN=${lib.escapeShellArg (builtins.unsafeDiscardStringContext (toString pkgs.coreutils))}
      readonly -a JOBS=(${lib.escapeShellArgs jobs})
      readonly EVALUATION_ARGS=${lib.escapeShellArg (builtins.toJSON (import ../../modules/hydra/demo.nix).evaluationArgs)}
      readonly ROSTER_PLAN=${lib.escapeShellArg (builtins.toJSON (lib.importJSON ../../modules/hydra/roster-plan.json))}
      readonly STAGING_NGINX=${lib.escapeShellArg "${stagingNginx}"}
      readonly FLEET_OBJECT=${./fleet-object.jq}
      readonly OBSERVE=${lib.escapeShellArg "${../../modules/hydra/observe.sh}"}
    ''
    + builtins.readFile ./entrypoint.sh
  );
  root = pkgs.buildEnv {
    name = "hydra-fleet-root";
    paths = programs ++ [
      run
      (pkgs.dockerTools.fakeNss.override {
        extraPasswdLines = [ "hydra:x:1000:1000:Hydra:/tmp:/bin/sh" ];
        extraGroupLines = [
          "hydra:x:1000:"
          "nogroup:x:65534:"
        ];
      })
      pkgs.dockerTools.caCertificates
    ];
    pathsToLink = [
      "/bin"
      "/etc"
    ];
  };
in
pkgs.dockerTools.buildLayeredImage {
  name = "hydra-eks-fleet";
  tag = "example";
  contents = [ root ];
  config = {
    Entrypoint = [ "/bin/hydra-fleet" ];
    Env = [
      "PATH=/bin"
      "HOME=/tmp"
      "NIX_CONFIG=experimental-features = nix-command flakes"
      "SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt"
      "NIX_SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt"
      "AWS_CA_BUNDLE=/etc/ssl/certs/ca-bundle.crt"
      "IETS_NIX_FALLBACK=never"
    ];
  };
}
