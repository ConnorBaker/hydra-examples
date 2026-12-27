{
  pkgs,
  system,
  config,
  lib,
  hydra,
  appsPkg,
  commands,
  source,
  fixtures,
  eksFleet,
}:
let
  inherit (commands) ec2Python ec2Preflight;
  linux = system == "x86_64-linux";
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
  capacity-election = import ../tests/ec2/coordination.nix { inherit pkgs; };
  distributed-ec2 =
    pkgs.runCommand "hydra-distributed-ec2-tests" { nativeBuildInputs = [ pkgs.openssh ]; }
      ''
        export PYTHONPATH=${../modules/ec2}:${../examples/managed-ec2}:${../modules/hydra}
        ${
          pkgs.python3.withPackages (p: [ p.aiohttp ])
        }/bin/python3 -B -m unittest discover -vs ${../tests/ec2} -p test_distributed.py
        ${pkgs.python3}/bin/python3 -B ${../tests/ec2/test_service_pool.py} -v
        ${pkgs.python3}/bin/python3 -B ${../tests/ec2/test_ssh_transport.py} -v
        ${pkgs.python3}/bin/python3 -B ${../tests/ec2/test_cli.py} -v
        ${
          pkgs.python3.withPackages (p: [ p.psycopg2 ])
        }/bin/python3 -B -m unittest discover -vs ${../tests/ec2} -p 'test_*activation*.py'
        touch "$out"
      '';
  static-operator = pkgs.runCommand "hydra-static-operator-tests" { } ''
    export PYTHONPATH=${../modules/ec2}
    ${pkgs.python3}/bin/python3 -B ${../tests/ec2/test_operator.py} -v
    touch "$out"
  '';
  ec2-lifecycle =
    let
      pools =
        (builtins.fromJSON (builtins.readFile ../examples/eks-fleet/load.tfvars.json)).builder_pools;
      roster = import ../examples/eks-fleet/pools.nix { inherit lib pools; };
    in
    pkgs.runCommand "hydra-ec2-lifecycle-model"
      { LIFECYCLE = builtins.toJSON { inherit pools roster; }; }
      ''
        export AWS_EC2_METADATA_DISABLED=true PYTHONDONTWRITEBYTECODE=1
        export PYTHONPATH=${../modules/ec2}
        ${ec2Python}/bin/python3 -m unittest discover -vs ${../tests/ec2} -p test_lifecycle.py
        touch "$out"
      '';
  ec2-termination = pkgs.runCommand "hydra-ec2-termination" { } ''
    export AWS_EC2_METADATA_DISABLED=true PYTHONDONTWRITEBYTECODE=1
    export PYTHONPATH=${../modules/ec2}
    export SIMULATE_FILE=${../tests/systemd-fleet/provider.py}
    ${ec2Python}/bin/python3 -m unittest discover -vs ${../tests/ec2} -p test_termination.py
    ${lib.getExe ec2Preflight} --help
    touch "$out"
  '';
  lambda-trigger = pkgs.runCommand "hydra-lambda-trigger" { nativeBuildInputs = [ pkgs.python3 ]; } ''
    export PYTHONPATH=${../examples/managed-ec2}:${../modules/hydra}
    python3 -B ${../tests/ec2/test_delivery_handler.py}
    touch "$out"
  '';
  apps-shellcheck = pkgs.runCommand "hydra-apps-shellcheck" { nativeBuildInputs = [ pkgs.jq ]; } ''
    test -x ${lib.getExe appsPkg.deployEksFleet}
    test -x ${lib.getExe appsPkg.deployEc2}
    test -x ${lib.getExe appsPkg.testTerraform}
    grep -Fq -- '--rm -i --quiet' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'realpath -m' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq '53a7e45c346626b9d0ff026f3aca9835b67f5abf95afbb9ef1318027ed528779' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'readonly EKS_FILES=${appsPkg.deployEksFleet.eksFiles}' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'source "$EKS_FILES/helper.sh"' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'stdin: $si, stdinOnce: $si' ${appsPkg.deployEksFleet.eksFiles}/helper.sh
    grep -Fq 'name=hydra-postgres-$role' ${lib.getExe appsPkg.deployEksFleet}
    touch "$out"
  '';
}
// lib.optionalAttrs linux fixtures.checks
// lib.optionalAttrs linux {
  # This actuator consumes the x86_64 PostgreSQL workload below.
  ec2-actuator = import ../tests/ec2/elected.nix {
    inherit pkgs;
    workload = config.checks.eks-fleet-postgres-load;
  };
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
        python3 -B -m unittest discover -s tests/acceptance
        ruff check --isolated --no-cache --select F821 tests
        shellcheck -x tests/eks/credentials-test.sh tests/fleet/{staging,garage}.sh
        touch "$out"
      '';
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
  fleet-contracts = import ../tests/contracts {
    inherit pkgs;
    inherit (config) apps;
  };
  fixture-bridge = import ../tests/fleet/fixture-test.nix {
    inherit pkgs hydra;
  };
  bootstrap-contract =
    pkgs.runCommand "hydra-bootstrap-contract"
      {
        nativeBuildInputs = [
          pkgs.postgresql
          pkgs.python3
        ];
      }
      ''
        timeout 90 python3 -IB ${../tests/ec2/bootstrap_contract.py} \
          ${appsPkg.staticOperator.bootstrap} ${appsPkg.fleetOperator.bootstrap} \
          ${../modules/hydra/bootstrap-rds.sql}
        touch "$out"
      '';
  input-staging = import ../tests/fleet/staging.nix { inherit hydra pkgs; };
  grouped-patroni = import ../tests/ec2/patroni.nix { inherit hydra pkgs; };
  replay-guard = import ../tests/ec2/replay.nix { inherit hydra pkgs; };
  eks-fleet-credentials = import ../tests/eks/credentials-test.nix {
    inherit pkgs;
    inherit (appsPkg) deployEksFleet;
  };
  # Identity and routing controls; the live drain VM is opt-in.
  listener-retirement = pkgs.runCommand "hydra-listener-retirement-controls" { } ''
    export PYTHONPATH=${../modules/evaluator-surge}:${../modules/ec2}
    ${pkgs.python3}/bin/python3 -B -m unittest discover -vs ${../tests/probes/scale-in}
    touch "$out"
  '';
  descriptor-wire =
    let
      codec = hydra.packages.${system}.hydra-lean-runtime.interpreterFor [
        "services/evaluation-reconciler-postgres/HydraEvaluationReconcilerPostgresMain.lean"
      ];
    in
    pkgs.runCommand "hydra-descriptor-wire" { } ''
      ${codec}/bin/hydra-lean --run ${../tests/fleet/Descriptor.lean} > "$out"
      cat "$out"
    '';
  eks-fleet-config = import ../tests/eks/config.nix {
    inherit
      lib
      pkgs
      eksFleet
      appsPkg
      ;
  };
}
