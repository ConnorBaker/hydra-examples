# One private store per Pod. Never mount node paths or start a host daemon.
# Only for the fixed upstream builtin greeting, not arbitrary build inputs.
{ pkgs, two-hosts }:
pkgs.dockerTools.buildLayeredImage {
  name = "hydra-two-hosts";
  tag = "example";
  includeNixDB = true;
  contents = [
    two-hosts
    pkgs.nix
    pkgs.bashInteractive
    pkgs.coreutils
    pkgs.diffutils
    (pkgs.dockerTools.fakeNss.override {
      extraPasswdLines = [ "hydra:x:1000:1000:Hydra:/home/hydra:/bin/bash" ];
      extraGroupLines = [ "hydra:x:1000:" ];
    })
  ];
  fakeRootCommands = ''
    mkdir -p ./nix/store ./tmp ./home/hydra
    chmod 1777 ./tmp
    chown -R 1000:1000 ./nix ./home/hydra
  '';
  config = {
    User = "1000:1000";
    WorkingDir = "/home/hydra";
    Env = [
      "USER=hydra"
      "HOME=/home/hydra"
      "PATH=/bin"
      "LEAN_NUM_THREADS=2"
      "NIX_CONFIG=experimental-features = nix-command flakes\nbuild-users-group =\nsandbox = false\nsubstitute = false\nsubstituters =\nbuilders =\n"
    ];
    Entrypoint = [
      "/bin/nix-daemon"
      "--store"
      "local"
    ];
  };
}
