# Database hosts only. Keep the same image, SSH and networking policy as the
# application hosts but never install the application role or its credentials.
{
  settings,
  name,
  node,
}:
{ pkgs, lib, ... }:
assert settings.profile == "nixos-ha" && node.role == "database";
{
  imports = [ (import ./cloud.nix { inherit settings name node; }) ];
  time.timeZone = "UTC";
  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
  # The upstream module opens only the database interface on native VMs.
  networking.firewall.allowedTCPPorts = lib.optionals (!(settings ? provider)) [
    2379
    2380
    5432
    8008
  ];
  environment.systemPackages = [ pkgs.curl ];
  # These profiles use the persistent OS disk, not an unverified late mount.
  systemd.services.patroni = {
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig.RequiresMountsFor = "/var/lib/postgresql";
  };
}
