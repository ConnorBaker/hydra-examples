import json

from .setup import DIRECTORY, OPERATOR_CMD, STATE_DIR, Fleet, secret


def connect_operator(fleet: Fleet, targets, pins):
    fleet.admin.start()
    fleet.admin.wait_for_unit("multi-user.target")
    fleet.admin.succeed(
        f"test ! -e {STATE_DIR}",
        f"install -d -m 700 {STATE_DIR} {STATE_DIR}/inputs",
        f"ssh-keygen -q -t ed25519 -N '' -f {STATE_DIR}/identity",
    )
    admin_pub = fleet.admin.succeed(f"cat {STATE_DIR}/identity.pub").strip()
    for vm in targets:
        vm.wait_for_unit("sshd.service")
        vm.succeed("install -m 700 -d /root/.ssh")
        secret(vm, "authorized_keys", admin_pub + "\n", "/root/.ssh")
        pins[vm.name] = vm.succeed("cut -d' ' -f1-2 /etc/ssh/ssh_host_ed25519_key.pub").strip()
    return "".join(f"{name} {key}\n" for name, key in sorted(pins.items()))


def restore_inputs(fleet: Fleet, files, pins, trust):
    secret(fleet.admin, "known_hosts", pins, STATE_DIR)
    secret(fleet.admin, "public.json", json.dumps(trust), STATE_DIR)
    for name, value in files.items():
        secret(fleet.admin, name, value, f"{STATE_DIR}/inputs")


def interrupted_preparation(fleet: Fleet, vm, command, phase, action):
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
    assert command + ' failed' in fleet.admin.fail(OPERATOR_CMD + action + ' 2>&1')
    vm.succeed(f'test -e /run/lost-{phase}')
    secret(vm, "authorized_keys", public + "\n", "/root/.ssh")
    fleet.admin.succeed(f'test ! -e {STATE_DIR}/pending.json', f'test -s {STATE_DIR}/{phase}-started.json')
    assert 'do not provision again' in fleet.admin.fail(OPERATOR_CMD + 'prepare 2>&1')
    fleet.dba('observe-fleet ' + phase + ' >/dev/null')


def start(fleet: Fleet):
    with fleet.machines.subtest("Start PostgreSQL TLS and Garage S3"):
        if fleet.db_nodes:
            for db in fleet.db_nodes.values():
                db.start()
            fleet.infra.start()
            fleet.infra.wait_for_unit("garage.service")
            fleet.infra.wait_for_open_port(fleet.storage.garage_port)
            fleet.infra.fail("systemctl is-active postgresql.service")
        else:
            fleet.storage.start_storage()
    for machine in fleet.applications:
        machine.start()
    for machine in fleet.applications:
        machine.wait_for_unit("multi-user.target")
        machine.fail("systemctl is-active hydra-fleet-config.service")
        machine.succeed(f"test ! -e {DIRECTORY}/pg.conf")
    if fleet.db_nodes:
        fleet.writer_node, _ = fleet.live_writer(fleet.peer)
    fleet.ca_pem = fleet.infra.succeed(f"cat {fleet.storage.tls_ca}")
