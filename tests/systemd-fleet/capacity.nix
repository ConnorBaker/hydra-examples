# Simulate only the provider boundary. The driver controls the guest power,
# not this program: a returning CLI receipt is not proof of a stopped VM.
{
  pkgs,
  fixture,
  hosts,
}:
let
  inherit (pkgs) lib;
  inventory = fixture // {
    region = "us-east-2";
    profile = "managed-ec2";
    databases = { };
    ami = "ami-00000000000000001";
    warm_workers = 0;
  };
  aws = pkgs.writeShellApplication {
    name = "aws";
    text = ''
      [[ $1 == --region && $2 == us-east-2 ]]
      case "$6" in
      ${lib.concatStringsSep "\n" (
        lib.mapAttrsToList (name: h: ''
          ${h.instance_id}) target=${name}; ip=${h.ip}; az=${h.az}; volume=${h.root_volume} ;;
        '') hosts
      )}
      *) exit 11 ;;
      esac
      if [[ $3 == ssm && $4 == get-connection-status ]]; then
        [[ $5 == --target ]]
        status=connected
        if [[ -f /run/$target.offline ]]; then status=notconnected; fi
        printf '{"Target":"%s","Status":"%s"}\n' "$6" "$status"
        exit 0
      fi
      if [[ $3 == ssm ]]; then
        [[ $# == 10 && $* == "--region us-east-2 ssm start-session --target $6 --document-name AWS-StartSSHSession --parameters portNumber=22" ]]
        exec ${pkgs.socat}/bin/socat STDIO "TCP4:$target:22"
      fi
      [[ $3 == ec2 && $5 == --instance-ids && $target == worker* ]]
      state=running
      if [[ -f /run/$target.stopped ]]; then state=stopped; fi
      case "$4" in
        describe-instances)
          cat <<EOF
      {"Reservations":[{"OwnerId":"123456789012","Instances":[{"InstanceId":"$6","Placement":{"AvailabilityZone":"$az"},"State":{"Name":"$state"},"PrivateIpAddress":"$ip","ImageId":"${inventory.ami}","MetadataOptions":{"HttpTokens":"required"},"RootDeviceType":"ebs","RootDeviceName":"/dev/root","BlockDeviceMappings":[{"DeviceName":"/dev/root","Ebs":{"VolumeId":"$volume","Status":"attached"}}]}]}]}
      EOF
          exit 0 ;;
        stop-instances) [[ $state == running ]]; action=StoppingInstances; to=stopping ;;
        start-instances) [[ $state == stopped ]]; action=StartingInstances; to=pending ;;
        *) exit 13 ;;
      esac
      echo "$4 $target" >> /run/provider/power-actions
      if [[ -e /run/drop-reply ]]; then
        touch /run/provider/request-accepted
        exec ${pkgs.coreutils}/bin/sleep 40
      fi
      echo "{\"$action\":[{\"InstanceId\":\"$6\",\"PreviousState\":{\"Name\":\"$state\"},\"CurrentState\":{\"Name\":\"$to\"}}]}"
    '';
  };
  operator = import ../../modules/ec2/fleet-operator.nix {
    inherit pkgs aws;
    source = "/no-deployment-in-vm";
    plugin = pkgs.writeShellScriptBin "session-manager-plugin" "exit 99";
  };
  cli = pkgs.writeShellScriptBin "fleet" ''
    exec ${lib.getExe operator} "$@" < ${pkgs.writeText "inventory.json" (builtins.toJSON inventory)}
  '';
in
{
  imports = [ ../../modules/ec2/capacity-service.nix ];
  services.hydra-capacity = {
    enable = true;
    package = operator;
  };
  systemd = {
    tmpfiles.rules = [ "d /run/provider 0700 hydra-capacity hydra-capacity -" ];
    services = {
      hydra-capacity.serviceConfig.ReadWritePaths = [ "/run/provider" ];
      writer-forward.serviceConfig.ExecStart = "${cli}/bin/fleet /root/operator forward control";
    };
  };
  environment.systemPackages = [
    pkgs.jq
    pkgs.gnutar
    cli
    (pkgs.writeScriptBin "grouped-delivery" ''
      #!${pkgs.python3}/bin/python3
      import json, os, sys
      sys.path.insert(0, "${../../examples/managed-ec2/lambda}")
      sys.path.insert(0, "${
        pkgs.linkFarm "grouped-delivery" { "grouped.py" = ../../examples/managed-ec2/grouped.py; }
      }")
      import grouped
      os.environ.update(JOBSETS='http://peer:8082/api/v1/jobsets/demo', FLEET_HISTORY=sys.argv[1])
      submit = grouped.trigger.deliver
      results = {}
      def observe(record, url):
          receipt = submit(record, url)
          results[record['messageId']] = receipt
          return receipt
      grouped.trigger.deliver = observe
      batch = grouped.handler({'Records': json.loads(sys.argv[2])}, None)
      print(json.dumps(dict(batch=batch, receipts=results)))
    '')
  ];
}
