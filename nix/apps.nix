{
  pkgs,
  source,
  hydra,
  workload ? null,
}:
let
  inherit (hydra.lib)
    groupedPostgres
    groupedKubernetes
    groupedChart
    groupedJSON
    ;
  inherit (pkgs) lib;
  # EC2 queries embed a quoted Nix string inside a shell argument.
  flakeLiteral = src: lib.escapeShellArg (lib.strings.escapeNixString src);
  # The VM operator evaluates only the two public inventory constructors and
  # their NixOS systems. Do not ship checks, guides or other providers' plans.
  vmSource = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ../flake.nix
      ../flake.lock
      ../modules/ec2
      ../modules/nixos
      ../modules/hydra
    ];
  };
  fleetOperator = import ../modules/ec2/static-operator.nix {
    inherit pkgs hydra workload;
    fleetSource = vmSource;
  };
  inherit
    (import ./eks-renderer.nix {
      inherit
        lib
        groupedPostgres
        groupedKubernetes
        workload
        ;
    })
    renderer
    ;
  # Only include the operator client, not diagnostic SQL and test injectors.
  smoke = pkgs.runCommand "hydra-eks-smoke" { } ''
    mkdir "$out"
    cp ${../examples/eks-fleet/smoke.py} "$out/smoke.py"
    cp ${../modules/hydra/runner.py} "$out/runner.py"
    ${lib.optionalString (
      workload != null
    ) ''cp ${pkgs.writeText "workload.json" (builtins.toJSON workload)} "$out/workload.json"''}
  '';
  # Keep the deployer's runtime inputs separate from the restricted renderer.
  # Neither needs the full checkout or the example's test fixtures.
  eksFiles = lib.fileset.toSource {
    root = ../examples/eks-fleet;
    fileset = lib.fileset.unions [
      ../examples/eks-fleet/alb-values.json
      ../examples/eks-fleet/assignment.py
      ../examples/eks-fleet/autoscaler-values.json
      ../examples/eks-fleet/bootstrap-login.sh
      ../examples/eks-fleet/dns/observe.sh
      ../examples/eks-fleet/control-capacity.json
      ../examples/eks-fleet/control-install.py
      ../examples/eks-fleet/control-scaling.nix
      ../examples/eks-fleet/db-credentials.sh
      ../examples/eks-fleet/deploy.sh
      ../examples/eks-fleet/helper.sh
      ../examples/eks-fleet/installation.sh
    ];
  };
  extraShellCheckFlags = [
    "--external-sources"
    "--check-sourced"
    "--source-path=${eksFiles}"
  ];
  eksBindings = ''
    readonly HYDRA_WORKLOAD=${lib.escapeShellArg (builtins.toJSON workload)}
    readonly HYDRA_REVISION=${lib.escapeShellArg (lib.importJSON ../flake.lock).nodes.hydra.locked.rev}
    readonly FLEET_OBJECT=${lib.escapeShellArg "${groupedJSON}"}
    readonly EKS_FILES=${lib.escapeShellArg "${eksFiles}"}
    readonly EKS_RENDERER=${lib.escapeShellArg renderer}
    readonly NIX_LIB=${lib.escapeShellArg "${pkgs.path}/lib"}
    export HYDRA_GROUPED_CHART=${lib.escapeShellArg "${groupedChart}"}
    readonly PG_PRIVATE=${lib.escapeShellArg (builtins.toJSON (import groupedKubernetes).privatePostgres)}
    readonly EVALUATION_ARGS=${
      lib.escapeShellArg (
        builtins.toJSON
          (import ../modules/hydra/policy.nix { inherit lib groupedPostgres workload; }).evaluationArgs
      )
    }
  '';
  deployEksFleet = pkgs.writeShellApplication {
    name = "hydra-deploy-eks-fleet";
    runtimeInputs = with pkgs; [
      awscli2
      coreutils
      curl
      jq
      kubectl
      kubernetes-helm
      nix
      openssl
      opentofu
      python3
    ];
    passthru = {
      inherit eksFiles eksBindings extraShellCheckFlags;
      inherit (fleetOperator) bootstrap;
    };
    inherit extraShellCheckFlags;
    text =
      eksBindings
      + ''
        readonly BOOTSTRAP_SQL=${lib.escapeShellArg "${fleetOperator.bootstrap}"}
        readonly SMOKE_CLIENT=${lib.escapeShellArg "${smoke}/smoke.py"}
      ''
      + builtins.readFile ../scripts/deploy-eks-fleet.sh;
  };

  deployEc2 = pkgs.writeShellApplication {
    name = "hydra-deploy-ec2";
    passthru = { inherit vmSource; };
    runtimeInputs = with pkgs; [
      python3
      coreutils
      jq
      nix
    ];
    text = ''
      declare -rx HYDRA_VM_WORKLOAD=${lib.escapeShellArg (builtins.toJSON workload)}
      readonly NIX_FLAKE=${flakeLiteral vmSource}
      readonly EC2_CLI=${lib.escapeShellArg "${../modules/ec2/cli.py}"}
      readonly FLEET_OPERATOR=${lib.escapeShellArg (lib.getExe fleetOperator)}
    ''
    + builtins.readFile ../scripts/deploy-ec2.sh;
  };

  testTerraform = pkgs.writeShellApplication {
    name = "hydra-test-terraform";
    runtimeInputs = with pkgs; [
      coreutils
      gnugrep
      haproxy
      jq
      nix
      opentofu
      python3
      tflint
    ];
    text = ''
      readonly NIX_FLAKE=${flakeLiteral source}
      readonly VM_FLAKE=${flakeLiteral vmSource}
      readonly RECIPE_SOURCE=${lib.escapeShellArg source}
      readonly DEPLOY_EC2=${lib.escapeShellArg (lib.getExe deployEc2)}
    ''
    + builtins.readFile ../scripts/test-terraform.sh;
  };
in
{
  inherit
    deployEksFleet
    deployEc2
    testTerraform
    fleetOperator
    smoke
    ;
}
