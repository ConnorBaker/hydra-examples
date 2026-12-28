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
  # Default: persistent OS disk, as on EC2. A separate, operator-prepared
  # ext4 volume must be pinned by filesystem UUID. Never autoformat it or
  # fall back to an empty database on the OS disk when it goes missing.
  fileSystems = lib.optionalAttrs (settings ? provider && node ? data_uuid) {
    "/var/lib/postgresql" = {
      device = "/dev/disk/by-uuid/${lib.toLower node.data_uuid}";
      fsType = "ext4";
    };
  };
  systemd.services.patroni = lib.mkIf (settings ? provider) {
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    unitConfig = lib.optionalAttrs (node ? data_uuid) {
      RequiresMountsFor = "/var/lib/postgresql";
      AssertPathIsMountPoint = "/var/lib/postgresql";
    };
  };
}
