{ hydra, pkgs }:
let
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  cache = import ./cache-publisher.nix { inherit lib pkgs; };
  signingKey = "/var/lib/hydra-test/cache-key";
  cacheUrl = "file:///var/cache/hydra-cache-publisher/binary-cache";
  worker = lib.getExe hydra.packages.${system}.hydra-realization-worker;
  diagnosticClient = pkgs.writeShellScript "hydra-cache-test-client" ''
    umask 077
    exec ${lib.getExe cache.managed} "$@" 2>/tmp/hydra-cache-test.log
  '';
  job = pkgs.writeText "cache-publisher-job.nix" ''
    derivation {
      name = "hydra-cache-publisher-canary";
      system = "${system}";
      builder = (builtins.storePath "${pkgs.bash}") + "/bin/bash";
      args = [ "-c" "printf 'builder-side cache publication check\\n' > \"$out\"" ];
    }
  '';
in
pkgs.testers.runNixOSTest {
  name = "hydra-builder-cache-publisher";
  nodes.machine = {
    imports = [ (import ./cache-publisher-service.nix { inherit cacheUrl signingKey; }) ];
    nix = {
      settings = {
        experimental-features = [ "nix-command" ];
        substituters = lib.mkForce [ ];
      };
      package = pkgs.nix;
    };
    virtualisation = {
      memorySize = 4096;
      diskSize = 4096;
      cores = 2;
      additionalPaths = [
        job
        diagnosticClient
        hydra.packages.${system}.hydra-realization-worker
      ];
    };
  };
  testScript = ''
    import json
    import shlex

    machine.start()
    machine.wait_for_unit("multi-user.target")
    machine.succeed("umask 077; install -d -m 0700 /var/lib/hydra-test; "
                    "nix key generate-secret --key-name hydra-cache-test > ${signingKey}")
    machine.succeed("systemctl start hydra-cache-publish.socket")
    machine.succeed("nix-instantiate --add-root /tmp/hydra-test-input ${job}")
    drv_path = machine.succeed("readlink -f /tmp/hydra-test-input").strip()
    command = (
        "systemd-run --quiet --collect --wait --pipe "
        "--property=ExitType=cgroup --property=KillMode=control-group "
        "--property=PrivateNetwork=yes --property=NoNewPrivileges=yes "
        "--property=InaccessiblePaths=/nix/var/nix/daemon-socket "
        "${worker} --run-managed-nix-rooted-build ${diagnosticClient} "
        "hydra-test-build " + shlex.quote(drv_path + "^out") + " /tmp/hydra-test-result"
    )

    with subtest("An isolated managed build is published and signed from its builder"):
        reply = json.loads(machine.succeed(command))
        assert reply["exitCode"] == 0, (reply, machine.succeed("cat /tmp/hydra-cache-test.log"))
        output = json.loads(reply["report"])[0]["outputs"]["out"]
        machine.succeed("nix key convert-secret-to-public < ${signingKey} > /tmp/cache-public; "
                        "nix store verify --store ${cacheUrl} --no-contents --sigs-needed 1 "
                        "--option trusted-public-keys \"$(cat /tmp/cache-public)\" -- " + shlex.quote(output))
    with subtest("The wrapper withholds success when the local publisher is unavailable"):
        machine.succeed("systemctl stop hydra-cache-publish.socket")
        reply = json.loads(machine.succeed(command))
        assert reply["exitCode"] != 0 and not reply["report"], reply
    with subtest("The existing closure can be published again after recovery"):
        machine.succeed("systemctl start hydra-cache-publish.socket")
        reply = json.loads(machine.succeed(command))
        assert reply["exitCode"] == 0, reply
        assert json.loads(reply["report"])[0]["outputs"]["out"] == output, reply
  '';
}
