"""One SSH installation, loss of the accepting controller and independent recovery."""

import json
import re
import shlex
from datetime import timedelta
from pathlib import Path

import assignment
import host_identity
import runner
from bootstrap import provision_garage, start_storage, transfer
from runner import CURL_STATUS, DemoRun, confirmed_reference, curl_reply, output_name, store_name
from static_operator import registration_receipt

STATE = "/root/operator"
OPERATOR = f"hydra-fleet-operator {STATE} "
RUNTIME = "/run/hydra-fleet"


def pin_hosts(admin, applications):
    admin.wait_for_unit("multi-user.target")
    admin.succeed(
        f"install -d -m 700 {STATE} {STATE}/inputs",
        f"ssh-keygen -q -t ed25519 -N '' -f {STATE}/identity",
    )
    public = admin.succeed(f"cat {STATE}/identity.pub")
    # The NixOS test channel is the independent trust root, not the transport
    # used by hydra-fleet-operator to inspect and install the application roles.
    pins = []
    for vm in applications:
        vm.wait_for_unit("multi-user.target")
        vm.wait_for_unit("sshd.service")
        vm.succeed("install -d -m 700 /root/.ssh", f"test ! -e {RUNTIME}/pg.conf")
        transfer(vm, "/root/.ssh/authorized_keys", public)
        key = vm.succeed("cut -d' ' -f1-2 /etc/ssh/ssh_host_ed25519_key.pub").strip()
        pins.append(f"{vm.name} {key}\n")
    transfer(admin, f"{STATE}/known_hosts", "".join(pins))


def bootstrap(admin, infra, data):
    inputs = f"{STATE}/inputs"
    transfer(admin, f"{STATE}/admin-password", data["adminPassword"])
    transfer(admin, f"{inputs}/ca.pem", infra.succeed(f"cat {data['tlsCa']}"))
    for role, password in data["passwords"].items():
        transfer(admin, f"{inputs}/password-{role}", password)
    admin.succeed(OPERATOR + "bootstrap")
    assert "database or role already present" in admin.fail(OPERATOR + "bootstrap 2>&1")
    admin.succeed(f"rm {STATE}/admin-password")
    infra.succeed("PGHOST=infra check-db-access")
    publisher, reader = provision_garage(infra)
    infra.succeed("hydra-k3s-garage check-receiver-write")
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
    runner.check_workload(record["bindings"])
    for lane in "ab":
        receipt = record["receipt_" + lane]
        assert (receipt["project"], receipt["jobset"]) == (runner.PROJECT, lane)
        runner.check_job(lane, receipt["managedWarmQueue"])
    infra.succeed("su - postgres -c 'psql -Xq -v ON_ERROR_STOP=1 -f /etc/observer-grants.sql'")
    transfer(admin, f"{STATE}/inputs/observer-password", password)
    assert "missing progress witness" in admin.fail(OPERATOR + "activate 2>&1")
    for vm in applications:
        vm.fail("systemctl is-active hydra-fleet.target")
    admin.succeed(OPERATOR + "checkpoint", OPERATOR + "verify-settled", OPERATOR + "preflight")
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


def wait_for_lanes(vm):
    # The aggregate /ready route needs only one jobset. We need both.
    for lane in "ab":
        path = f"/api/v1/jobsets/{runner.PROJECT}/{lane}/ready"
        result = vm.wait_until_succeeds(
            f"curl -q -fsS --max-time 5 {CURL_STATUS} http://localhost:8080{path}", timeout=timedelta(seconds=60)
        )
        assert runner.same(curl_reply(path, result), {"ready": True})


def start_workers(nodes, data):
    control, peer = nodes["control"], nodes["peer"]
    # As for first-start, never stop already-armed controllers to simulate
    # a virgin fleet. Startup must advertise through the installed timers.
    for vm in (control, peer):
        vm.succeed("test ! -e /var/lib/hydra-fleet-install/armed")
        for unit in ("gateway", "scheduler", "host-group.timer", "host-group"):
            vm.succeed(f'test "$(systemctl is-active hydra-{unit})" = inactive')
    actors = {}
    for route in data["workers"].values():
        vm = nodes[route["host"]]
        vm.fail("systemctl is-active hydra-worker")
        worker = runner.decode(vm.succeed(f"cat {RUNTIME}/worker.json"))
        assert worker["launchScopes"] == [{"key": "builder", "systems": [data["system"]]}]
        vm.succeed("systemctl start hydra-worker")
        vm.wait_for_open_port(route["port"], timeout=timedelta(seconds=60))
        actors[vm.name] = vm.succeed("systemctl show -p InvocationID --value hydra-worker").strip()
    assert len(set(actors.values())) == 2 and all(re.fullmatch("[0-9a-f]{32}", actor) for actor in actors.values())
    group = runner.decode(control.succeed(f"cat {RUNTIME}/host-group.json"))
    seats = {}
    for slot, route in data["workers"].items():
        worker = route["host"]
        claimant = data["slots"][slot]["claimant"]
        if worker == "worker1":
            status, error = challenge(control, worker, claimant, actors["worker2"])
            assert status and "route did not confirm the expected systemd invocation" in error, error
        status, reply = challenge(control, worker, claimant, actors[worker])
        assert status == 0, reply
        registration = runner.decode(reply)
        registration_receipt(registration, group | {"claimant": claimant}, actors[worker])
        assert registration["gateOpenedUnadvertised"] is True
        seats[claimant] = (data["slots"][slot]["operation"], actors[worker], nodes[worker])
    inspect = f"hydra-scheduler-postgres inspect-managed-host-group {RUNTIME}/host-group.json"
    initial = runner.decode(peer.succeed(inspect))
    for claimant, (_, actor, _) in seats.items():
        member = host_identity.member(initial, claimant)
        assert member["admitted"] == actor and member["action"] == "advertise" and member["directoryRevision"] == 0
    nodes["admin"].succeed(OPERATOR + "activate")
    for vm in (control, peer):
        vm.wait_for_unit("hydra-host-group.timer", timeout=timedelta(seconds=60))
        wait_for_lanes(vm)
    peer.wait_until_succeeds(
        f"{inspect} | jq -e 'all(.members[]; .readyForLaunch == true)'", timeout=timedelta(seconds=90)
    )
    report = runner.decode(peer.succeed(inspect))
    assert len(report["members"]) == len(seats) == len(data["workers"])
    for slot, route in data["workers"].items():
        claimant = data["slots"][slot]["claimant"]
        member = host_identity.member(report, claimant)
        actor = actors[route["host"]]
        host_identity.check_route(member, actor)
        host_identity.exclusive(report, member, actor)
        assert member["host"] == route["host"] and member["port"] == route["port"]
        assert member["live"] == actor and member["readyForLaunch"] is True and member["held"] is False
    nodes["admin"].succeed(OPERATOR + "checkpoint")
    return seats


def request(host, path, payload):
    body = "" if payload is None else "--json " + shlex.quote(json.dumps(payload))
    output = host.succeed(f"curl -q -sS --max-time 15 {CURL_STATUS} {body} http://localhost:8080{path}")
    return curl_reply(path, output)


def contents(lane, path):
    if runner.WORKLOAD is None:
        text = lane + "\n"
    else:
        text = {"a": "* Reproducible builds (build)\n* Signed storage (storage)\n",
                "b": '{"build":"Reproducible builds","storage":"Signed storage"}\n'}[lane]
    lines = shlex.join(text.splitlines())
    return f"test -f {path} && test ! -L {path} && printf '%s\\n' {lines} | cmp - {path}"


def winner(peer, run, seats, catalog):
    schedule = f"{RUNTIME}/lane-{run.lane}-schedule.json"
    row = runner.decode(peer.succeed(
        f"timeout 30 hydra-scheduler-postgres inspect-assignment-managed-warm-group "
        f"{schedule} {shlex.quote(run.trigger_id)} --single-selection"))
    assignment.validate(row, runner.PROJECT, run.lane, run.trigger_id)
    assert row["invocation"] == str(run.run_id) and row["state"] == "succeeded" and not row["occupied"]
    grant, = (g for g in row["assignments"] if g["operation"] == row["winning"])
    operation, actor, worker = seats[grant["claimant"]]
    assert grant["operation"] == operation and grant["actor"] == actor and not grant["held"]
    assert grant["launch"] == "retired-claimed" and grant["quiet"] == "whole-action-joined"
    if catalog is not None:
        worker.succeed(f"nix-store --check-validity {catalog}", f"test -f {catalog}")
    worker.succeed(contents(run.lane, run.output))
    return row["request"], row["generation"], str(grant["assignment"])


def workload(admin, control, peer, workers, data, history):
    expected = {}
    catalog = None
    for lane in "ab":
        drv = control.succeed(f"readlink -f {RUNTIME}/sources/{lane}.drv").strip()
        assert store_name(drv) == output_name(lane) + ".drv"
        assert control.succeed(f"nix-store -q --binding system {drv}").strip() == data["system"]
        output = control.succeed(f"nix-store -q --outputs {drv}").strip()
        assert store_name(output) == output_name(lane)
        expected[lane] = drv, output
        if runner.WORKLOAD is not None:
            data_path = control.succeed(f"nix-store -q --binding catalog {drv}").strip()
            assert store_name(data_path) == "catalog.json" and catalog in (None, data_path)
            catalog = data_path
    for worker in workers:
        for drv, output in expected.values():
            worker.succeed(f"test ! -e {drv}", f"test ! -e {output}")
        if catalog is not None:
            # A shared store could expose a path even without registering it.
            worker.succeed(f"test ! -e {catalog} && test ! -L {catalog}")
            worker.fail(f"nix-store --check-validity {catalog}")

    # Delimit the fault by deployment actions, not private SQL or timing:
    # accept on control, and let only the surviving peer process the request.
    for vm in (control, peer):
        vm.succeed("systemctl stop hydra-reconcile-a")
    gateway = control

    def send(path, payload):
        return request(gateway, path, payload)

    trigger = f"v2-{history}-probe-a"
    if runner.WORKLOAD is None:
        first = DemoRun(send, "a", trigger, force=True)
    else:
        # Discard the receipt; the peer must recover it from the original intent.
        payload = shlex.quote(json.dumps({"triggerId": trigger, "force": True}))
        status = control.succeed(f"curl -q -fsS --max-time 15 -o /dev/null -w '%{{http_code}}' --json {payload} "
                                 f"http://localhost:8080/api/v1/jobsets/{runner.PROJECT}/a/trigger")
        assert status.strip() == "202"
    process = control.process
    control.crash()
    assert process is not None and process.poll() is not None
    gateway = peer
    # Establish persistence independently, before any lookup or replay can
    # mask a lost registration. The later checkpoint must retain this fact.
    admin.succeed(OPERATOR + "checkpoint --controller peer")
    accepted = runner.decode(admin.succeed(f"cat {STATE}/progress.json"))["facts"]
    assert len(accepted["source_a"]) == 1 and accepted["source_b"] == []
    wait_for_lanes(peer)
    if runner.WORKLOAD is not None:
        first = DemoRun(send, "a", trigger, force=True, lookup_only=True)
    first.replay()
    # Both cold workers must still have a route to signed derivations via
    # their unchanged local HAProxy address, now backed only by the peer.
    for worker in workers:
        worker.wait_until_succeeds(
            f"curl -fsS --max-time 5 {data['staging_url']}/nix-cache-info", timeout=timedelta(seconds=45)
        )
    peer.succeed("systemctl start hydra-reconcile-a", "hydra-fleet-ready")
    wait_for_lanes(peer)
    second = DemoRun(send, "b", f"v2-{history}-probe-b", force=True)
    for run in (first, second):
        drv, output = expected[run.lane]
        assert run.wait(300) == output
        assert run.read()["builds"][0]["derivationPath"] == drv
        run.replay()
        try:
            send(run.base + "/trigger/lookup", run.payload | {"force": False})
        except runner.UnexpectedStatus as error:
            assert error.status == 409 and runner.decode(error.body)["code"] == "trigger_conflict"
        else:
            raise AssertionError("changed force matched the original trigger")
    # A completed build can precede the last release. Retry only the read.
    admin.wait_until_succeeds(OPERATOR + "verify-released --controller peer", timeout=timedelta(seconds=120))
    admin.succeed(OPERATOR + "checkpoint --controller peer", OPERATOR + "verify-settled --controller peer")
    facts = runner.decode(admin.succeed(f"cat {STATE}/progress.json"))["facts"]
    assert facts["source_a"] == accepted["source_a"] and len(facts["source_b"]) == 1
    return (first, second), catalog


def recover(receiver, record, profiles, output, lane, trigger, coordinates):
    directory = f"/tmp/recovery-{lane}"
    receiver.succeed(f"mkdir -m 700 {directory}")
    profile = f"{RUNTIME}/recover.json"
    command = f"hydra-managed-warm-issuer-postgres --recover-published-from-cache {profile} {trigger}"
    # The right signer name with a different key must be refused, and the
    # receiver must still be cold for the actual import.
    keys = record["bindings"]["keys"]
    wrong_key = keys["artifact"].split(":")[0] + ":" + keys["staging"]["control"].split(":")[1]

    def reject_wrong_key():
        transfer(receiver, profile, json.dumps(profiles[lane] | {"trustedPublicKey": wrong_key}))
        assert not receiver.fail(f"{command} 2>{directory}.err").strip()
        error = receiver.succeed(f"cat {directory}.err")
        assert f"path '{output}' is untrusted" in error and '"confirmed"' not in error and '"skipped"' not in error, error
        transfer(receiver, profile, json.dumps(profiles[lane]))

    reject_wrong_key()
    receiver.succeed(f"test ! -e {output} && test ! -L {output}")
    profile_data = record["receipt_" + lane]["managedWarmQueue"]
    confirmed = runner.decode(receiver.succeed(command))
    reference = confirmed_reference(
        confirmed, history=profile_data["wireHistory"], directory=directory, destination="systemd-receiver"
    )
    assert confirmed["path"] == output
    assert reference["key"] == "-".join(("published", profile_data["wireHistory"], *coordinates))

    def retained():
        assert receiver.succeed(f"nix hash path --type sha256 {output}").strip() == confirmed["narHash"]

    retained()
    reject_wrong_key()
    retained()
    assert runner.same(runner.decode(receiver.succeed(command)), confirmed | {"status": "skipped"})
    retained()
    receiver.succeed(contents(lane, output))


def run(data, nodes, subtest):
    if not __debug__:
        raise RuntimeError("NixOS deployment checks require Python assertions")
    assert set(nodes) == {"admin", "infra", "receiver", *data["applications"]}
    admin, infra, receiver = nodes["admin"], nodes["infra"], nodes["receiver"]
    applications = [nodes[name] for name in data["applications"]]
    workers = [nodes[route["host"]] for route in data["workers"].values()]
    with subtest("Bootstrap PostgreSQL over TLS and pin all application SSH hosts"):
        infra.wait_for_unit("register-nix-paths.service", timeout=timedelta(seconds=120))
        start_storage(infra, data["garagePort"])
        for vm in applications:
            vm.start()
        pin_hosts(admin, applications)
        reader = bootstrap(admin, infra, data)
    with subtest("Install over SSH, recover the roster receipt and require a checkpoint before activation"):
        record = install(admin, applications, infra, data["observer_password"])
    with subtest("Challenge real worker invocations before advertising either route"):
        seats = start_workers(nodes, data)
    with subtest("Lose the accepting controller, replay on its peer and build both jobsets"):
        history = record["receipt_a"]["managedWarmQueue"]["wireHistory"]
        runs, catalog = workload(admin, nodes["control"], nodes["peer"], workers, data, history)
        winners = {run.lane: winner(nodes["peer"], run, seats, catalog) for run in runs}
        assert winners["a"][0] != winners["b"][0]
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
            narinfo = Path(run.output).name[:32] + ".narinfo"
            infra.succeed(f"hydra-k3s-garage check-anonymous {shlex.quote(narinfo)}")
            receiver.succeed(f"test ! -e {run.output} && test ! -L {run.output}")
            recover(receiver, record, profiles, run.output, run.lane, run.trigger_id, winners[run.lane])
