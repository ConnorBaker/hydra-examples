{
  pkgs,
  hydra,
  fixedHydra,
}:
let
  inherit (import ./fixture.nix { inherit pkgs; }) inputs python;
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
    ruff check --no-cache --select F ${python}/*.py
    ty check --extra-search-path ${python} ${python}/*.py
    touch "$out"
  ''
