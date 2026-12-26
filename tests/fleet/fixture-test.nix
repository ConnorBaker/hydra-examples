{
  pkgs,
  hydra,
  fixedHydra,
}:
let
  inherit (import ./fixture.nix { inherit pkgs; }) inputs python;
  # Match the import name used by the VM; include the offline guest tests
  # and their actual delivery handlers here, not on the VM driver's path.
  systemdTests = pkgs.linkFarm "systemd-fleet-units" {
    systemd_fleet = ../systemd-fleet;
    "grouped.py" = ../../examples/managed-ec2/grouped.py;
    "trigger.py" = ../../examples/managed-ec2/lambda/trigger.py;
  };
  selected = import ./scenarios.nix {
    inherit (pkgs) lib;
    inherit hydra fixedHydra;
  };
  fixture = inputs "fleet-bridge" {
    paths.helpers = python;
    flags.active = false;
    data = { inherit selected; };
  };
in
pkgs.runCommand "hydra-fixture-bridge"
  {
    nativeBuildInputs = [
      pkgs.python3
      pkgs.ruff
      pkgs.ty
    ];
  }
  ''
    export PYTHONPATH=${python} RAYON_NUM_THREADS=1
    python3 -B -c 'from fixture import Inputs; import sys; v = Inputs.load(sys.argv[1]); assert not v.flags["active"] and len(v.data["selected"]) == 69' ${fixture}
    python3 -B ${./test_fixture.py}
    PYTHONPATH=${../upstream-recovery} python3 -BPs -m unittest test_budget
    PYTHONPATH=${python}:${systemdTests} python3 -BPs -m unittest \
      systemd_fleet.test_driver systemd_fleet.test_delivery
    ruff check --no-cache --select F ${python}/*.py
    ty check --extra-search-path ${python} ${python}/*.py
    touch "$out"
  ''
