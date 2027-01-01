{
  pkgs,
  deployEksFleet,
}:
pkgs.runCommand "hydra-eks-fleet-credentials" {
  HELPER_SCRIPT = "${deployEksFleet.eksFiles}/helper.sh";
  ACCESS = ../fleet/access.sh;
  CREDENTIAL_POD = ./credential_pod.py;
  BOOTSTRAP_SQL = deployEksFleet.bootstrap;
  CONTROL_TEST = ./control-install-test.py;
  ROSTER_TEST = ./roster-test.sh;
  TEST_RECEIPTS = ../baseline/receipts.json;
  OPERATOR_TEST = ./operator-test.sh;
  DEPLOY_EKS_FLEET = pkgs.lib.getExe deployEksFleet;
  nativeBuildInputs = with pkgs; [
    postgresql
    openssl
    kubectl
    jq
    nix
    python3
  ];
} (deployEksFleet.eksBindings + builtins.readFile ./credentials-test.sh)
