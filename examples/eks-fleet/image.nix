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
  run = pkgs.writeShellScriptBin "hydra-fleet" ''
    set -euo pipefail
    store="daemon?real=/host/nix/store"
    sources_dir="${sources}"
    bash_in="${builtins.unsafeDiscardStringContext (toString pkgs.bash)}"
    coreutils_in="${builtins.unsafeDiscardStringContext (toString pkgs.coreutils)}"

    prepare_store() {
      local deadline=$((SECONDS + 600))
      while [[ ! -S /nix/var/nix/daemon-socket/socket ]]; do
        (( SECONDS < deadline )) || { echo "Host Nix daemon socket did not appear." >&2; exit 1; }
        sleep 2
      done
      if [[ -n "$(nix-store --store "$store" --check-validity --print-invalid "$bash_in" "$coreutils_in")" ]]; then
        nix copy --from https://cache.nixos.org --to "$store" "$bash_in" "$coreutils_in" >&2
      fi
      for lane in ${lib.concatStringsSep " " jobs}; do
        nix-instantiate --store "$store" --impure \
          --add-root "/var/lib/hydra-nix/hydra-$lane.drv" \
          "$sources_dir/$lane.nix" -A ci.job
      done
    }

    case "''${1:-}" in
      sources-v2)
        jq -n --arg dir "$sources_dir" --argjson opts '${builtins.toJSON (import ../../modules/hydra/demo.nix).evaluationArgs}' '
          {registration: "registration-v2", sources: {
            a: { source: ($dir + "/a.nix"), evaluationArgs: $opts },
            b: { source: ($dir + "/b.nix"), evaluationArgs: $opts }
          }}'
        ;;
      prepare-store)
        prepare_store >/dev/null
        ;;
      staging-cache)
        key="''${HYDRA_STAGING_SIGNING_KEY:-/run/hydra-staging/signing-key}"
        [[ -r "$key" ]] || { echo "Missing staging signing key at $key" >&2; exit 1; }
        cache_dir=/tmp/staging-cache
        mkdir -p "$cache_dir"
        mapfile -t drvs < <(prepare_store)
        target="file://$cache_dir?secret-key=$key&compression=none"
        nix copy --derivation --from "$store" --to "$target" "''${drvs[@]}"
        nix copy --from "$store" --to "$target" "$bash_in" "$coreutils_in"
        exec nginx -e stderr -c ${stagingNginx}
        ;;
      evaluator)
        exec hydra-evaluator-worker --serve-postgres "''${HYDRA_EVALUATOR_CONFIG:-/run/hydra/evaluator/evaluator.json}" 0.0.0.0:20060
        ;;
      observe-fleet)
        shift
        exec /bin/bash ${../../modules/hydra/observe.sh} "$@"
        ;;
      bootstrap-fleet|bootstrap-fleet-shared-v1)
        # Validate the complete request before provisioning either journal.
        # Only an absent routing field denotes the original paired mode.
        request=$(jq -ces --arg command "$1" '
          if length != 1 or (.[0] | type) != "object" then error("Expected one bootstrap request") else .[0] end |
          if has("evaluationRouting") then
            if .evaluationRouting != "shared-v1" then error("Invalid evaluation routing")
            elif [.setup_a.host, .setup_a.port] != [.setup_b.host, .setup_b.port]
            then error("Shared evaluation requires one primary endpoint") else . end
          elif $command == "bootstrap-fleet-shared-v1" then error("Missing shared evaluation routing")
          else . end')
        work=/tmp/bootstrap
        mkdir -p "$work"
        printf '%s\n' "$request" > "$work/input.json"
        jq '.eval_a' "$work/input.json" > "$work/eval-a.json"
        jq '.eval_b' "$work/input.json" > "$work/eval-b.json"
        auth_a=$(hydra-evaluator-worker --provision-journal "$work/eval-a.json")
        auth_b=$(hydra-evaluator-worker --provision-journal "$work/eval-b.json")
        jq --arg a "$auth_a" '.setup_a | .rule.authority = $a' "$work/input.json" > "$work/setup-a.json"
        receipt_a=$(hydra-managed-warm-setup-postgres "$work/setup-a.json")
        printf '%s\n' "$receipt_a" > "$work/receipt-a.json"
        jq -e --slurpfile first "$work/receipt-a.json" --arg a "$auth_a" --arg b "$auth_b" '
          (if .evaluationRouting == "shared-v1" then $a else $b end) as $auth |
          .setup_b | .rule.authority = $auth |
          .existingManaged |= with_entries(
            .value as $path | .value = ($first[0] | getpath($path) // error("Missing group binding"))
          )' "$work/input.json" > "$work/setup-b.json"
        receipt_b=$(hydra-managed-warm-setup-postgres --attach-group "$work/setup-b.json")
        jq -n --arg a "$auth_a" --arg b "$auth_b" --argjson ra "$receipt_a" --argjson rb "$receipt_b" \
          '{ authorities: [$a, $b], receipt_a: $ra, receipt_b: $rb }'
        ;;
      install-rosters)
        work=/tmp/roster
        mkdir -p "$work"
        cat > "$work/input.json"
        # An interrupted stdin attachment must not issue partial DDL. Refuse
        # a read-only termination log *before* invoking any reconciler.
        input=$(sha256sum < "$work/input.json" | cut -d ' ' -f1)
        [[ $input == "$2" && -w /dev/termination-log ]]
        for lane in a b; do
          jq --arg l "$lane" '.[$l] | del(.managedSuccessorPolicy)' "$work/input.json" > "$work/succ-$lane.json"
          hydra-evaluation-reconciler-postgres --install-managed-successors "$work/succ-$lane.json"
          hydra-evaluation-reconciler-postgres --install-managed-successor-selection "$work/succ-$lane.json"
          jq --arg l "$lane" '.[$l]' "$work/input.json" > "$work/rec-$lane.json"
          hydra-evaluation-reconciler-postgres --install-roster "$work/rec-$lane.json"
        done
        scopes=$(/bin/bash ${../../modules/hydra/observe.sh} roster | sha256sum | cut -d ' ' -f1)
        printf '%s:%s' "$input" "$scopes" > /dev/termination-log
        ;;
      recover-cache)
        trigger_id="''${2:?Supply TRIGGER_ID}"
        mkdir -p /nix/store /nix/var/nix/db /tmp/recovery
        nix-store --store local --init
        cat > /tmp/recover-profile.json
        exec hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover-profile.json "$trigger_id"
        ;;
      *)
        echo "usage: hydra-fleet {sources-v2|prepare-store|staging-cache|evaluator|observe-fleet|bootstrap-fleet|bootstrap-fleet-shared-v1|install-rosters INPUT_SHA256|recover-cache TRIGGER_ID}" >&2
        exit 2
        ;;
    esac
  '';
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
