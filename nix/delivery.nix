{
  pkgs,
  image ? false,
  workload ? null,
  executableOnly ? false,
}:
let
  python = pkgs.python3.withPackages (p: [
    p.azure-identity
    p.azure-servicebus
    p.google-auth
    p.google-cloud-pubsub
  ]);
  program = pkgs.linkFarm "cloud-delivery-python" (
    {
      "__main__.py" =
        if image then
          ../examples/managed-ec2/delivery_job.py
        else
          ../examples/managed-ec2/cloud_delivery.py;
      "cloud_delivery.py" = ../examples/managed-ec2/cloud_delivery.py;
      "grouped.py" = ../examples/managed-ec2/grouped.py;
      "runner.py" = ../modules/hydra/runner.py;
      "queue-policy.json" = ../examples/managed-ec2/queue-policy.json;
    }
    // pkgs.lib.optionalAttrs (workload != null) {
      "workload.json" = pkgs.writeText "workload.json" (builtins.toJSON workload);
    }
  );
  client = pkgs.writeShellApplication {
    name = "cloud-delivery";
    text = ''
      # Do not inherit emulator, proxy, credential or metadata endpoint overrides.
      bundle="''${SSL_CERT_FILE:-${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt}"
      [[ -r "$bundle" && -s "$bundle" ]]
      exec ${pkgs.coreutils}/bin/env -i SSL_CERT_FILE="$bundle" ${python}/bin/python3 -IB ${program} "$@"
    '';
  };
  job = pkgs.writeShellScriptBin "cloud-delivery-job" ''
    exec ${python}/bin/python3 -IB ${program} "$@"
  '';
  unit = (pkgs.formats.systemd { }).generate;
  service = unit "cloud-delivery.service" {
    Unit = {
      Description = "Deliver one grouped trigger batch";
      After = "network-online.target";
      Wants = "network-online.target";
    };
    Service = {
      Type = "oneshot";
      DynamicUser = true;
      LoadCredential = "delivery:/etc/hydra-delivery.json";
      ExecStart = "${pkgs.lib.getExe client} %d/delivery";
      TimeoutStartSec = 120;
    };
  };
  timer = unit "cloud-delivery.timer" {
    Unit.Description = "Poll the grouped trigger source";
    Timer = {
      OnBootSec = "30s";
      OnUnitInactiveSec = "15s";
      AccuracySec = "1s";
    };
    Install.WantedBy = "timers.target";
  };
in
if executableOnly then
  assert image;
  job
else if image then
  pkgs.dockerTools.buildLayeredImage {
    name = "hydra-cloud-delivery";
    tag = "example";
    contents = [
      job
      pkgs.dockerTools.caCertificates
      pkgs.dockerTools.fakeNss
    ];
    config = {
      Entrypoint = [ "/bin/cloud-delivery-job" ];
      User = "65534:65534";
    };
  }
else
  pkgs.runCommand client.name { meta.mainProgram = client.name; } ''
    units=$out/lib/systemd/system
    install -Dm644 ${service} "$units/${service.name}"
    install -Dm644 ${timer} "$units/${timer.name}"
    ln -s ${client}/bin "$out/bin"
  ''
