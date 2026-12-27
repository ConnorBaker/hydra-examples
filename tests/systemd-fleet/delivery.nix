# Two guest-only probes, isolated from the host's test driver.
{ pkgs }:
let
  archive = pkgs.linkFarm "hydra-queue-drill" {
    "__main__.py" = ./delivery.py;
    "runner.py" = ../../modules/hydra/runner.py;
    "grouped.py" = ../../examples/managed-ec2/grouped.py;
  };
  probe =
    name:
    pkgs.writeShellScriptBin name ''
      exec ${pkgs.python3}/bin/python3 -I ${archive} ${name} "$@"
    '';
in
{
  deliver = probe "deliver";
  grouped = probe "grouped-delivery";
}
