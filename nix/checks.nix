{
  pkgs,
  system,
  config,
  lib,
  hydra,
  appsPkg,
  commands,
  source,
  eksFleet,
}:
let
  # Keep the named targets independently runnable, with only their own dependencies.
  vmTests =
    name: modules:
    pkgs.runCommand "hydra-${name}"
      {
        PYTHONPATH = "${../tests/ec2}:${../modules/ec2}:${../modules/hydra}";
      }
      ''
        ${pkgs.python3}/bin/python3 -BPs -m unittest -v ${modules}
        touch "$out"
      '';
  x86 = system == "x86_64-linux";
  # The release trial and the pure contract must use exactly the same inputs.
  repo = {
    inputs = {
      inherit hydra;
      nixpkgs = { inherit lib; };
    };
    outPath = source;
    lib = { inherit eksFleet; };
  };
  base = import ../tests/baseline/projection.nix repo;
  render = plan: import ../tests/baseline/profiles.nix { inherit repo base plan; };

in
{
  terraform-lint = pkgs.runCommand "hydra-terraform-lint" { nativeBuildInputs = [ pkgs.tflint ]; } ''
    (cd ${source} && tflint --recursive --config "$PWD/.tflint.hcl")
    touch "$out"
  '';
  nix-lint = pkgs.runCommand "hydra-nix-lint" { nativeBuildInputs = [ pkgs.statix ]; } ''
    statix check ${source}
    touch "$out"
  '';
  ec2-receiver = pkgs.runCommand "hydra-ec2-independent-receiver" { } ''
    export PYTHONPATH=${../modules/ec2}:${../modules/hydra}:${../examples/ec2-receiver}:${../tests/ec2}
    ${pkgs.python3}/bin/python3 -BPs -m unittest -v test_receiver test_canary
    touch "$out"
  '';
  static-checkpoints = pkgs.runCommand "hydra-static-checkpoints" { } ''
    export PYTHONPATH=${../modules/nixos}
    ${pkgs.python3}/bin/python3 -B ${../tests/systemd-fleet/test_install.py} -v
    touch "$out"
  '';
  capacity-election = import ../tests/ec2/coordination.nix {
    inherit pkgs;
    inherit (appsPkg.fleetOperator) bootstrap;
  };
  distributed-ec2 =
    pkgs.runCommand "hydra-distributed-ec2-tests" { nativeBuildInputs = [ pkgs.openssh ]; }
      ''
        export PYTHONPATH=${../modules/ec2}:${../modules/hydra}:${../tests/ec2}
        ${pkgs.python3.withPackages (p: [ p.aiohttp ])}/bin/python3 -BPs -m unittest -v \
          test_distributed test_ssh_transport test_cli
        touch "$out"
      '';
  static-operator = vmTests "static-operator-tests" "test_operator";
  ec2-lifecycle = vmTests "ec2-lifecycle" "test_lifecycle";
  ec2-termination = pkgs.runCommand "hydra-ec2-termination" { } ''
    export AWS_EC2_METADATA_DISABLED=true PYTHONPATH=${../modules/ec2}:${../tests/ec2}
    ${commands.ec2Python}/bin/python3 -BPs -m unittest -v test_termination
    ${lib.getExe commands.ec2Preflight} --help
    touch "$out"
  '';
  lambda-trigger = pkgs.runCommand "hydra-lambda-trigger" { } ''
    export SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt
    export PYTHONPATH=${../examples/managed-ec2}:${../modules/hydra}:${../tests/ec2}
    ${pkgs.python3}/bin/python3 -BPs -m unittest -v test_delivery_handler test_cloud_delivery
    touch "$out"
  '';
  delivery-job =
    let
      job = import ./delivery.nix {
        inherit pkgs;
        image = true;
        executableOnly = true;
      };
    in
    pkgs.runCommand "hydra-delivery-job" { } ''
      cmd=${job}/bin/cloud-delivery-job
      if env -i "$cmd" 2>reason; then exit 1; fi
      grep -Fx 'Unconfirmed delivery (KeyError)' reason
      if env -i DELIVERY_JSON='{"provider":"azure"}' "$cmd" 2>reason; then exit 1; fi
      grep -Fx 'Unconfirmed delivery (ValueError)' reason
      if env -i DELIVERY_JSON='{"provider":"gcp"}' GATEWAY_CA_PEM=bad "$cmd" 2>reason; then exit 1; fi
      grep -Fx 'Unconfirmed delivery (SSLError)' reason
      touch "$out"
    '';
  native-cache =
    let
      cache = import ../modules/hydra/native-cache.nix { inherit pkgs; };
    in
    pkgs.runCommand "hydra-native-cache" { PYTHONPATH = "${../modules/hydra}:${../tests/ec2}"; } ''
      ${lib.getExe cache} --help
      ${cache.python}/bin/python3 -BPs -m unittest -v test_native_cache
      touch "$out"
    '';
  apps-shellcheck = pkgs.runCommand "hydra-apps-shellcheck" { nativeBuildInputs = [ pkgs.jq ]; } ''
    test -x ${lib.getExe appsPkg.deployEksFleet}
    test -x ${lib.getExe appsPkg.deployEc2}
    test -x ${lib.getExe appsPkg.testTerraform}
    test ! -d ${appsPkg.deployEc2.vmSource}/tests
    test ! -d ${appsPkg.deployEc2.vmSource}/examples
    # The operator contract exercises the actual helper argv, stdin and Secret mounts.
    bash -n ${appsPkg.deployEksFleet.eksFiles}/helper.sh
    grep -Fq 'realpath -m' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq '53a7e45c346626b9d0ff026f3aca9835b67f5abf95afbb9ef1318027ed528779' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'readonly EKS_FILES=${appsPkg.deployEksFleet.eksFiles}' ${lib.getExe appsPkg.deployEksFleet}
    bash -n ${appsPkg.deployEksFleet.eksFiles}/deploy.sh
    touch "$out"
  '';
}
// lib.optionalAttrs (lib.hasSuffix "-linux" system) {
  recipe-contract =
    assert import ../tests/maintenance.nix {
      inherit lib;
      inherit (hydra.lib) groupedPostgres;
    };
    assert import ../tests/workload.nix { inherit pkgs hydra; };
    pkgs.runCommand "hydra-recipe-contract" { } ''
      test -x ${lib.getExe (import ./release.nix { inherit pkgs; })}
      PATH=${lib.makeBinPath [ pkgs.jq ]}:$PATH bash ${../tests/results.sh} ${../tests/results.jq}
      touch "$out"
    '';
  architecture =
    pkgs.runCommand "hydra-architecture"
      {
        nativeBuildInputs = with pkgs; [
          python3
          nix
          ruff
          shellcheck-minimal
        ];
      }
      ''
        cd ${source}
        export RAYON_NUM_THREADS=1
        python3 -IB tests/architecture.py
        ruff check --isolated --no-cache --select F821 tests
        shellcheck -x tests/eks/credentials-test.sh tests/fleet/garage.sh
        touch "$out"
      '';
  fleet-contracts = import ../tests/contracts {
    profiles = render null;
    inherit pkgs hydra;
    inherit (config) apps;
  };
  bootstrap-contract =
    pkgs.runCommand "hydra-bootstrap-contract"
      {
        nativeBuildInputs = [
          pkgs.postgresql
          pkgs.postgresqlTestHook
          pkgs.python3
        ];
        PGUSER = "postgres";
        PGDATABASE = "postgres";
        postgresqlTestSetupCommands = ":";
      }
      ''
        runHook preCheck
        timeout 90 python3 -IB ${../tests/ec2/bootstrap_contract.py} \
          ${appsPkg.fleetOperator.bootstrap} ${hydra.lib.fleetReceiverGrants}
        runHook postCheck
        touch "$out"
      '';
  delivery-units = import ../tests/ec2/delivery.nix {
    inherit pkgs;
    delivery = import ./delivery.nix { inherit pkgs; };
  };
  kubernetes-releases = import ../tests/eks/release.nix {
    inherit pkgs hydra render;
    inherit (appsPkg.deployEksFleet) eksFiles;
  };
  eks-fleet-credentials = import ../tests/eks/credentials-test.nix {
    inherit pkgs hydra;
    inherit (appsPkg) deployEksFleet;
  };
  eks-fleet-config = import ../tests/eks/config.nix {
    inherit
      hydra
      pkgs
      eksFleet
      base
      ;
    inherit (appsPkg) smoke;
    profiles = render null;
  };
}
// lib.optionalAttrs x86 {
  # The guide checks the named x86_64 targets, including images and guests.
  documentation =
    pkgs.runCommand "hydra-guides"
      {
        nativeBuildInputs = [
          pkgs.nix
          pkgs.cacert # Lychee initializes its HTTP client even in --offline mode.
          pkgs.lychee
          pkgs.shfmt
          (pkgs.python3.withPackages (p: [ p.markdown-it-py ]))
        ];
        targets = builtins.toJSON (
          builtins.mapAttrs (_: builtins.attrNames) {
            inherit (config) apps checks packages;
          }
        );
      }
      ''
        export HOME=$TMPDIR NIX_CONFIG='store = dummy://' RAYON_NUM_THREADS=1 TOKIO_WORKER_THREADS=1
        cd ${source}
        python3 -IB tests/guides.py "$targets"
        touch "$out"
      '';
  grouped-patroni = import ../tests/ec2/patroni.nix { inherit hydra pkgs; };
  systemd-fleet = import ../tests/systemd-fleet { inherit hydra pkgs; };
  eks-fleet-k3s = import ../tests/eks/k3s-test.nix {
    inherit pkgs hydra eksFleet;
    inherit (appsPkg) deployEksFleet;
    eksFleetImage = config.packages.eks-fleet-image;
    eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
  };
}
