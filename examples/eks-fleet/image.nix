{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  packages = hydra.packages.${system};
  programs = [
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
  job =
    lane:
    pkgs.writeText "hydra-fleet-${lane}.nix" ''
      let
        bash = builtins.storePath "${pkgs.bash}";
        tools = builtins.storePath "${pkgs.coreutils}";
      in {
        ci.job = derivation {
          name = "hydra-fleet-${lane}";
          system = "x86_64-linux";
          builder = bash + "/bin/bash";
          allowSubstitutes = false;
          args = [ "-ec" "\"$1/bin/sleep\" 75; printf '%s\\n' ${lane} > \"$out\"" "--" tools ];
        };
      }
    '';
  sources = pkgs.linkFarm "hydra-fleet-jobs" {
    "a.nix" = job "a";
    "b.nix" = job "b";
  };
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
      for lane in a b; do
        nix-instantiate --store "$store" --impure \
          --add-root "/var/lib/hydra-nix/hydra-$lane.drv" \
          "$sources_dir/$lane.nix" -A ci.job
      done
    }

    case "''${1:-}" in
      sources)
        jq -n --arg dir "$sources_dir" '
          {
            a: { source: ($dir + "/a.nix"), evaluationArgs: ["--impure", "--workers", "1", "--force-recurse", "--eval-store", "daemon"] },
            b: { source: ($dir + "/b.nix"), evaluationArgs: ["--impure", "--workers", "1", "--force-recurse", "--eval-store", "daemon"] }
          }'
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
      bootstrap-fleet)
        work=/tmp/bootstrap
        mkdir -p "$work"
        cat > "$work/input.json"
        jq '.eval_a' "$work/input.json" > "$work/eval-a.json"
        jq '.eval_b' "$work/input.json" > "$work/eval-b.json"
        auth_a=$(hydra-evaluator-worker --provision-journal "$work/eval-a.json")
        auth_b=$(hydra-evaluator-worker --provision-journal "$work/eval-b.json")
        jq --arg a "$auth_a" '.setup_a | .rule.authority = $a' "$work/input.json" > "$work/setup-a.json"
        receipt_a=$(hydra-managed-warm-setup-postgres "$work/setup-a.json")
        printf '%s\n' "$receipt_a" > "$work/receipt-a.json"
        jq -n --slurpfile ra "$work/receipt-a.json" --slurpfile sa "$work/setup-a.json" --arg b "$auth_b" '
          ($ra[0].managedWarmQueue) as $qa |
          ($qa.destination) as $da |
          ($sa[0]) as $a |
          {
            source: { service: "source_b", serviceFile: $a.source.serviceFile },
            ledger: { service: "ledger_b", serviceFile: $a.ledger.serviceFile },
            managed: $a.managed,
            host: ($a.host | sub("^eval-a\\."; "eval-b.")),
            port: $a.port,
            project: "demo",
            jobset: "b",
            groupedManaged: true,
            reserveWhileCold: true,
            scalerElection: true,
            invocationRange: { owner: "lane-b", ranges: $a.invocationRange.ranges },
            existingManaged: {
              evaluationOrigin: $da.evaluationOrigin,
              realizationOrigin: $da.realizationOrigin,
              ledgerHistory: $da.ledgerHistory,
              pool: $da.pool,
              resourceLimits: $da.resourceLimits,
              wireHistory: $qa.wireHistory,
              scope: $qa.scope
            },
            evaluationPlacement: $a.evaluationPlacement,
            rule: ($a.rule + { authority: $b, profile: "lane-b" })
          }' > "$work/setup-b.json"
        receipt_b=$(hydra-managed-warm-setup-postgres --attach-group "$work/setup-b.json")
        jq -n --arg a "$auth_a" --arg b "$auth_b" --argjson ra "$receipt_a" --argjson rb "$receipt_b" \
          '{ authorities: [$a, $b], receipt_a: $ra, receipt_b: $rb }'
        ;;
      install-rosters)
        work=/tmp/roster
        mkdir -p "$work"
        cat > "$work/input.json"
        for lane in a b; do
          jq --arg l "$lane" '.[$l] | del(.managedSuccessorPolling)' "$work/input.json" > "$work/succ-$lane.json"
          hydra-evaluation-reconciler-postgres --install-managed-successors "$work/succ-$lane.json"
          hydra-evaluation-reconciler-postgres --install-managed-successor-selection "$work/succ-$lane.json"
          jq --arg l "$lane" '.[$l]' "$work/input.json" > "$work/rec-$lane.json"
          hydra-evaluation-reconciler-postgres --install-roster "$work/rec-$lane.json"
        done
        ;;
      recover-cache)
        trigger_id="''${2:?Supply TRIGGER_ID}"
        mkdir -p /nix/store /nix/var/nix/db /tmp/recovery
        nix-store --store local --init
        cat > /tmp/recover-profile.json
        exec hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover-profile.json "$trigger_id"
        ;;
      *)
        echo "usage: hydra-fleet {sources|prepare-store|staging-cache|evaluator|bootstrap-fleet|install-rosters|recover-cache TRIGGER_ID}" >&2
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
