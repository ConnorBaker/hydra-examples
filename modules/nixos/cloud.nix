# Also usable on its own to prepare a sealed, role-free bootstrap image:
# set only settings.{provider,ssh_public_key} and name, and omit node. Never
# bake the private SSH key, host keys, machine-id or any role state into it.
{
  settings,
  name,
  node ? { },
}:
{ modulesPath, lib, ... }:
let
  provider = settings.provider or "aws";
  image =
    {
      aws = "amazon";
      azure = "azure";
      gcp = "google-compute";
    }
    .${provider};
  native = provider != "aws";
  control = node.role or null == "control";
in
{
  imports = [ (modulesPath + "/virtualisation/${image}-image.nix") ];
  config = lib.mkMerge [
    {
      system.stateVersion = "26.11";
      networking.hostName = name;
      networking.useDHCP = true;
      users.users.root.openssh.authorizedKeys.keys = [ settings.ssh_public_key ];
      services.openssh.settings = {
        PasswordAuthentication = false;
        KbdInteractiveAuthentication = false;
      };
    }
    (lib.optionalAttrs (!native) { virtualisation.amazon-init.enable = false; })
    (lib.optionalAttrs native {
      # Fixed whole-GiB bootstrap disk. Grow the partition and ext4 on the
      # persistent provider disk at boot, not the converted Azure VHD.
      virtualisation.diskSize = 8192;
      users.mutableUsers = false;
      services.openssh = {
        authorizedKeysInHomedir = false;
        settings.AllowUsers = [ "root" ];
      };
      # One NIC; the provider assigns its reserved address via DHCP. Keep
      # the default route and private DNS but never take a DHCP hostname.
      networking = {
        useNetworkd = true;
        interfaces.eth0.useDHCP = true;
        firewall.enable = true;
        # Keep the unfiltered API and the HTTP ingress behind the TLS listener.
        firewall.allowedTCPPorts = lib.mkIf control (
          lib.mkForce [
            22
            8081
          ]
        );
      };
      systemd.network.networks."40-eth0" = {
        dhcpV4Config.UseHostname = false;
        dhcpV6Config.UseHostname = false;
      };
    })
    (lib.optionalAttrs (provider == "azure") {
      virtualisation.azureImage.vmGeneration = "v2";
      systemd.services.cloud-config.enable = false;
      services = {
        cloud-init.enable = lib.mkForce false;
        cloud-init.network.enable = lib.mkForce false;
        # Retain Azure fabric Ready reporting only; no user provisioning,
        # injected keys, extension commands or resource-disk formatting.
        waagent.settings = {
          Provisioning = {
            Agent = "disabled";
            Enable = false;
          };
          Extensions.Enabled = false;
          AutoUpdate.Enabled = false;
        };
      };
    })
    (lib.optionalAttrs (provider == "gcp") {
      security.googleOsLogin.enable = lib.mkForce false;
      systemd.services =
        lib.genAttrs
          [
            "google-guest-agent"
            "google-startup-scripts"
            "google-shutdown-scripts"
          ]
          (_: {
            enable = false;
          });
    })
  ];
}
