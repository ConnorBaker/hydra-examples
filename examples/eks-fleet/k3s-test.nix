# End-to-end NixOS K3s VM check for examples/eks-fleet.
# Exercises the real manifests.nix, .#eks-fleet-image, .#eks-fleet-worker-image,
# bootstrap-rds.sql over TLS verify-full + SCRAM-SHA-256, CoreDNS, NetworkPolicies,
# 2-AZ service nodes + isolated builder nodes (no host Nix daemon), real Iets,
# signed staging-cache, leader-elected scaler RBAC waking both workers from 0 -> 1
# and back to 0, Garage S3 private publication, and read-only recover-cache.
{
  hydra,
  nixpkgs,
  pkgs,
  eksFleetImage,
  eksFleetWorkerImage,
  deployEksFleet,
  load ? false,
  elastic ? false,
}:
# The service-only drill uses the external staging profile and no builder nodes.
assert !elastic || load;
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  builderPools = if load then (lib.importJSON ./load.tfvars.json).builder_pools else null;
  # Only the controls drill opts into shared routing. The load, worker
  # loss and rescue fixtures retain their original paired histories.
  sharedEvaluation = elastic;
  eksFleet = import ./manifests.nix { inherit lib builderPools sharedEvaluation; };
  nodesByPool =
    if elastic then
      [ ]
    else if load then
      lib.concatMap (n: lib.replicate builderPools.${n}.max_nodes n) (builtins.attrNames builderPools)
    else
      eksFleet.workerNames;
  builderNodes = lib.imap0 (i: pool: {
    name = "kube${toString (i + 3)}";
    zone = if lib.mod i 2 == 0 then "az-a" else "az-b";
    builder = pool;
  }) nodesByPool;
  renderSettings =
    lib.optionalString load "builderPools = (lib.importJSON ${./load.tfvars.json}).builder_pools;"
    + lib.optionalString sharedEvaluation " sharedEvaluation = true;";

  capacity = import ./service-capacity.nix { inherit lib; };
  fleetRef = "docker.io/library/${eksFleetImage.imageName}:${eksFleetImage.imageTag}";
  workerRef = "docker.io/library/${eksFleetWorkerImage.imageName}:${eksFleetWorkerImage.imageTag}";

  workerDockerArchive =
    pkgs.runCommand "hydra-eks-fleet-worker-docker.tar"
      {
        nativeBuildInputs = [ pkgs.skopeo ];
      }
      ''
        skopeo --tmpdir "$TMPDIR" --insecure-policy copy \
          "oci-archive:${eksFleetWorkerImage}:${eksFleetWorkerImage.imageTag}" \
          "docker-archive:$out:${workerRef}"
      '';

  tokenFile = pkgs.writeText "hydra-k3s-token" "hydra-eks-fleet-k3s-test-token";
  registryConfig = (pkgs.formats.json { }).generate "hydra-k3s-registries.json" {
    mirrors."*".endpoint = [ "http://127.0.0.1:9" ];
  };

  inherit (import ../../tests/fleet/infra.nix { inherit pkgs; })
    infra
    garagePort
    garageBucket
    garageRegion
    tlsCerts
    ;

  # Pre-render static manifests (foundation) using eksFleet directly.
  foundationManifest = (pkgs.formats.json { }).generate "foundation.json" (
    eksFleet.mkFoundation {
      image = fleetRef;
      includeBuiltInStaging = !load;
    }
  );

  manifestFile = import ../../nix/eks-renderer.nix { inherit lib; };

  # Run the operator's helper Pod, preflight and checkpoint code against
  # actual Kubernetes metadata and the seven TLS/SCRAM databases.
  installProbe = pkgs.writeShellApplication {
    name = "install-probe";
    runtimeInputs = [
      renderManifest
      pkgs.jq
      pkgs.coreutils
    ];
    text = ''
      umask 077
      STATE_DIR=/tmp/installation
      mkdir -p "$STATE_DIR"
      tmp=$STATE_DIR
      KCTL=(k3s kubectl -n hydra-fleet)
      IMAGE=${lib.escapeShellArg fleetRef}
      BINDINGS='{"region":"${garageRegion}","bucket":"${garageBucket}"}'
      SOURCES=$(cat /tmp/sources.json)
      ADOPT_LEGACY=false
      nix_eval() { render-eks-fleet-manifest "$1"; }
      PG_PRIVATE=${pkgs.lib.escapeShellArg (builtins.toJSON (import ./private-postgres.nix))}
      ${builtins.readFile ./helper.sh}
      ${builtins.readFile ./installation.sh}
      ${lib.optionalString sharedEvaluation ''
        if [[ $1 == invalid-routing ]]; then
          nix_eval 'f.bootstrapConfig { sources = builtins.fromJSON (builtins.readFile /tmp/sources.json); }' |
            jq '.evaluationRouting = null' |
            run_helper hydra-fleet-invalid "$IMAGE" "" nonroot stdin hydra-postgres-bootstrap bootstrap-fleet-shared-v1
          exit 0
        fi
      ''}
      if [[ $1 == create-workers ]]; then
        RECEIPTS=$STATE_DIR/fleet-receipts.json
        check_worker_set
        WORKERS_JSON=$(cat /tmp/builders.json)
        apply_builders preflight
        apply_builders
        exit 0
      fi
      if [[ $1 == conflict ]]; then
        # Test create-only exclusion against an existing Pod, even after
        # a clean preflight. Never send a mutating command in this control.
        run_helper hydra-fleet-roster "$IMAGE" "" nonroot once hydra-postgres-control sources-v2 < /dev/null
        exit 0
      fi
      if [[ $1 == stage ]]; then require_unstarted_fleet; fi
      prepare_fleet
      if [[ $1 == lose-response ]]; then
        # Break only the operator response after the real writer's exit.
        # A second invocation must not issue any of the six DDL commands.
        roster_confirm() { exit 75; }
      fi
      if [[ $1 != interrupt ]]; then complete_fleet; fi
      if [[ $1 == stage ]]; then confirm_staged_fleet; fi
      if [[ $1 == repeat || $1 == change-worker || $1 == update-cold ]]; then
        WORKERS_JSON=$(cat /tmp/builders.json)
        if [[ $1 == change-worker ]]; then
          WORKERS_JSON=$(jq '(.items[] | select(.kind == "Deployment") | .spec.template.spec.nodeSelector["hydra.io/builder"]) = "foreign"' <<< "$WORKERS_JSON")
        elif [[ $1 == update-cold ]]; then
          WORKERS_JSON=$(jq '(.items[] | select(.kind == "Deployment") | .spec.template.metadata.annotations["test/update"]) = "done"' <<< "$WORKERS_JSON")
        fi
        apply_builders preflight
        apply_builders
        jq -e --argjson before "$EXPECTED_UIDS" '. == $before and length == ${toString (lib.length eksFleet.workerNames)}' <<< "$DEPLOYMENT_UIDS" >/dev/null
      fi
    '';
  };

  # Run the actual operator on kube1. No cloud client: supply the Terraform
  # output only. Use the local kubeconfig and real kubectl, with a one-shot
  # barrier *after* the read and response validation but before dispatch.
  workerCapacity =
    if load then
      lib.mapAttrs (_: pool: {
        inherit (pool) capacity_type worker_slots warm_workers;
        min_size = pool.min_nodes;
        max_size = pool.max_nodes;
      }) builderPools
    else
      {
        worker-a = {
          min_size = 0;
          capacity_type = "ON_DEMAND";
        };
        worker-b = {
          min_size = 0;
          capacity_type = "SPOT";
        };
      };
  # Only the two-slot VM driver can inject a journal fence, via a local
  # client outside Kubernetes. Never package the fixture in an image.
  faultRuntime = hydra.packages.${system}.hydra-lean-runtime.interpreterFor [
    "services/managed-warm-worker-postgres/HydraManagedWarmWorkerPostgresMain.lean"
  ];
  fence = pkgs.writeShellScriptBin "fence-fixture" ''
    exec ${faultRuntime}/bin/hydra-lean --run ${../../tests/fleet/Entry.lean} ${lib.getExe' pkgs.postgresql "psql"} "$@"
  '';
  replanProbe = pkgs.writeShellApplication {
    name = "replan-probe";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      umask 077
      mkdir -p /run/replan/examples/eks-fleet
      cd /run/replan
      touch examples/eks-fleet/main.tf
      export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
      tofu() {
        [[ $* == '-chdir=examples/eks-fleet output -json eks_fleet' ]] || return 1
        cat <<'JSON'
      {"cluster":"k3s","endpoint":"https://127.0.0.1:6443","vpc_id":"fixture",
       "vpc_cidr":"10.0.0.0/16","region":"${garageRegion}","repository":"example.invalid/hydra",
       "cache_bucket":"${garageBucket}","writer":"rds.hydra.internal","rds_admin_secret_arn":"fixture",
       "builder_pools":${builtins.toJSON builderPools},"worker_capacity":${builtins.toJSON workerCapacity}}
      JSON
      }
      kubectl() {
        if [[ $* == *' -c scheduler -- hydra-scheduler-postgres replan-'* || $* == *' -c scheduler -- /bin/hydra-replan-'*'-v2 '* ]]; then
          printf '%s\n' "$*" >>dispatches
          if [[ ''${DELAY_WRITE:-} == yes ]]; then
            local gate
            mkfifo gate || return 1
            exec 3<>gate
            touch ready
            read -t 75 -r gate <&3 && [[ $gate == dispatch ]] || return 1
            exec 3>&-
          fi
        fi
        command kubectl "$@"
      }
      export -f tofu kubectl
      exec ${lib.getExe deployEksFleet} --context default --state-dir "$PWD" "$@"
    '';
  };

  renderManifest = pkgs.writeShellApplication {
    name = "render-eks-fleet-manifest";
    runtimeInputs = [ pkgs.nix ];
    text = ''
      expr=$1
      exec nix --extra-experimental-features nix-command eval --impure --json --expr "
        let
          lib = import ${nixpkgs + "/lib"};
          f = import ${manifestFile} { inherit lib; ${renderSettings} };
        in $expr
      "
    '';
  };

  renderRaw = pkgs.writeShellApplication {
    name = "render-eks-fleet-raw";
    runtimeInputs = [ pkgs.nix ];
    text = ''
      expr=$1
      exec nix --extra-experimental-features nix-command eval --impure --raw --expr "
        let
          lib = import ${nixpkgs + "/lib"};
          f = import ${manifestFile} { inherit lib; ${renderSettings} };
        in $expr
      "
    '';
  };

  # Use the production renderer, HPA overlay and installer with real API
  # defaulting, not a second set of resource definitions or a fake metrics API.
  controlDriver = pkgs.writeShellApplication {
    name = "k3s-controls";
    runtimeInputs = [
      renderManifest
      pkgs.python3
    ];
    text = ''
      export HYDRA_CONTROL=${
        lib.escapeShellArg (
          builtins.toJSON {
            service_groups = {
              service-a = "az-a";
              service-b = "az-b";
            };
            control_cpu_targets = {
              gateway = 85;
              coordinator = 85;
              highs = 65;
            };
            listener_cpu_targets = {
              eval-a = 50;
              eval-b = 85;
            };
          }
        )
      }
      if [[ $1 == render ]]; then
        exec render-eks-fleet-manifest "let overlay = import ${./control-scaling.nix} {
          inherit lib;
          budget = builtins.fromJSON (builtins.readFile ${./control-capacity.json});
          settings = builtins.fromJSON (builtins.getEnv \"HYDRA_CONTROL\");
        }; in overlay ($2)"
      fi
      exec python3 -I -B ${./control-install.py} "$1" ${./control-capacity.json} k3s kubectl -n ${eksFleet.namespace}
    '';
  };

  mkK3sNode =
    {
      name,
      role,
      zone,
      builder ? null,
      memorySize,
      cores,
      diskSize,
      images,
      withNixDaemon ? false,
    }:
    { config, nodes, ... }:
    {
      networking.hosts.${nodes.infra.networking.primaryIPAddress} = [ "rds.hydra.internal" ];
      virtualisation = {
        inherit memorySize cores diskSize;
      }
      // lib.optionalAttrs withNixDaemon {
        writableStore = true;
        writableStoreUseTmpfs = false;
        additionalPaths = [
          pkgs.bash
          pkgs.coreutils
          nixpkgs
        ];
      };
      nix =
        if withNixDaemon then
          {
            enable = true;
            package = pkgs.nix;
            distributedBuilds = false;
            settings = {
              experimental-features = [
                "nix-command"
                "flakes"
              ];
              sandbox = true;
              sandbox-build-dir = "/build";
              substitute = false;
            };
          }
        else
          {
            enable = false;
          };
      systemd.tmpfiles.rules = lib.optionals withNixDaemon [
        "d /var/lib/hydra-nix 0755 root root -"
      ];
      networking.firewall = {
        allowedTCPPorts = [
          6443
          10250
        ]
        ++ lib.optionals (role == "server") [
          2379
          2380
        ];
        allowedUDPPorts = [ 8472 ];
        trustedInterfaces = [
          "cni0"
          "flannel.1"
        ];
      };
      environment.etc."rancher/k3s/registries.yaml".source = registryConfig;
      environment.systemPackages =
        lib.optionals (role == "server") [
          pkgs.jq
          pkgs.curl
          pkgs.nix
          renderManifest
          installProbe
          renderRaw
          replanProbe
        ]
        ++ lib.optional (name == "kube1" && !load) fence
        ++ lib.optional (role == "server" && elastic) controlDriver;
      services.k3s = {
        inherit tokenFile role;
        enable = true;
        clusterInit = role == "server";
        serverAddr = lib.optionalString (role != "server") "https://kube1:6443";
        nodeIP = config.networking.primaryIPAddress;
        extraFlags = [
          "--flannel-iface=eth1"
          "--disable-default-registry-endpoint"
          "--node-label=topology.kubernetes.io/zone=${zone}"
        ]
        ++ lib.optional elastic "--node-label=eks.amazonaws.com/nodegroup=service-${lib.removePrefix "az-" zone}"
        ++ lib.optionals (builder != null) [
          "--node-label=hydra.io/builder=${builder}"
          "--node-taint=hydra.io/builder=${builder}:NoSchedule"
        ];
        disable = lib.optionals (role == "server") (
          lib.optional (!elastic) "metrics-server"
          ++ [
            "servicelb"
            "traefik"
          ]
        );
        images = [ config.services.k3s.package.airgap-images ] ++ images;
      };
    };
in
(import (nixpkgs + "/nixos/lib/testing-python.nix") { inherit system; }).simpleTest {
  name = "hydra-eks-fleet-k3s${if elastic then "-controls" else lib.optionalString load "-load"}";

  nodes = {
    infra.imports = [
      infra
    ]
    ++ lib.optional load (import ../../tests/fleet/external-staging.nix { inherit pkgs tlsCerts; });

    kube1 = mkK3sNode {
      name = "kube1";
      role = "server";
      zone = "az-a";
      # Only the surviving test node has to fit every service. No
      # accelerated eviction, forced deletion or shorter HPA windows.
      memorySize = if elastic then 24576 else capacity.node.memoryMiB;
      cores = if elastic then 16 else capacity.node.vcpus;
      diskSize = 16384;
      images = [ eksFleetImage ];
      withNixDaemon = true;
    };

    kube2 = mkK3sNode {
      name = "kube2";
      role = "agent";
      zone = "az-b";
      memorySize = capacity.node.memoryMiB;
      cores = capacity.node.vcpus;
      diskSize = 16384;
      images = [ eksFleetImage ];
      withNixDaemon = true;
    };

  }
  // builtins.listToAttrs (
    map (
      args:
      lib.nameValuePair args.name (
        mkK3sNode (
          args
          // {
            role = "agent";
            memorySize = 3072;
            cores = 2;
            diskSize = 12288;
            images = [ workerDockerArchive ];
          }
        )
      )
    ) builderNodes
  );

  testScript = ''
    import json
    ${lib.optionalString (!elastic) "import re"}
    import shlex
    import sys
    import time
    from importlib import import_module
    sys.path.insert(0, "${(import ../../tests/fleet/fixture.nix { inherit pkgs; }).python}")
    DemoRun = import_module("runner").DemoRun
    SELECTION = import_module("runner").SELECTION
    confirmed_recovery = import_module("runner").confirmed_recovery
    require = import_module("runner").require
    ObservedGrant = import_module("settlement").ObservedGrant
    _BUILDS = import_module("settlement")._BUILDS
    _CHILDREN = import_module("settlement")._CHILDREN
    _LEDGER = import_module("settlement")._LEDGER
    assignments = import_module("settlement").assignments
    exact_evaluations = import_module("settlement").exact_evaluations
    read_evidence = import_module("settlement").read_evidence
    unique_by = import_module("settlement").unique_by
    unique_processes = import_module("settlement").unique_processes
    RecoveryBook = import_module("artifacts").RecoveryBook
    compare_reports = import_module("rescue").compare_reports
    initial_reports = import_module("rescue").initial_reports
    rescue_source = import_module("rescue").rescue_source
    settled_fleet = import_module("rescue").settled_fleet
    verify_evaluator_release = import_module("release").verify_evaluator_release
    ${lib.optionalString (!elastic) (builtins.readFile ./build-process.py)}
    from datetime import timedelta

    NS = ${builtins.toJSON eksFleet.namespace}
    FLEET_REF = ${builtins.toJSON fleetRef}
    WORKER_REF = ${builtins.toJSON workerRef}
    GARAGE_BUCKET = ${builtins.toJSON garageBucket}
    GARAGE_REGION = ${builtins.toJSON garageRegion}
    GARAGE_PORT = ${toString garagePort}
    RDS_HOST = "rds.hydra.internal"
    ADMIN_PW = "admin-pass-k3s-01"
    CTRL_PW = "ctrl-pass\\with'chars-k3s"
    WORK_PW = "work-pass\\with'chars-k3s"
    EVAL_A_PW = "evala-pass\\with'chars-k3s"
    EVAL_B_PW = "evalb-pass\\with'chars-k3s"
    BOOTSTRAP_SQL = ${builtins.toJSON (builtins.readFile ../../modules/hydra/bootstrap-rds.sql)}
    TLS_CA = "${tlsCerts}/ca.pem"
    FOUNDATION_JSON = "${foundationManifest}"
    EXTERNAL_STAGING = ${if load then "True" else "False"}
    SHARED_EVALUATION = ${if sharedEvaluation then "True" else "False"}

    k = f"k3s kubectl -n {NS}"

    def rollout(dep, timeout=180):
        status, out = kube1.execute(f"{k} rollout status deployment/{dep} --timeout={timeout}s")
        if status != 0:
            diag = kube1.execute(
                f"{k} get pods -o wide; echo '=== DESCRIBE ==='; "
                f"{k} describe pods -l app.kubernetes.io/name={dep}; echo '=== LOGS ==='; "
                f"{k} logs -l app.kubernetes.io/name={dep} --all-containers --tail=100; echo '=== PREV LOGS ==='; "
                f"{k} logs -l app.kubernetes.io/name={dep} --all-containers --previous --tail=100"
            )[1]
            raise AssertionError(f"rollout {dep} failed:\n{out}\n{diag}")

    ${lib.optionalString (!elastic) (builtins.readFile ./service-budget.py)}

    def wait_images(name, member, expected):
        def ready(last):
            status, out = member.execute("k3s ctr images list --quiet", timeout=timedelta(seconds=30))
            present = set(out.splitlines())
            missing = [img for img in expected if img not in present]
            if not any(img.startswith("docker.io/rancher/mirrored-pause:") for img in present):
                missing.append("docker.io/rancher/mirrored-pause")
            if last and (status or missing):
                raise AssertionError(f"{name}: status={status} missing={missing} present={sorted(present)}")
            return status == 0 and not missing
        retry(ready, timeout=timedelta(seconds=240))

    def run_helper(name, args, stdin_data="", sa="", root=False, pg_sec="hydra-postgres-control", extra_vols=None, extra_mounts=None, extra_env=None):
        sec = {"runAsUser": 0} if root else {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000}
        use_stdin = bool(stdin_data)
        container = {
            "name": name,
            "image": FLEET_REF,
            "args": args,
            "stdin": use_stdin,
            "stdinOnce": use_stdin,
            "securityContext": {"readOnlyRootFilesystem": not root},
            "volumeMounts": [
                {"name": "tmp", "mountPath": "/tmp"},
            ] + ([{"name": "pg", "mountPath": "/run/hydra/postgres", "readOnly": True}] if root else []) + (extra_mounts or []),
        }
        if extra_env:
            container["env"] = extra_env
        spec = {
            "automountServiceAccountToken": False,
            "securityContext": sec,
            "containers": [container],
            "volumes": [
                {"name": "tmp", "emptyDir": {}},
            ] + ([{"name": "pg", "secret": {"secretName": pg_sec, "defaultMode": 256}}] if root else []) + (extra_vols or []),
        }
        if sa:
            spec["serviceAccountName"] = sa
        ov = json.dumps({"spec": spec})
        if use_stdin:
            cmd = f"{k} run {shlex.quote(name)} --rm -i --quiet --restart=Never --image={shlex.quote(FLEET_REF)} --overrides={shlex.quote(ov)}"
            kube1.succeed(f"cat <<'EOF_HELPER_IN' > /tmp/helper-in\n{stdin_data}\nEOF_HELPER_IN")
            return kube1.succeed(f"{cmd} < /tmp/helper-in", timeout=timedelta(seconds=180))
        kube1.succeed(f"{k} delete pod {shlex.quote(name)} --ignore-not-found")
        kube1.succeed(f"{k} run {shlex.quote(name)} --restart=Never --image={shlex.quote(FLEET_REF)} --overrides={shlex.quote(ov)}")
        kube1.wait_until_succeeds(
            f"p=$({k} get pod {shlex.quote(name)} -o jsonpath='{{.status.phase}}'); [ \"$p\" = Succeeded ] || [ \"$p\" = Failed ]",
            timeout=timedelta(seconds=120),
        )
        phase = kube1.succeed(f"{k} get pod {shlex.quote(name)} -o jsonpath='{{.status.phase}}'").strip()
        out = kube1.succeed(f"{k} logs {shlex.quote(name)}")
        kube1.succeed(f"{k} delete pod {shlex.quote(name)} --ignore-not-found")
        assert phase == "Succeeded", f"{name} failed ({phase}): {out}"
        return out

    storage = import_module("bootstrap").Storage(
        infra=infra, garage_port=GARAGE_PORT, rds_host=RDS_HOST, tls_ca=TLS_CA,
        bootstrap_sql=BOOTSTRAP_SQL, admin_pw=ADMIN_PW, ctrl_pw=CTRL_PW,
        work_pw=WORK_PW, eval_a_pw=EVAL_A_PW, eval_b_pw=EVAL_B_PW)
    with subtest("Start infra (PostgreSQL 18 TLS + Garage S3) and bootstrap RDS SQL over verify-full"):
        storage.start_storage()
        storage.bootstrap_local()
        pub_creds, recv_creds = storage.check_storage()
    if EXTERNAL_STAGING:
        with subtest("Serve the external signed cache over verified HTTPS before starting K3s"):
            infra.wait_for_unit("hydra-test-inputs.service")
            infra.wait_for_unit("nginx.service")
            info = infra.succeed(f"curl --noproxy '*' --resolve infra:8443:127.0.0.1 --cacert {TLS_CA} -fsS "
                                 "https://infra:8443/nix-cache-info")
            assert "StoreDir: /nix/store" in info, info
    builders = {${lib.concatMapStringsSep ", " (n: "\"${n.name}\": ${n.name}") builderNodes}}
    with subtest("Start K3s with two service nodes and any isolated builder pools"):
        cluster = {"kube1": kube1, "kube2": kube2, **builders}
        for m in cluster.values():
            m.start()
        for name, m in cluster.items():
            m.wait_for_unit("k3s.service", timeout=timedelta(seconds=240))
            if name in builders:
                m.succeed("test ! -S /nix/var/nix/daemon-socket/socket")
                wait_images(name, m, [WORKER_REF])
            else:
                m.wait_for_unit("nix-daemon.socket", timeout=timedelta(seconds=120))
                wait_images(name, m, [FLEET_REF])
        for name in cluster:
            kube1.wait_until_succeeds(
                f"k3s kubectl wait --for=condition=Ready node/{name} --timeout=5s",
                timeout=timedelta(seconds=240),
            )
        kube1.wait_until_succeeds("k3s kubectl -n kube-system get deploy/coredns", timeout=timedelta(seconds=180))
        infra_ip = kube1.succeed("getent ahostsv4 rds.hydra.internal | awk '{print $1; exit}'").strip()
        assert infra_ip, "Failed to resolve infra IP on kube1"
        server_cfg = (
            f"{RDS_HOST}:53 {{\n  hosts {{\n    {infra_ip} {RDS_HOST}\n  }}\n}}\n"
            f"infra:53 {{\n  hosts {{\n    {infra_ip} infra\n  }}\n}}\n"
        )
        coredns_custom = json.dumps({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "coredns-custom", "namespace": "kube-system"},
            "data": {"infra.server": server_cfg},
        })
        kube1.succeed(f"cat <<'EOF_DNS' | k3s kubectl apply -f -\n{coredns_custom}\nEOF_DNS")
        kube1.succeed("k3s kubectl -n kube-system rollout restart deploy/coredns")
        kube1.succeed("k3s kubectl -n kube-system rollout status deploy/coredns --timeout=60s")

    with subtest("Create immutable secrets for the operator fixture"):
        kube1.succeed(f"k3s kubectl create namespace {NS}")
        kube1.wait_until_succeeds(f"{k} get serviceaccount default", timeout=timedelta(seconds=60))

        for sec_name, pg_user, pw, dbs in [
            ("hydra-postgres-control", "hydra_control", CTRL_PW, '["source_a" "ledger_a" "source_b" "ledger_b" "managed"]'),
            ("hydra-postgres-worker", "hydra_worker", WORK_PW, '["managed"]'),
            ("hydra-postgres-eval-a", "hydra_eval_a", EVAL_A_PW, '["journal_a"]'),
            ("hydra-postgres-eval-b", "hydra_eval_b", EVAL_B_PW, '["journal_b"]'),
        ]:
            conf = kube1.succeed(
                f"HYDRA_PW={shlex.quote(pw)} render-eks-fleet-raw "
                f"'f.pgServiceConf {{ writer = \"{RDS_HOST}\"; user = \"{pg_user}\"; password = builtins.getEnv \"HYDRA_PW\"; databases = {dbs}; }}'"
            )
            kube1.succeed(f"cat <<'EOF_PG' > /tmp/{sec_name}.conf\n{conf}\nEOF_PG")
            kube1.succeed(
                f"{k} create secret generic {sec_name} "
                f"--from-file=pg_service.conf=/tmp/{sec_name}.conf --from-file=ca.pem={TLS_CA} "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
        kube1.succeed("cat /tmp/hydra-postgres-control.conf /tmp/hydra-postgres-eval-a.conf /tmp/hydra-postgres-eval-b.conf > /tmp/hydra-postgres-bootstrap.conf")
        kube1.succeed(
            f"{k} create secret generic hydra-postgres-bootstrap "
            f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={TLS_CA}"
        )

        kube1.succeed("nix --extra-experimental-features nix-command key generate-secret --key-name k3s-cache-1 > /tmp/cache-key")
        cache_pub = kube1.succeed("nix --extra-experimental-features nix-command key convert-secret-to-public < /tmp/cache-key").strip()
        kube1.succeed(
            f"{k} create secret generic hydra-cache-key --from-file=signing-key=/tmp/cache-key "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )

        if EXTERNAL_STAGING:
            staging_pub = infra.succeed("cat /var/lib/hydra-test-inputs/key.pub").strip()
            assert staging_pub.startswith("external-staging-1:")
            # The endpoint serves a private test CA. Prove it cannot work
            # through the caller's default trust bundle or a plaintext cache.
            url = f"--resolve infra:8443:{infra_ip} https://infra:8443/nix-cache-info"
            rc, _ = kube1.execute(f"curl --noproxy '*' -fsS {url}")
            assert rc == 60, rc
            info = kube1.succeed(f"curl --noproxy '*' -fsS --cacert {TLS_CA} {url}")
            assert "StoreDir: /nix/store" in info, info
            kube1.succeed(
                f"{k} create secret generic hydra-input-cache-ca --from-file=ca.crt={TLS_CA} "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
            input_options = 'advertisedDerivationCaches = { builder = "https://infra:8443"; }; inputCacheCaSecret = "hydra-input-cache-ca";'
        else:
            kube1.succeed("nix --extra-experimental-features nix-command key generate-secret --key-name k3s-staging-1 > /tmp/staging-key")
            staging_pub = kube1.succeed("nix --extra-experimental-features nix-command key convert-secret-to-public < /tmp/staging-key").strip()
            kube1.succeed(
                f"{k} create secret generic hydra-staging-key --from-file=signing-key=/tmp/staging-key "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
            input_options = "advertisedDerivationCaches = { builder = f.stagingUrl; };"

        kube1.succeed(f"cat <<'EOF_PUB' > /tmp/pub-creds\n{pub_creds}\nEOF_PUB")
        kube1.succeed(
            f"{k} create secret generic hydra-cache-credentials --from-file=credentials=/tmp/pub-creds "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )
        kube1.succeed(f"cat <<'EOF_RECV' > /tmp/recv-creds\n{recv_creds}\nEOF_RECV")
        kube1.succeed(
            f"{k} create secret generic hydra-cache-reader-credentials --from-file=credentials=/tmp/recv-creds "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )

  ''
  + lib.optionalString elastic ''
    with subtest("Check external staging and CPU metrics before bootstrap"):
        # One test host serves both ports. Use the FQDN in the certificate,
        # not a service name that could resolve to the built-in cache.
        endpoint = f"https://{RDS_HOST}:8443"
        cache_settings = f"HYDRA_STAGING_PUB={shlex.quote(staging_pub)} "
        kube1.succeed(cache_settings + f"HYDRA_STAGING_URL={endpoint} k3s-controls check-staging",
                      f"curl --noproxy '*' -fsS --cacert {TLS_CA} {endpoint}/nix-cache-info | grep -F 'StoreDir: /nix/store'")
        rejected = kube1.fail(cache_settings + "HYDRA_STAGING_URL=https://staging-cache.hydra-fleet.svc.cluster.local k3s-controls check-staging 2>&1")
        assert 'requires an independent HTTPS staging endpoint' in rejected, rejected
        input_options = 'advertisedDerivationCaches = { builder = "' + endpoint + '"; }; inputCacheCaSecret = "hydra-input-cache-ca";'
        kube1.wait_until_succeeds(
            "k3s kubectl get --raw /apis/metrics.k8s.io/v1beta1/nodes | jq -e "
            "'select(.kind == \"NodeMetricsList\") | [.items[] | select(.usage.cpu != null) | .metadata.name] | sort == [\"kube1\",\"kube2\"]'",
            timeout=timedelta(seconds=240))
  ''
  + lib.optionalString (!elastic) ''
    def install_rescue_source(orig_a, sources_obj):
        a_test_nix = rescue_source(orig_a)
        for m in (kube1, kube2):
            m.succeed(f"cat <<'EOF_ATEST' > /var/lib/hydra-nix/a-test.nix\n{a_test_nix}\nEOF_ATEST")
        sources_obj["a"]["source"] = "/var/lib/hydra-nix/a-test.nix"
  ''
  + ''
    with subtest("Bootstrap PostgreSQL fleet & install successor rosters via eks-fleet-image"):
        import subprocess
        manifest = run_helper("hydra-fleet-sources", ["sources-v2"])
        sources_obj = json.loads(subprocess.check_output([
            "${pkgs.python3}/bin/python3", "${./sources.py}",
            json.dumps(${builtins.toJSON (import ../../modules/hydra/demo.nix).evaluationArgs})
        ], input=manifest, text=True, timeout=10))
        orig_a = sources_obj["a"]["source"]
        ${lib.optionalString (!elastic) "install_rescue_source(orig_a, sources_obj)"}
        if EXTERNAL_STAGING and not SHARED_EVALUATION:
            job_dir = orig_a.rsplit('/', 1)[0]
            for lane in ('a', 'b'):
                sources_obj[lane]['source'] = f'/var/lib/hydra-nix/load-{lane}.nix'
        sources_json = json.dumps(sources_obj)
        kube1.succeed(f"cat <<'EOF_SRC' > /tmp/sources.json\n{sources_json}\nEOF_SRC")
        pending = "/tmp/installation/fleet-receipts.pending.json"
        receipts = "/tmp/installation/fleet-receipts.json"
        if SHARED_EVALUATION:
            # Null is not omission. The fresh-database check in the next
            # invocation also proves neither journal was provisioned.
            refusal = kube1.fail("install-probe invalid-routing 2>&1")
            assert "Invalid evaluation routing" in refusal, refusal
        kube1.succeed("install-probe interrupt")
        kube1.succeed(f"test ! -e {receipts}", f"jq -e '.version == 2' {pending}", f"cp {pending} /tmp/boot.json")
        if not EXTERNAL_STAGING:
            # An old pending record, before any roster intent, must first
            # gain the witness requirement. Compare all bytes after upgrade.
            kube1.succeed(f"jq -c '.version = 1' /tmp/boot.json > {pending}")
        started = "/tmp/installation/fleet-roster.started"
        done = "/tmp/installation/fleet-roster.complete"
        status, msg = kube1.execute("install-probe lose-response")
        assert status == 75, (status, msg)
        kube1.succeed(f"test -s {started} && test ! -e {done} && test ! -e {receipts} && cmp /tmp/boot.json {pending}")
        writer = "hydra-fleet-roster"
        pod = f"{k} get pod {writer} -o json"
        uid = kube1.succeed(pod + " | jq -er 'select(.status.phase == \"Succeeded\") | .metadata.uid'").strip()
        if not EXTERNAL_STAGING:
            status, msg = kube1.execute("install-probe conflict 2>&1")
            assert status and "AlreadyExists" in msg, (status, msg)
        # A stale pending backup does not authorize replay, even with the
        # installer helper still visible and no live Deployments yet.
        kube1.succeed(f"mv {started} /tmp/saved-intent")
        status, msg = kube1.execute("install-probe resume 2>&1")
        assert status and "Outstanding roster helper" in msg, (status, msg)
        assert kube1.succeed(pod + " | jq -er .metadata.uid").strip() == uid
        kube1.succeed(f"test ! -e {started} && test ! -e {done} && test ! -e {receipts}", f"mv /tmp/saved-intent {started}")
        # Reconcile the lost receipt and stop before workload activation.
        kube1.succeed("install-probe stage", "install-probe stage")
        kube1.succeed(f"test ! -e {pending} && test -s {done} && cmp /tmp/boot.json {receipts}")
        assert not kube1.succeed(f"{k} get pod {writer} --ignore-not-found -o name").strip()
        if not EXTERNAL_STAGING:
            kube1.succeed(f"mv {started} /tmp/saved-intent", f"mv {done} /tmp/saved-witness")
            status, msg = kube1.execute("install-probe resume 2>&1")
            assert status and "Missing required roster witnesses" in msg, (status, msg)
            # Both files missing must never be sufficient to downgrade v2.
            # The older format still works when explicitly present.
            kube1.succeed(f"cmp /tmp/boot.json {receipts}", f"jq -c '.version = 1' /tmp/boot.json > {receipts}")
            kube1.succeed("install-probe resume", f"jq -e '.version == 1' {receipts}",
                          f"test ! -e {started} && test ! -e {done}")
            kube1.succeed(f"cp /tmp/boot.json {receipts}", f"mv /tmp/saved-intent {started}", f"mv /tmp/saved-witness {done}")
            print("Roster: v1 pending upgraded, create-only conflict and lost v2 sidecars refused; v1 completed reinstall preserved")
        print("Roster: recovered completed helper", uid, "from matching independent scopes; stale intent refused")
        kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")

  ''
  + lib.optionalString (!elastic) ''
    with subtest("Apply mkFoundation, verify HiGHS and check staging placement"):
        kube1.succeed(f"k3s kubectl apply -f {FOUNDATION_JSON}")
        rollout("highs", 120)
        if EXTERNAL_STAGING:
            for resource in ("secret/hydra-staging-key", "deployment/staging-cache", "service/staging-cache"):
                assert not kube1.succeed(f"{k} get {resource} --ignore-not-found -o name").strip()
        else:
            rollout("staging-cache", 60)

    with subtest("Apply mkEvaluators, mkBuilders (cold 0 replicas), and mkControlPlane"):
        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            f" in f.mkEvaluators {{ image = \"{FLEET_REF}\"; authorities = b.authorities; sources = s; zones = [\"az-a\" \"az-b\"]; }}"
            f"' | k3s kubectl apply -f -"
        )
        rollout("eval-a", 120)
        rollout("eval-b", 120)
        eval_a_node = kube1.succeed(f"{k} get pod -l app.kubernetes.io/name=eval-a -o jsonpath='{{.items[0].spec.nodeName}}'").strip()
        eval_b_node = kube1.succeed(f"{k} get pod -l app.kubernetes.io/name=eval-b -o jsonpath='{{.items[0].spec.nodeName}}'").strip()
        assert eval_a_node == "kube1" and eval_b_node == "kube2", (eval_a_node, eval_b_node)

        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_STAGING_PUB={shlex.quote(staging_pub)} render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" in f.mkBuilders {{"
            f" workerImage = \"{WORKER_REF}\";"
            f" receiptA = b.receipt_a;"
            f" cacheBucket = \"{GARAGE_BUCKET}\";"
            f" region = \"{GARAGE_REGION}\";"
            f" cacheEndpoint = \"http://infra:{GARAGE_PORT}\";"
            f" compression = \"none\";"
            f" cacheCredentialsSecret = \"hydra-cache-credentials\";"
            f" warmWorkers = [];"
            f" {input_options}"
            f" trustedPublicKeys = [ (builtins.getEnv \"HYDRA_STAGING_PUB\") ];"
            f"}}' > /tmp/builders.json"
        )
        # Interrupt before installing the scaler. The second pass must use
        # the recorded create responses rather than trusting the live names.
        kube1.succeed("install-probe create-workers")
        pinned_uids = "/tmp/installation/worker-deployments.json"
        kube1.succeed(f"mv {pinned_uids} /tmp/uid-backup")
        refusal = kube1.fail("install-probe create-workers 2>&1")
        assert "without the UID record" in refusal, refusal
        kube1.succeed(f"mv /tmp/uid-backup {pinned_uids}", "install-probe create-workers")
        uids = json.loads(kube1.succeed(f"cat {pinned_uids}"))
        assert sorted(uids) == sorted(${builtins.toJSON eksFleet.workerNames}), uids
        deps = json.loads(kube1.succeed(f"{k} get deploy -l hydra.io/autoscale=true -o json"))
        assert {d["metadata"]["name"]: (d["metadata"]["uid"], d["spec"]["replicas"]) for d in deps["items"]} == {
            name: (uid, 0) for name, uid in uids.items()
        }

        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            f" in f.mkControlPlane {{"
            f" image = \"{FLEET_REF}\";"
            f" receiptA = b.receipt_a; receiptB = b.receipt_b; sources = s;"
            f" deploymentUids = builtins.fromJSON (builtins.readFile \"{pinned_uids}\");"
            f" warmWorkers = [];"
            f"}}' | k3s kubectl apply -f -"
        )
        for dep in ["scaler", "coordinator", "gateway"]:
            rollout(dep, 120)

    def lose_service_node():
        # Simulate loss of service capacity, not failure of the Kubernetes API or DNS.
        check_clients(initial_clients)
        active_services, _ = service_snapshot()
        assert service_limits[0] <= {p['uid'] for p in active_services if p['node'] == 'kube2'}
        kube1.succeed("k3s kubectl cordon kube2")
        kube1.succeed(f"{k} delete pods --field-selector spec.nodeName=kube2 -l app.kubernetes.io/name --wait=true")
        services = ["highs", "eval-a", "eval-b", "scaler", "coordinator", "gateway"]
        if not EXTERNAL_STAGING:
            services.append("staging-cache")
        for dep in services:
            rollout(dep)
        kube1.succeed(f"{k} rollout restart deployment/coordinator")
        rollout("coordinator")
        check_survivor(*service_limits)
        # Keep kube2 cordoned: the following fresh trigger must still make progress.
        return check_clients()

    initial_clients = check_clients()
    with subtest("Only the non-root database clients can read the private tmpfs copies"):
        for dep, clients in {"gateway": ["gateway"], "scaler": ["scaler"],
                             "coordinator": ["scheduler", "observer", "reconciler-a", "reconciler-b"]}.items():
            items = json.loads(kube1.succeed(f"{k} get pods -l app.kubernetes.io/name={dep} -o json"))["items"]
            assert len(items) == 2
            for pod in items:
                if dep == "gateway":
                    assert pod["metadata"]["annotations"]["hydra.io/registration"] == "registration-v2"
                assert any(v["name"] == "pg-private" and v["emptyDir"]["medium"] == "Memory"
                           for v in pod["spec"]["volumes"])
                for c in pod["spec"]["containers"]:
                    mounts = {v["name"]: v for v in c.get("volumeMounts", [])}
                    assert "postgres" not in mounts
                    if c["name"] not in clients:
                        assert "pg-private" not in mounts
                        continue
                    assert mounts["pg-private"]["readOnly"]
                    command = f"{k} exec {pod['metadata']['name']} -c {c['name']} --"
                    assert kube1.succeed(f"{command} /bin/id -u").strip() == "1000"
                    mode = kube1.succeed(f"{command} /bin/stat -c %u:%a /run/hydra/postgres/pg_service.conf")
                    assert mode.strip() == "1000:400", mode
                assert {c["name"] for c in pod["spec"]["containers"]} >= set(clients)

    with subtest("Verify NetworkPolicy enforcement and gateway /api/v1/ready"):
        # Unlabeled pod must be blocked from gateway:8080 by NetworkPolicy.
        blocked = kube1.execute(
            f"{k} run netpol-denied --rm --attach --quiet --restart=Never --image={shlex.quote(FLEET_REF)} "
            f"--command -- /bin/curl -fsS --max-time 4 http://gateway.{NS}.svc.cluster.local:8080/api/v1/ready < /dev/null",
            timeout=timedelta(seconds=60),
        )[0]
        assert blocked != 0, "NetworkPolicy should block unlabeled pod from gateway:8080"

        # Keep the submitter on the surviving service node for the capacity drill.
        *service_limits, padding = submission_budget(${builtins.toJSON (lib.importJSON ./service-capacity.json)})
        submitter_node = {"spec": {
            "nodeSelector": {"kubernetes.io/hostname": "kube1"},
            "containers": [{"name": "submitter", "image": FLEET_REF, "command": ["/bin/sleep", "3600"],
                            "resources": {"requests": padding}}],
        }}
        kube1.succeed(
            f"{k} run submitter --restart=Never --labels=hydra.io/submitter=true "
            f"--overrides={shlex.quote(json.dumps(submitter_node))} "
            f"--image={shlex.quote(FLEET_REF)} --command -- /bin/sleep 3600"
        )
        kube1.succeed(f"{k} wait --for=condition=Ready pod/submitter --timeout=120s")
        kube1.wait_until_succeeds(
            f"{k} exec submitter -- /bin/curl -fsS --max-time 5 http://gateway.{NS}.svc.cluster.local:8080/api/v1/ready",
            timeout=timedelta(seconds=60),
        )

  ''
  + ''
    def gateway(path, payload):
        data = "" if payload is None else "--json " + shlex.quote(json.dumps(payload))
        # Record the response body when diagnosing a failed observation. Do
        # not retry trigger submissions, invalid JSON, or assertion failures.
        for attempt in range(3):
            client = "deployment/gateway -c gateway" if SHARED_EVALUATION else "submitter"
            host = "127.0.0.1" if SHARED_EVALUATION else f"gateway.{NS}.svc.cluster.local"
            out = kube1.succeed(
                f"{k} exec {client} -- /bin/curl -sS -w '%{{http_code}}' --max-time 15 {data} "
                f"http://{host}:8080{path}"
            ).rstrip()
            status, body = out[-3:], out[:-3]
            if status in ('200', '202'):
                return json.loads(body)
            print('Gateway error:', path, status, body[:1000], 'attempt', attempt + 1)
            # Collect the two Pod names and their timestamps even if a GET
            # succeeds on retry. The generic HTTP body alone cannot tell us
            # which gateway failed. Keep diagnostic collection best-effort.
            if attempt == 0:
                print(kube1.execute(
                    f'{k} --request-timeout=5s logs -l app.kubernetes.io/name=gateway '
                    '-c gateway --prefix --timestamps --tail=15')[1])
            if payload is not None or status != '500' or attempt == 2:
                raise AssertionError(f'{path}: HTTP {status}')
            time.sleep(1)

  ''
  + lib.optionalString (!elastic) ''
    history = kube1.succeed("jq -er .receipt_a.managedWarmQueue.wireHistory /tmp/boot.json").strip()
    recoveries = RecoveryBook(history, "eks-fleet-receiver")

    def recover(lane, tid):
        rec_profile = kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_PUB={shlex.quote(cache_pub)} render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" in f.recoveryConfig {{"
            f" receipt = b.receipt_{lane};"
            f" cacheBucket = \"{GARAGE_BUCKET}\";"
            f" region = \"{GARAGE_REGION}\";"
            f" cacheEndpoint = \"http://infra:{GARAGE_PORT}\";"
            f" compression = \"none\";"
            f" trustedPublicKey = builtins.getEnv \"HYDRA_PUB\";"
            f" directory = \"/tmp/recovery\";"
            f"}}'"
        )
        rec_out = run_helper(
            f"hydra-recover-{lane}",
            ["recover-cache", tid],
            stdin_data=rec_profile,
            sa="hydra-cache-reader",
            root=True,
            extra_vols=[{
                "name": "s3-reader",
                "secret": {
                    "secretName": "hydra-cache-reader-credentials",
                    "defaultMode": 256,
                    "items": [{"key": "credentials", "path": "credentials"}],
                },
            }],
            extra_mounts=[{"name": "s3-reader", "mountPath": "/run/hydra/s3-reader", "readOnly": True}],
            extra_env=[
                {"name": "AWS_SHARED_CREDENTIALS_FILE", "value": "/run/hydra/s3-reader/credentials"},
                {"name": "AWS_CONFIG_FILE", "value": "/dev/null"},
                {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
            ],
        )
        return recoveries.record(lane, tid, confirmed_recovery(rec_out), directory="/tmp/recovery")

    # Same read-only SQL and transport as inspect-assignment. In particular,
    # the scheduler runs non-root and has only the control service file.
    inspection = ${builtins.toJSON (builtins.readFile ./inspect-assignment.sh)}
    kube1.succeed("cat >/tmp/inspect-assignment.sh <<'INSPECT'\n" + inspection + "INSPECT")

    def inspect_grants(request, key, operation, state='pending'):
        reply = json.loads(kube1.succeed(
            f"{k} exec -i deployment/coordinator -c scheduler -- /bin/bash -s -- {request.lane} "
            f"{shlex.quote(request.trigger_id)} < /tmp/inspect-assignment.sh"))
        assert reply['lane'] == request.lane and reply['trigger'] == request.trigger_id, reply
        assert reply['invocation'] == str(request.run_id) and reply['request'] == str(key), reply
        assert reply['state'] == state and reply['generation'] == '0' and reply['winning'] == str(operation), reply
        return [g for g in reply['assignments'] if g['assignment'] is not None]

  ''
  + (
    if elastic then
      builtins.readFile ./k3s-controls.py
    else if load then
      let
        layout = import ./pools.nix {
          inherit lib;
          pools = builderPools;
        };
      in
      "expected_slots = ${builtins.toJSON layout.slots}\n" + builtins.readFile ./k3s-load.py
    else
      ''
        ${builtins.readFile ./retirement.py}
        ${builtins.readFile ./claim-race.py}
        uid_a, uid_b = uids["worker-a"], uids["worker-b"]
        with subtest("Trigger concurrent demo/a + demo/b burst from 0 replicas across both workers"):
            kube1.succeed("k3s kubectl cordon kube4")
            burst = [DemoRun(gateway, lane, f"k3s-burst-{lane}") for lane in ("a", "b")]

            # Wait for scaler (real RBAC) to wake BOTH worker-a (kube3) and worker-b (kube4) from 0 -> 1.
            try:
                wait_for_activation(uids)
                with subtest("Make a no-show decision, observe the late Pod build before retirement"):
                    kube1.wait_until_succeeds(f"{k} get pod -l hydra.io/worker=worker-b -o name | grep -q .", timeout=timedelta(seconds=60))
                    kube1.wait_until_succeeds(f"{k} get pod -l hydra.io/worker=worker-a -o wide | grep kube3", timeout=timedelta(seconds=60))
                    witnessed, late, fenced, live, original_job = stale_unused_decision(burst)
                kube1.wait_until_succeeds(
                    f"test \"$({k} get pod -l hydra.io/worker=worker-a -o jsonpath='{{.items[0].spec.nodeName}}')\" = kube3 && "
                    f"test \"$({k} get pod -l hydra.io/worker=worker-b -o jsonpath='{{.items[0].spec.nodeName}}')\" = kube4",
                    timeout=timedelta(seconds=120),
                )
            except Exception:
                diag = kube1.execute(
                    f"{k} get deploy,pods -o wide; "
                    f"echo '=== SCALER ==='; {k} logs -l app.kubernetes.io/name=scaler --tail=50; "
                    f"echo '=== WORKERS ==='; {k} logs -l hydra.io/autoscale=true --tail=20; "
                    f"echo '=== COORD ==='; {k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=50; "
                    f"echo '=== EVAL ==='; {k} logs -l app.kubernetes.io/name=eval-a --tail=30; {k} logs -l app.kubernetes.io/name=eval-b --tail=30"
                )[1]
                raise AssertionError(f"Activation or late-claim check failed:\n{diag}")

            # Reinstall preflight must not reset replicas, rewrite rosters or
            # replace workers while reservations are outstanding.
            def worker_state():
                deps = json.loads(kube1.succeed(f"{k} get deployments -l hydra.io/autoscale=true -o json"))
                return {d["metadata"]["name"]: (d["metadata"]["uid"], d["spec"]["replicas"]) for d in deps["items"]}

            active = {"worker-a": (uid_a, 1), "worker-b": (uid_b, 1)}
            assert worker_state() == active
            kube1.succeed(
                f"{k} create secret generic hydra-postgres-bootstrap "
                f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={TLS_CA}"
            )
            status, msg = kube1.execute("install-probe stage 2>&1")
            assert status and "Roster-only staging requires" in msg, (status, msg)
            kube1.succeed("install-probe repeat")
            assert json.loads(kube1.succeed(f"cat {pinned_uids}")) == {"worker-a": uid_a, "worker-b": uid_b}
            refusal = kube1.fail("install-probe change-worker 2>&1")
            assert "before changing its template" in refusal, refusal
            kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")
            kube1.succeed(f"cmp /tmp/boot.json {receipts}")
            assert worker_state() == active

            with subtest("Terminate the exact fenced Pod while its original build is still running"):
                interrupt_before_join(fenced, live, original_job)

            # Both requests must publish, but only the peer may use its first grant.
            def observe(run):
                try:
                    return run.wait(300)
                except Exception:
                    print(kube1.execute(
                        f"{k} get pods -o wide; "
                        f"{k} logs -l hydra.io/autoscale=true --tail=60; "
                        f"{k} logs -l app.kubernetes.io/name=coordinator --all-containers --tail=40"
                    )[1])
                    raise

            [peer] = [r for r in burst if r is not late]
            observe(peer)
            with subtest("Recover the original request only after the late Pod demonstrably terminates"):
                recover_fenced_worker(witnessed, late, fenced, live, peer)
            observe(late)
            out_a, out_b = (r.output for r in burst)
            assert out_a and out_b
            assert out_a != out_b
            for run in burst:
                run.replay()

        with subtest("Verify Garage S3 access controls and cold recover-cache with read-only receiver credentials"):
            narinfo_a = out_a[len("/nix/store/"):len("/nix/store/") + 32] + ".narinfo"
            infra.succeed(f"hydra-k3s-garage check-anonymous {shlex.quote(narinfo_a)}")
            infra.succeed("hydra-k3s-garage check-receiver-write")

            for run in burst:
                run.recover(recover)

            settled_fleet(infra, burst, None, recoveries=recoveries, reassigned=late.run_id, physical=witnessed, prefixes='a')

        with subtest("Verify scaler scales both workers back down to 0 replicas after idle grace period"):
            kube1.wait_until_succeeds(
                f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 0 && "
                f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 0",
                timeout=timedelta(seconds=120),
            )
            check_clients(initial_clients)

        with subtest("Update the drained templates without losing the scaler's activation fence"):
            # Desired replicas reach zero before the 60-second termination grace
            # period ends. Require an actual empty list, not a failed API call.
            kube1.wait_until_succeeds(
                f"{k} get pods -l hydra.io/autoscale=true -o json | jq -e '.items == []'",
                timeout=timedelta(seconds=120),
            )
            kube1.succeed(
                f"{k} create secret generic hydra-postgres-bootstrap "
                f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={TLS_CA}"
            )
            kube1.succeed("install-probe update-cold")
            after = json.loads(kube1.succeed(f"{k} get deployments -l hydra.io/autoscale=true -o json"))
            for worker in after["items"]:
                template = worker["spec"]["template"]["metadata"]
                assert template["annotations"]["test/update"] == "done"
                assert template["labels"]["hydra.io/activation"] == worker["metadata"]["labels"]["hydra.io/activation"]
            assert worker_state() == {"worker-a": (uid_a, 0), "worker-b": (uid_b, 0)}
            kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")

        with subtest("Reschedule all Hydra services and roll coordinators on one service node"):
            survivors = lose_service_node()

        with subtest("Verify killed eval-a -> eval-b automatic assignment-1 rescue, cold worker realization, and S3 recover-cache"):
            # eval-a and its successor may now share a node and its hostPath. Delay
            # only the first evaluator; its emptyDir disappears with the Pod.
            kube1.succeed(f"{k} exec deployment/eval-a -c evaluator -- /bin/touch /tmp/slow-eval-a")
            # A recorded successor alone is not proof that the other evaluator
            # emitted a matching prefix. Compare the raw reports from the new
            # attempts; the earlier burst already populated both journals.
            before = {lane: initial_reports(infra, lane) for lane in ("a", "b")}
            loss = DemoRun(gateway, "a", "k3s-eval-loss-a", force=True)
            run_loss = loss.run_id
            assert run_loss != burst[0].run_id
            # A newer run is now present. A latest-only client must fail this check.
            assert burst[0].read()["builds"][0]["reportedPath"] == out_a

            def wait_prefix(last):
                status, out = infra.execute(
                    f"su - postgres -c \"psql -d ledger_a -tAc 'SELECT count(*) FROM hydra_resource_reserved.report_cursor WHERE request_id = {run_loss} AND frontier >= 1 AND total IS NULL;'\""
                )
                ok = status == 0 and out.strip().isdigit() and int(out.strip()) >= 1
                if last and not ok:
                    diag = kube1.execute(
                        f"{k} logs -l app.kubernetes.io/name=eval-a --tail=40; "
                        f"{k} logs -l app.kubernetes.io/name=coordinator -c reconciler-a --tail=40"
                    )[1]
                    raise AssertionError(
                        f"report_cursor prefix not ingested for run_loss={run_loss}: status={status} out={out!r}\n{diag}"
                    )
                return ok

            retry(wait_prefix, timeout=timedelta(seconds=60))

            # Both evaluators now share a host. Target only the exact running
            # container, then keep its Deployment down until after recovery.
            def evaluator_id(lane):
                cid = kube1.succeed(
                    f"{k} get pods -l app.kubernetes.io/name=eval-{lane} -o json | "
                    "jq -er '[.items[] | select(.metadata.deletionTimestamp == null) | "
                    ".status.containerStatuses[] | select(.name == \"evaluator\" and .ready) | .containerID] | "
                    "select(length == 1) | .[0] | ltrimstr(\"containerd://\")'"
                ).strip()
                assert re.fullmatch(r"[0-9a-f]{64}", cid), cid
                return cid

            original, successor = evaluator_id("a"), evaluator_id("b")
            assert original != successor
            victim = evaluator_victim(original, loss)
            kube1.succeed(
                f"k3s ctr --namespace k8s.io tasks kill --signal SIGKILL {original} && "
                f"{k} scale deployment/eval-a --replicas=0"
            )
            kube1.wait_until_succeeds(
                f"{k} get pods -l app.kubernetes.io/name=eval-a -o json | jq -e '.items == []'",
                timeout=timedelta(seconds=120),
            )
            assert evaluator_id("b") == successor

            def wait_successor(last):
                status, out = infra.execute(
                    f"su - postgres -c \"psql -d ledger_a -tAc 'SELECT count(*) FROM hydra_resource_reserved.report_successors WHERE request_id = {run_loss};'\""
                )
                ok = status == 0 and out.strip().isdigit() and int(out.strip()) >= 1
                if last and not ok:
                    diag = kube1.execute(
                        f"{k} logs -l app.kubernetes.io/name=eval-b --tail=40; "
                        f"{k} logs -l app.kubernetes.io/name=coordinator -c reconciler-a --tail=40"
                    )[1]
                    raise AssertionError(
                        f"report_successors did not record rescue for run_loss={run_loss}: status={status} out={out!r}\n{diag}"
                    )
                return ok

            retry(wait_successor, timeout=timedelta(seconds=60))

            retry(lambda last: compare_reports(infra, before, last), timeout=timedelta(seconds=60))
            # Require a terminal evaluation before restoring the primary.
            observe_rescued_build(loss, witnessed)
            assert observe(loss) == out_a
            loss.replay()
            loss.recover(recover)
            settled = settled_fleet(infra, [*burst, loss], loss.run_id, recoveries=recoveries, reassigned=late.run_id, prefixes='a', physical=witnessed)
            assert evaluator_id("b") == successor

            settled = retire_evaluator(victim, loss)
            assert settled == settled_fleet(infra, [*burst, loss], loss.run_id, recoveries=recoveries, reassigned=late.run_id, prefixes='a', physical=witnessed)
            kube1.succeed(f"{k} scale deployment/eval-a --replicas=1")
            rollout("eval-a", 120)

            kube1.wait_until_succeeds(
                f"test \"$({k} get deployment worker-a -o jsonpath='{{.spec.replicas}}')\" = 0 && "
                f"test \"$({k} get deployment worker-b -o jsonpath='{{.spec.replicas}}')\" = 0",
                timeout=timedelta(seconds=120),
            )
            # Returning the old evaluator must not reselect the old attempt,
            # redeliver a child, or rewrite an assignment or success receipt.
            assert evaluator_id("a") != original and evaluator_id("b") == successor
            loss.replay()
            assert loss.wait(30) == out_a
            assert settled == settled_fleet(infra, [*burst, loss], loss.run_id, recoveries=recoveries, reassigned=late.run_id, prefixes='a', physical=witnessed)
            check_clients(survivors)

        with subtest("Recover a fenced build after whole-action join without claiming worker loss"):
            joined, before_join_replan = recover_joined_worker(witnessed, settled)
            assert observe(joined) == out_b
            all_runs = [*burst, loss, joined]
            for history_run in all_runs:
                history_run.replay()
                expected_output = history_run.output
                assert history_run.wait(30) == expected_output
            joined.recover(recover)
            kube1.wait_until_succeeds(
                f"{k} get pods -l hydra.io/autoscale=true -o json | jq -e '.items == []'",
                timeout=timedelta(seconds=150),
            )
            assert worker_state() == {"worker-a": (uid_a, 0), "worker-b": (uid_b, 0)}
            final = settled_fleet(infra, all_runs, loss.run_id, recoveries=recoveries, reassigned=late.run_id, joined=joined.run_id,
                                  prefixes='a', physical=witnessed)
            assert final["lanes"] == before_join_replan["lanes"] and final["children"] == before_join_replan["children"]
            assert [row for row in final["builds"] if row[0] != witnessed[joined.run_id, 0].request] == settled["builds"]
            check_clients(survivors)
      ''
  );
}
