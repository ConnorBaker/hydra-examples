from datetime import timedelta

from .setup import Fleet, install


def prepare_worker(fleet: Fleet, operator_inputs, vm, *, fresh=False):
    vm.wait_for_unit("multi-user.target")
    if not fresh:
        for path in list(fleet.drvs.values()) + list(fleet.outputs.values()):
            vm.succeed(f"test ! -e {path}")
        vm.wait_until_succeeds(f"curl -fsS {fleet.staging_url}/nix-cache-info", timeout=timedelta(seconds=30))
    creds = {
        "ca.pem": fleet.ca_pem,
        "password": fleet.storage.work_pw,
        "signing": operator_inputs["artifacts"],
        "trusted": fleet.staging_pub,
        "aws": operator_inputs["garage"],
    }
    install(vm, "credentials", creds | {"trusted": fleet.staging_pub.split()[0]}, reject=True)
    if not fresh:
        install(vm, "credentials", creds)
    vm.fail("hydra-fleet-install enable")
    vm.fail("systemctl is-active hydra-worker")
