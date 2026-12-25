def prepare_worker(vm, *, fresh=False):
    vm.wait_for_unit("multi-user.target")
    if not fresh:
        for path in list(drvs.values()) + list(outputs.values()):
            vm.succeed(f"test ! -e {path}")
        vm.wait_until_succeeds(f"curl -fsS {staging_url}/nix-cache-info", timeout=timedelta(seconds=30))
    creds = {"ca.pem": ca_pem, "password": WORK_PW, "signing": signing_key, "trusted": staging_pub, "aws": pub_creds}
    install(vm, "credentials", creds | {"trusted": staging_pub.split()[0]}, reject=True)
    if not fresh:
        install(vm, "credentials", creds)
    vm.fail("hydra-fleet-install enable")
    vm.fail("systemctl is-active hydra-worker")
