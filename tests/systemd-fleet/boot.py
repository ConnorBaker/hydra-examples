def connect_operator(targets, pins):
    admin.start()
    admin.wait_for_unit("multi-user.target")
    admin.succeed(f"test ! -e {state_dir}", f"install -d -m 700 {state_dir} {state_dir}/inputs",
                  f"ssh-keygen -q -t ed25519 -N '' -f {state_dir}/identity")
    admin_pub = admin.succeed(f"cat {state_dir}/identity.pub").strip()
    for vm in targets:
        vm.wait_for_unit("sshd.service")
        vm.succeed("install -m 700 -d /root/.ssh")
        secret(vm, "authorized_keys", admin_pub + "\n", "/root/.ssh")
        pins[vm.name] = vm.succeed("cut -d' ' -f1-2 /etc/ssh/ssh_host_ed25519_key.pub").strip()
    return "".join(f"{name} {key}\n" for name, key in sorted(pins.items()))


def restore_inputs(files, pins, trust):
    secret(admin, "known_hosts", pins, state_dir)
    secret(admin, "public.json", json.dumps(trust), state_dir)
    for name, value in files.items():
        secret(admin, name, value, f"{state_dir}/inputs")


def interrupted_preparation(vm, command, phase, action):
    # Run the packaged CLI under the operator's pinned SSH identity. Only
    # drop the response after the real command has returned success.
    public = vm.succeed("cat /root/.ssh/authorized_keys").strip()
    drop = f"""#!/run/current-system/sw/bin/bash
set -eu
case "$SSH_ORIGINAL_COMMAND" in
    '{command}')
        {command} >/dev/null
        touch /run/lost-{phase}
        exit 75;;
    'hydra-fleet-install describe'|'hydra-fleet-install check-inputs'|'hydra-fleet-install match-credentials'|'hydra-fleet-install receive credentials'|\
'hydra-fleet-plan preparing'|'hydra-fleet-plan validKeys')
        exec $SSH_ORIGINAL_COMMAND;;
    *) exit 76;;
esac
"""
    vm.succeed("cat >/run/drop-reply <<'DROP'\n" + drop + "DROP\nchmod 700 /run/drop-reply")
    secret(vm, "authorized_keys", 'command="/run/drop-reply" ' + public + "\n", "/root/.ssh")
    assert command + ' failed' in admin.fail(operator_cmd + action + ' 2>&1')
    vm.succeed(f'test -e /run/lost-{phase}')
    secret(vm, "authorized_keys", public + "\n", "/root/.ssh")
    admin.succeed(f'test ! -e {state_dir}/pending.json', f'test -s {state_dir}/{phase}-started.json')
    assert 'do not provision again' in admin.fail(operator_cmd + 'prepare 2>&1')
    dba('observe-fleet ' + phase + ' >/dev/null')


with subtest("Start PostgreSQL TLS and Garage S3"):
    writer_node = infra
    if db_nodes:
        for db in db_nodes.values():
            db.start()
        infra.start()
        infra.wait_for_unit("garage.service")
        infra.wait_for_open_port(GARAGE_PORT)
        infra.fail("systemctl is-active postgresql.service")
    else:
        storage.start_storage()
for machine in applications:
    machine.start()
for machine in applications:
    machine.wait_for_unit("multi-user.target")
    machine.fail("systemctl is-active hydra-fleet-config.service")
    machine.succeed(f"test ! -e {directory}/pg.conf")
if db_nodes:
    writer_node, _ = live_writer(peer)
inputs = f"{directory}/sources"
ca_pem = infra.succeed(f"cat {TLS_CA}")
