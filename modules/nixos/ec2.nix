# Only database hosts use this base. Application roles have their own AMI
# configuration in modules/ec2/applications.nix, never the old fixed profile.
{
  settings,
  name,
  node,
}:
{ pkgs, modulesPath, ... }:
assert settings.profile == "nixos-ha" && node.role == "database";
{
  imports = [ (modulesPath + "/virtualisation/amazon-image.nix") ];
  system.stateVersion = "26.11";
  time.timeZone = "UTC";
  virtualisation.amazon-init.enable = false;
  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];
  users.users.root.openssh.authorizedKeys.keys = [ settings.ssh_public_key ];
  networking = {
    hostName = name;
    useDHCP = true;
    firewall.allowedTCPPorts = [
      2379
      2380
      5432
      8008
    ];
  };
  environment.systemPackages = [ pkgs.curl ];
  services.openssh.settings = {
    PasswordAuthentication = false;
    KbdInteractiveAuthentication = false;
  };
}
