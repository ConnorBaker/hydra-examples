{
  pkgs,
  system,
  config,
  lib,
  hydra,
  nixpkgs,
  appsPkg,
  commands,
  source,
  fixtures,
  mkEc2Fleet,
  nixosHaFixture,
  eksFleet,
}:
let
  inherit (commands) ec2Python ec2Preflight;
  inherit (fixtures) postgres systemd k3s;
  inherit (fixtures) previousTransfer legacyTransfer historyHandover;
in
{
  terraform-lint = pkgs.runCommand "hydra-terraform-lint" { nativeBuildInputs = [ pkgs.tflint ]; } ''
    mkdir -p modules; cp -r ${../modules/terraform} modules/terraform
    cp -r ${../examples} examples
    tflint --recursive --config ${../.tflint.hcl}
    touch "$out"
  '';
  nix-lint = pkgs.runCommand "hydra-nix-lint" { nativeBuildInputs = [ pkgs.statix ]; } ''
    statix check ${source}
    touch "$out"
  '';
  static-checkpoints = pkgs.runCommand "hydra-static-checkpoints" { } ''
    export PYTHONPATH=${../modules/nixos}
    ${pkgs.python3}/bin/python3 -B ${../tests/systemd-fleet/test_install.py} -v
    touch "$out"
  '';
  capacity-election = import ../tests/ec2/coordination.nix { inherit pkgs; };
  distributed-ec2 = pkgs.runCommand "hydra-distributed-ec2-tests" { } ''
    export PYTHONPATH=${../modules/ec2}:${../examples/managed-ec2}:${../examples/managed-ec2/lambda}:${../modules/hydra}
    ${
      pkgs.python3.withPackages (p: [ p.aiohttp ])
    }/bin/python3 -B -m unittest discover -vs ${../tests/ec2} -p test_distributed.py
    ${pkgs.python3}/bin/python3 -B ${../tests/ec2/test_service_pool.py} -v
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
  ec2-actuator = import ../tests/ec2/elected.nix {
    inherit pkgs;
    workload = config.checks.eks-fleet-postgres-load;
  };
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
    export PYTHONDONTWRITEBYTECODE=1
    python3 -m unittest discover -s ${../examples/managed-ec2/lambda}
    touch "$out"
  '';
  apps-shellcheck = pkgs.runCommand "hydra-apps-shellcheck" { nativeBuildInputs = [ pkgs.jq ]; } ''
    test -x ${lib.getExe appsPkg.deployEksFleet}
    test -x ${lib.getExe appsPkg.deployEc2}
    test -x ${lib.getExe appsPkg.testTerraform}
    grep -Fq 'fleet.''${builtins.getEnv "HYDRA_HOST"}' ${lib.getExe appsPkg.deployEc2}
    grep -Fq -- '--rm -i --quiet' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'realpath -m' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq '53a7e45c346626b9d0ff026f3aca9835b67f5abf95afbb9ef1318027ed528779' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'readonly EKS_FILES=${appsPkg.deployEksFleet.eksFiles}' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'source "$EKS_FILES/helper.sh"' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'stdin: $si, stdinOnce: $si' ${appsPkg.deployEksFleet.eksFiles}/helper.sh
    grep -Fq 'name=hydra-postgres-$role' ${lib.getExe appsPkg.deployEksFleet}
    grep -Fq 'ec2-smoke-' ${lib.getExe appsPkg.deployEc2}
    bash ${../tests/ec2/fixed-smoke.sh} ${lib.getExe appsPkg.deployEc2}
    touch "$out"
  '';
}
// lib.optionalAttrs (system == "x86_64-linux") {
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
  documentation = import ../tests/docs {
    inherit pkgs;
    src = source;
    targets = builtins.mapAttrs (_: builtins.attrNames) { inherit (config) apps checks packages; };
  };
  fleet-contracts = import ../tests/contracts { inherit pkgs appsPkg; };
  fixture-bridge = import ../tests/fleet/fixture-test.nix {
    inherit pkgs hydra;
    inherit (fixtures) fixedHydra;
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
  builder-cache = import ../modules/nixos/cache-publisher/test.nix { inherit hydra pkgs; };
  grouped-patroni = import ../tests/ec2/patroni.nix { inherit hydra pkgs; };
  replay-guard = import ../tests/ec2/replay.nix { inherit hydra pkgs; };
  systemd-fleet = systemd { inherit hydra pkgs; };
  eks-fleet-credentials = import ../tests/eks/credentials-test.nix {
    inherit pkgs;
    inherit (appsPkg) deployEksFleet;
  };
  # Offline identity and routing controls only. The opt-in VM in
  # tests/upstream-recovery uses a different Hydra, never the pin.
  listener-retirement = pkgs.runCommand "hydra-listener-retirement-controls" { } ''
    export PYTHONPATH=${../modules/evaluator-surge}:${../modules/ec2}
    ${pkgs.python3}/bin/python3 -B -m unittest discover -vs ${../tests/upstream-recovery/scale-in}
    touch "$out"
  '';
  shared-evaluation = postgres {
    inherit hydra pkgs;
    sharedEvaluation = true;
  };
  postgres-client = postgres {
    inherit hydra pkgs;
    clientProbe = true;
  };
  eks-fleet-postgres-load = postgres {
    inherit hydra pkgs;
    load = true;
  };
  registration-guard = previousTransfer false false;
  legacy-unmatched = legacyTransfer "unmatched";
  legacy-conflict = legacyTransfer "conflict";
  # Alias the packages so flake check enforces the same contracts,
  # including exact read-only refusal of both installed v1 pairs.
  inherit (config.packages)
    evaluator-transition
    evaluator-transition-legacy
    evaluator-prestart
    evaluator-repair-only
    historical-reads
    parallel-unmatched
    parallel-conflict
    roster-cold
    roster-held
    roster-held-zero
    roster-retry
    roster-revisit
    roster-revisit-zero
    ;
  # Characterize bounded safety, not continuous availability.
  evaluator-outage-safety = postgres {
    inherit hydra pkgs;
    outage = true;
  };
  history-upgrade = historyHandover false;
  history-upgrade-shared = historyHandover true;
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
  claim-fence = postgres {
    inherit hydra pkgs;
    entryProbe = true;
  };
  fallback-race = postgres {
    inherit hydra pkgs;
    fallbackProbe = true;
  };
  roster-expansion = postgres {
    inherit hydra pkgs;
    expansionProbe = true;
  };
  reverse-succession = postgres {
    inherit hydra pkgs;
    reverse = "current";
  };
  late-evaluator = postgres {
    inherit hydra pkgs;
    reverse = "late";
  };
  reverse-capacity-control = postgres {
    inherit hydra pkgs;
    reverse = "legacy";
  };
  eks-fleet-postgres = postgres {
    inherit hydra pkgs;
    inherit (appsPkg) smoke;
  };
  eks-fleet-k3s = k3s {
    inherit hydra nixpkgs pkgs;
    inherit (appsPkg) deployEksFleet;
    eksFleetImage = config.packages.eks-fleet-image;
    eksFleetWorkerImage = config.packages.eks-fleet-worker-image;
  };
  ec2-config = import ../tests/ec2/config.nix {
    inherit
      hydra
      system
      mkEc2Fleet
      nixosHaFixture
      pkgs
      ;
  };
  eks-fleet-config = import ../tests/eks/config.nix {
    inherit
      lib
      pkgs
      eksFleet
      appsPkg
      ;
  };
}
