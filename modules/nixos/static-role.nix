# The same host-side installer, boot ordering and application services on EC2
# and in the VM drill. Only the drill injects local S3 credentials.
{
  hydra,
  inventory,
  fleet,
  writer,
  cache,
  workload ? null,
  stagingBackends ? inventory.staging.hosts,
  localWriterProxy ? false,
  fixtureCredentials ? false,
}:
name:
{
  config,
  pkgs,
  lib,
  ...
}:
let
  inherit (hydra.lib) groupedPostgres;
  host = inventory.hosts.${name};
  inherit (host) role;
  inherit (inventory) endpoints staging;
  lanes = fleet.profiles;
  packages = hydra.packages.${pkgs.stdenv.hostPlatform.system};
  worker = role == "worker";
  control = role == "control";
  evaluator = role == "evaluator";
  pgRole = if evaluator then "eval-${host.lane}" else role;
  dir = "/run/hydra-fleet";
  state = "/var/lib/hydra-fleet-install";
  port =
    {
      control = 8080;
      evaluator = endpoints.evaluators.${host.lane}.port;
      worker = endpoints.workers.${host.slot}.port;
    }
    .${role};
  # Site VM builds use *realized* immutable inputs, never a second builder
  # selected by an operator environment. Use the same store-path dependency
  # for a direct flake evaluation and one through a JSON inventory.
  source =
    if workload == null then
      hydra.lib.groupedJob { inherit pkgs; }
    else
      lane:
      let
        path = builtins.unsafeDiscardStringContext workload.inputs.${lane};
      in
      builtins.appendContext path { ${path}.path = true; };
  binding = lib.optionalAttrs (workload != null) {
    workload = builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.toJSON workload));
  };
  # Both the live provisioning commands and the offline boot check use the
  # pinned paths from this very system, not the installer's ambient PATH.
  iets = packages.hydra-iets;
  settings = {
    inherit writer cache;
    inherit (config.hydraExamples) controllerIntervalMs;
    inherit (inventory) settings hosts staging;
    inputs = lib.genAttrs lanes (lane: builtins.hashString "sha256" (toString (source lane)));
    iets = "${iets}/bin/iets";
    psql = "${pkgs.postgresql}/bin/psql";
  }
  // binding;
  model = pkgs.writeText "hydra-static.json" (builtins.toJSON settings);
  plan = pkgs.writeShellApplication {
    name = "hydra-fleet-plan";
    text = ''
      case "$1" in setup|preparing|installation|files|expected|validKeys) ;; *) exit 2 ;; esac
      # shellcheck disable=SC2016
      ${pkgs.nix}/bin/nix-instantiate --eval --strict --json --argstr phase "$1" --arg-from-stdin request --expr '
        { phase, request }:
        let
          # The model roots the binaries. Only the JSON decoder needs a context-free string.
          settings = builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.readFile ${model}));
          deps = { lib = import ${pkgs.path}/lib; groupedPostgres = ${groupedPostgres}; };
          plan = import ${./static-plan.nix} (settings // deps);
          arg = builtins.fromJSON request;
        in if phase == "files" then plan.files "${name}" arg else builtins.getAttr phase plan arg'
    '';
  };
  # A matching route alone cannot authorize a v1 host to create state.
  # Bind the routing choice to every host before provisioning, including
  # workers. Keep the original identity byte-for-byte on existing fleets.
  identity = {
    registration = "registration-v2";
    inherit
      name
      host
      writer
      cache
      ;
  }
  // binding
  // lib.optionalAttrs (inventory.settings.sharedEvaluation or false) { shared_evaluation = true; };
  spec = {
    inherit name role;
    inherit (settings) psql;
    inspect = "${hydra.lib.fleetObserver}/fleet-inspect.sql";
    descriptor = identity // {
      inherit endpoints staging;
    };
    databases = fleet.roleDatabases.${pgRole};
    identity = builtins.toJSON identity;
    credentials = [
      "password"
      "ca.pem"
    ]
    ++ lib.optional control "input-key"
    ++ lib.optionals worker (
      [
        "signing"
        "trusted"
      ]
      ++ lib.optional fixtureCredentials "aws"
    );
    config = [
      "record.json"
      "live.json"
    ];
    pg = (fleet.postgres "${dir}/ca.pem").roleServiceConf {
      inherit writer localWriterProxy;
      role = pgRole;
      detectSilentPeer = control;
      password = "@PASSWORD@";
    };
  }
  // lib.optionalAttrs worker { replicas = lib.length staging.hosts; };
  planLib = import ./static-plan.nix (settings // { inherit lib groupedPostgres; });
  installer = pkgs.writeShellApplication {
    name = "hydra-fleet-install";
    passthru = { inherit spec; };
    runtimeInputs = [
      plan
      pkgs.systemd
      pkgs.nix
    ]
    ++ lib.optional (!worker) packages.hydra-fleet-initialize
    ++ lib.optional control packages.hydra-fleet-observe;
    text = ''
      export NIX_CONFIG='experimental-features = nix-command'
      exec ${pkgs.python3}/bin/python3 -I ${./install_role.py} ${pkgs.writeText "hydra-${name}.json" (builtins.toJSON spec)} "$@"
    '';
  };
  prepare = pkgs.writeShellScript "hydra-fleet-prepare" ''
    set -eu
    ${lib.getExe installer} restore credentials
    ${lib.optionalString (!worker) ''
      export NIX_CONFIG='experimental-features = nix-command'
      # LoadCredential can expose an ACL mask in the group mode bits. Hydra
      # requires zero group/other bits for a file containing a password.
      install -m 0700 -d ${dir}/private
      install -o hydra-fleet -g hydra-fleet -m 0400 ${dir}/pg.conf ${dir}/private/pg.conf
      install -m 0755 -d ${dir}/sources
      ${lib.concatMapStringsSep "\n" (job: ''
        install -m 0644 ${source job} ${dir}/sources/${job}.nix
        nix-instantiate ${dir}/sources/${job}.nix -A ci.job --add-root ${dir}/sources/${job}.drv
      '') lanes}
      ${lib.optionalString control ''
        install -m 0755 -d /var/lib/staging
        nix copy --derivation --to 'file:///var/lib/staging?secret-key=${state}/credentials/input-key&compression=none' ${dir}/sources/*.drv
      ''}
    ''}
  '';
in
{
  imports = [
    {
      # Deployment cadence does not identify a journal or placement.
      options.hydraExamples.controllerIntervalMs = lib.mkOption {
        type = lib.types.ints.between 250 60000;
        default = 1000;
        description = "Delay between controller scheduling passes, in milliseconds.";
      };
    }
    hydra.nixosModules.grouped-fleet
  ];
  services.hydra-grouped-fleet = {
    enable = true;
    inherit
      role
      endpoints
      lanes
      installer
      ;
    lane = host.lane or null;
    staging = staging // {
      hosts = stagingBackends;
    };
    prepareCredentials = prepare;
  };
  networking.firewall.allowedTCPPorts = [ port ] ++ lib.optional control staging.port;
  environment.etc = lib.optionalAttrs evaluator {
    "hydra-fleet/journal.json".text = builtins.toJSON (planLib.journal host.lane);
  };
  environment.systemPackages = [
    installer
    plan
    pkgs.postgresql
  ]
  ++ lib.optional evaluator packages.hydra-evaluator-worker
  ++ lib.optionals control (
    with packages;
    [
      hydra-managed-warm-setup-postgres
      hydra-evaluation-reconciler-postgres
      hydra-scheduler-postgres
    ]
  );
}
