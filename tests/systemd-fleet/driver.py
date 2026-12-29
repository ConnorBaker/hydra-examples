"""One SSH installation, loss of the accepting controller and independent recovery."""

import json
import re
import shlex
from datetime import timedelta
from functools import partial

from bootstrap import Storage, transfer
from runner import CURL_STATUS, DemoRun, confirmed_recovery, curl_reply, store_name

STATE = "/root/operator"
OPERATOR = f"hydra-static-operator {STATE} "
RUNTIME = "/run/hydra-fleet"


def pin_hosts(admin, applications):
    admin.wait_for_unit("multi-user.target")
    admin.succeed(
        f"install -d -m 700 {STATE} {STATE}/inputs",
        f"ssh-keygen -q -t ed25519 -N '' -f {STATE}/identity",
    )
    public = admin.succeed(f"cat {STATE}/identity.pub")
    # The NixOS test channel is the independent trust root, not the transport
    # used by hydra-static-operator to inspect and install the application roles.
    pins = []
    for vm in applications:
        vm.wait_for_unit("multi-user.target")
        vm.wait_for_unit("sshd.service")
        vm.succeed("install -d -m 700 /root/.ssh", f"test ! -e {RUNTIME}/pg.conf")
        transfer(vm, "/root/.ssh/authorized_keys", public)
        key = vm.succeed("cut -d' ' -f1-2 /etc/ssh/ssh_host_ed25519_key.pub").strip()
        pins.append(f"{vm.name} {key}\n")
    transfer(admin, f"{STATE}/known_hosts", "".join(pins))


def bootstrap(admin, storage):
    inputs = f"{STATE}/inputs"
    transfer(admin, f"{STATE}/admin-password", storage.admin_pw)
    transfer(admin, f"{inputs}/ca.pem", storage.infra.succeed(f"cat {storage.tls_ca}"))
    for role, password in {
        "control": storage.ctrl_pw,
        "worker": storage.work_pw,
        "eval-a": storage.eval_a_pw,
        "eval-b": storage.eval_b_pw,
    }.items():
        transfer(admin, f"{inputs}/password-{role}", password)
    admin.succeed(OPERATOR + "bootstrap")
    assert "database or role already present" in admin.fail(OPERATOR + "bootstrap 2>&1")
    admin.succeed(f"rm {STATE}/admin-password")
    publisher, reader = storage.check_storage()
    storage.infra.succeed("hydra-k3s-garage check-receiver-write")
    transfer(admin, f"{inputs}/garage", publisher)

    def key(file, name):
        admin.succeed(f"umask 077; nix key generate-secret --key-name {name} > {inputs}/{file}")
        return admin.succeed(f"nix key convert-secret-to-public < {inputs}/{file}").strip()

    keys = {
        "artifact": key("artifacts", "artifacts-1"),
        "staging": {host: key(f"staging-{host}", f"inputs-{host}") for host in ("control", "peer")},
    }
    transfer(admin, f"{STATE}/public.json", json.dumps(keys))
    return reader


def install(admin, applications, infra, password):
    admin.succeed(OPERATOR + "prepare", OPERATOR + "configure", OPERATOR + "finalize")
    # Simulate losing the operator's final acknowledgement. An identical
    # finalize with the original intent must recover the existing receipt.
    admin.succeed(
        f"mv {STATE}/completed.json /root/original.json",
        OPERATOR + "finalize",
        f"cmp /root/original.json {STATE}/completed.json",
    )
    record = json.loads(admin.succeed(f"cat {STATE}/completed.json"))["record"]
    assert record["evaluationRouting"] == "shared-v1"
    infra.succeed("su - postgres -c 'psql -Xq -v ON_ERROR_STOP=1 -f /etc/observer-grants.sql'")
    transfer(admin, f"{STATE}/inputs/observer-password", password)
    assert "missing progress witness" in admin.fail(OPERATOR + "activate 2>&1")
    for vm in applications:
        vm.fail("systemctl is-active hydra-fleet.target")
    admin.succeed(OPERATOR + "checkpoint", OPERATOR + "activate", OPERATOR + "preflight")
    return record


def challenge(controller, worker, claimant, invocation):
    # Fixture SSH has no EC2 identity or register-initial command. Challenge
    # the independently observed invocation with the packaged CLI. Grant
    # permission to reopen only in a temporary, single-use policy.
    return controller.execute(
        f"""set -eu
        cfg=$(mktemp /run/registration.XXXXXXXX)
        trap 'rm -f "$cfg"' EXIT
        jq --arg host {worker} --arg actor {invocation} '
          .allowReopen = true | (.members[] | select(.host == $host)).expectedWorker = $actor
        ' {RUNTIME}/host-group.json > "$cfg"
        timeout 60 hydra-scheduler-postgres register-managed-host-group "$cfg" \
          {claimant} {invocation} --no-advertise --once 2>&1"""
    )


def start_workers(nodes, data):
    control, peer = nodes["control"], nodes["peer"]
    for vm in (control, peer):
        vm.succeed("systemctl stop hydra-fleet.target")
        # PartOf propagates the stop; target completion need not wait for
        # every poller. Wait also for any independent in-flight host pass.
        for unit in ("planner", "gateway", "scheduler", "host-group.timer", "reconcile-a", "reconcile-b", "host-group"):
            vm.wait_until_succeeds(
                f'test "$(systemctl is-active hydra-{unit})" = inactive', timeout=timedelta(seconds=90)
            )
    actors = {}
    for route in data["workers"].values():
        vm = nodes[route["host"]]
        vm.fail("systemctl is-active hydra-worker")
        vm.succeed("systemctl start hydra-worker")
        vm.wait_for_open_port(route["port"], timeout=timedelta(seconds=60))
        actors[vm.name] = vm.succeed("systemctl show -p InvocationID --value hydra-worker").strip()
    assert len(set(actors.values())) == 2 and all(re.fullmatch("[0-9a-f]{32}", actor) for actor in actors.values())
    for slot, route in data["workers"].items():
        worker = route["host"]
        claimant = data["slots"][slot]["claimant"]
        if worker == "worker1":
            status, error = challenge(control, worker, claimant, actors["worker2"])
            assert status and "route did not confirm the expected systemd invocation" in error, error
        status, reply = challenge(control, worker, claimant, actors[worker])
        assert status == 0, reply
        registration = json.loads(reply)
        assert registration["status"] == "registered" and registration["admitted"] == actors[worker], registration
    # Advertise via the installed service, never by editing the live policies.
    control.succeed("systemctl start hydra-host-group")
    peer.succeed(
        f"hydra-scheduler-postgres inspect-managed-host-group {RUNTIME}/host-group.json | "
        "jq -e '.members | length == 2 and all(.[]; .readyForLaunch)'"
    )
    nodes["admin"].succeed(OPERATOR + "checkpoint")
    for vm in (control, peer):
        vm.succeed("systemctl start hydra-fleet.target", "hydra-fleet-ready")


def request(host, path, payload):
    body = "" if payload is None else "--json " + shlex.quote(json.dumps(payload))
    output = host.succeed(f"curl -q -fsS --max-time 15 {CURL_STATUS} {body} http://localhost:8080{path}")
    return curl_reply(path, output)


def workload(admin, control, peer, workers, staging_url):
    expected = {}
    for lane in "ab":
        drv = control.succeed(f"readlink -f {RUNTIME}/sources/{lane}.drv").strip()
        assert store_name(drv) == f"hydra-fleet-{lane}.drv"
        output = control.succeed(f"nix-store -q --outputs {drv}").strip()
        assert store_name(output) == f"hydra-fleet-{lane}"
        expected[lane] = output
        for worker in workers:
            worker.succeed(f"test ! -e {drv}", f"test ! -e {output}")

    # Delimit the fault by deployment actions, not private SQL or timing:
    # accept on control, and let only the surviving peer process the request.
    for vm in (control, peer):
        vm.succeed("systemctl stop hydra-reconcile-a")
    gateway = control

    def send(path, payload):
        return request(gateway, path, payload)

    first = DemoRun(send, "a", "probe-a", force=True)
    process = control.process
    control.crash()
    assert process is not None and process.poll() is not None
    gateway = peer
    first.replay()
    # Both cold workers must still have a route to signed derivations via
    # their unchanged local HAProxy address, now backed only by the peer.
    for worker in workers:
        worker.wait_until_succeeds(
            f"curl -fsS --max-time 5 {staging_url}/nix-cache-info", timeout=timedelta(seconds=45)
        )
    peer.succeed("systemctl start hydra-reconcile-a", "hydra-fleet-ready")
    second = DemoRun(send, "b", "probe-b", force=True)
    for run in (first, second):
        assert run.wait(300) == expected[run.lane]
        run.replay()
        assert any(
            vm.execute(f"test -f {run.output} && echo {run.lane} | cmp - {run.output}")[0] == 0 for vm in workers
        )
    # A completed build can precede the last release. Retry only the read.
    admin.wait_until_succeeds(OPERATOR + "verify-released --controller peer", timeout=timedelta(seconds=120))
    admin.succeed(OPERATOR + "checkpoint --controller peer", OPERATOR + "verify-settled --controller peer")
    return first, second


def recover(receiver, record, profiles, output, lane, trigger):
    directory = f"/tmp/recovery-{lane}"
    receiver.succeed(f"mkdir -m 700 {directory}")
    profile = f"{RUNTIME}/recover.json"
    command = f"hydra-managed-warm-issuer-postgres --recover-published-from-cache {profile} {trigger}"
    # The right signer name with a different key must be refused, and the
    # receiver must still be cold for the actual import.
    keys = record["bindings"]["keys"]
    wrong_key = keys["artifact"].split(":")[0] + ":" + keys["staging"]["control"].split(":")[1]
    transfer(receiver, profile, json.dumps(profiles[lane] | {"trustedPublicKey": wrong_key}))
    error = receiver.fail(command + " 2>&1")
    assert f"path '{output}' is untrusted" in error and '"confirmed"' not in error and '"skipped"' not in error, error
    receiver.succeed(f"test ! -e {output}")
    transfer(receiver, profile, json.dumps(profiles[lane]))
    confirmed = confirmed_recovery(
        receiver.succeed(command),
        history=record["receipt_" + lane]["managedWarmQueue"]["wireHistory"],
        directory=directory,
        destination="systemd-receiver",
    )
    return confirmed["path"]


def run(data, nodes, subtest):
    if not __debug__:
        raise RuntimeError("NixOS deployment checks require Python assertions")
    assert set(nodes) == {"admin", "infra", "receiver", *data["applications"]}
    admin, infra, receiver = nodes["admin"], nodes["infra"], nodes["receiver"]
    applications = [nodes[name] for name in data["applications"]]
    workers = [nodes[route["host"]] for route in data["workers"].values()]
    with subtest("Bootstrap PostgreSQL over TLS and pin all application SSH hosts"):
        storage = Storage(infra=infra, **data["storage"])
        storage.start_storage()
        for vm in applications:
            vm.start()
        pin_hosts(admin, applications)
        reader = bootstrap(admin, storage)
    with subtest("Install over SSH, recover the roster receipt and require a checkpoint before activation"):
        record = install(admin, applications, infra, data["observer_password"])
    with subtest("Challenge real worker invocations before advertising either route"):
        start_workers(nodes, data)
    with subtest("Lose the accepting controller, replay on its peer and build both demo jobsets"):
        runs = workload(admin, nodes["control"], nodes["peer"], workers, data["staging_url"])
    with subtest("Recover both signed outputs on a separate cold, read-only receiver"):
        infra.succeed("su - postgres -c 'psql -Xq -v ON_ERROR_STOP=1 -f /etc/receiver-grants.sql'")
        profiles = json.loads(admin.succeed("nix-instantiate --eval --strict --json /etc/recovery.nix"))
        receiver.wait_for_unit("multi-user.target")
        transfer(receiver, f"{RUNTIME}/aws", reader)
        receiver.succeed(
            f"ln -s /etc/hydra-receiver.conf {RUNTIME}/pg.conf",
            f"test ! -e {RUNTIME}/signing",
            f"test ! -e {RUNTIME}/input-key",
        )
        for run in runs:
            receiver.succeed(f"test ! -e {run.output}")
            run.recover(partial(recover, receiver, record, profiles, run.output))
            receiver.succeed(f"echo {run.lane} | cmp - {run.output}")
