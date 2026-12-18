{
  hydra,
  pkgs,
  settings,
}:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  profile = import (hydra + "/examples/managed-cloud/package.nix") {
    inherit pkgs;
    inherit (settings) writer;
    executor = settings.execution;
    # The NixOS executor carries the derivation and inputs. The gateway
    # sends the paths in its profile without realizing them locally.
    retainDerivation = false;
  };
  nginxConfig = pkgs.writeText "hydra-nginx.conf" ''
    daemon off;
    pid /tmp/nginx.pid;
    error_log stderr;
    events {}
    http {
      access_log off;
      client_body_temp_path /tmp/client_body;
      proxy_temp_path /tmp/proxy;
      fastcgi_temp_path /tmp/fastcgi;
      uwsgi_temp_path /tmp/uwsgi;
      scgi_temp_path /tmp/scgi;
      server {
        listen 8080;
        location = /api/v1/ready {
          proxy_pass http://127.0.0.1:8089;
          proxy_next_upstream off;
        }
        location /api/v1/jobsets {
          proxy_pass http://127.0.0.1:8089;
          proxy_next_upstream off;
        }
        location / { return 404; }
      }
    }
  '';
  run = pkgs.writeShellScriptBin "hydra-container" ''
    set -eu
    case "$1" in
      proxy) exec ${lib.getExe pkgs.nginx} -e stderr -c ${nginxConfig} ;;
      web|controller)
        umask 077
        cp /etc/hydra-secrets/pgpass /run/hydra-cloud/pgpass
        export HOME=/tmp
        export HYDRA_WEB_STATE_DIR=/tmp/hydra-web
        web=${lib.getExe hydra.packages.${system}.hydra-web}
        if [ "$1" = web ]; then
          exec "$web" ${profile}/gateway.json 3000 8089
        fi
        exec "$web" --reconcile ${profile}/gateway.json
        ;;
      *) exit 2 ;;
    esac
  '';
  root = pkgs.buildEnv {
    name = "hydra-eks-root";
    paths = [
      hydra.packages.${system}.hydra-web
      hydra.inputs.iets.packages.${system}.default
      pkgs.nix
      pkgs.postgresql_17
      pkgs.coreutils
      (pkgs.dockerTools.fakeNss.override {
        extraPasswdLines = [ "hydra:x:1000:1000:Hydra:/tmp:/bin/sh" ];
        extraGroupLines = [ "hydra:x:1000:" ];
      })
      run
    ];
    pathsToLink = [
      "/bin"
      "/etc"
    ];
  };
in
pkgs.dockerTools.buildLayeredImage {
  name = "hydra-eks";
  tag = "example";
  contents = [ root ];
  extraCommands = ''
    mkdir -p run/current-system etc/hydra-cloud tmp
    chmod 1777 tmp
    ln -s / run/current-system/sw
    ln -s ${profile}/pg_service.conf etc/hydra-cloud/pg_service.conf
    ln -s /etc/hydra-secrets/ca.pem etc/hydra-cloud/rds-ca.pem
  '';
  config = {
    User = "1000:1000";
    Entrypoint = [ "/bin/hydra-container" ];
    Env = [ "PATH=/bin" ];
  };
}
