# The compact VM comparison and the actual EC2 operator use the same program.
{
  pkgs,
  source,
  aws ? pkgs.awscli2,
  plugin ? pkgs.ssm-session-manager-plugin,
}:
import ./static-operator.nix {
  pkgs = pkgs // {
    awscli2 = aws;
    ssm-session-manager-plugin = plugin;
  };
  fleetSource = source;
}
