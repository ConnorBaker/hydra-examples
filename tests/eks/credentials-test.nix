{
  hydra,
  pkgs,
  deployEksFleet,
}:
pkgs.runCommand "hydra-eks-fleet-credentials" {
  DB_CREDENTIALS = ../../examples/eks-fleet/db-credentials.sh;
  DNS_OBSERVER = "${deployEksFleet.eksFiles}/dns/observe.sh";
  TEST_EKS_RENDERER =
    (import ../../nix/eks-renderer.nix {
      inherit (pkgs) lib;
      inherit (hydra.lib) groupedPostgres groupedKubernetes;
    }).renderer;
  NIXPKGS_LIB = "${pkgs.path}/lib";
  BOOTSTRAP_LOGIN = ../../examples/eks-fleet/bootstrap-login.sh;
  ACCESS = ../fleet/access.sh;
  CREDENTIAL_POD = ./credential_pod.py;
  BOOTSTRAP_SQL = deployEksFleet.bootstrap;
  TEST_FLEET_OBJECT = hydra.lib.groupedJSON;
  CONTROL_TEST = ./control-install-test.py;
  CONTROL_INSTALL = ../../examples/eks-fleet/control-install.py;
  CONTROL_CAPACITY = ../../examples/eks-fleet/control-capacity.json;
  TEST_PG_PRIVATE = builtins.toJSON (import hydra.lib.groupedKubernetes).privatePostgres;
  ROSTER_TEST = ./roster-test.sh;
  INSTALLATION_SCRIPT = ../../examples/eks-fleet/installation.sh;
  HELPER_SCRIPT = ../../examples/eks-fleet/helper.sh;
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
} (builtins.readFile ./credentials-test.sh)
