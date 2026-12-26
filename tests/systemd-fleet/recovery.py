import json

from runner import confirmed_recovery

from .setup import DIRECTORY, OPERATOR_CMD, Fleet, write


def receiver_is_cold(fleet: Fleet, path):
    return fleet.receiver.execute(f"test ! -e {path}")[0] == 0


def recover(fleet: Fleet, lane, tid):
    # The receiver has no builder disk, staging input key or publisher credentials.
    receipt = fleet.receipts[lane]
    profile = fleet.render(
        "recoveryConfig",
        receipt=receipt,
        trustedPublicKey=fleet.cache_pub,
        directory=f"/tmp/recover-{tid}",
        receiver="probe-receiver",
        **fleet.cache,
    )
    write(fleet.receiver, "recover", profile)
    job = fleet.jobs[tid]
    path = fleet.outputs[job]
    # A successful mkdir must never mask a warm output or a signing key.
    assert receiver_is_cold(fleet, path), f"Receiver is not cold for {path}"
    fleet.receiver.succeed(
        f"test ! -e {DIRECTORY}/signing", f"test ! -e {DIRECTORY}/input-key", f"mkdir -m 700 /tmp/recover-{tid}"
    )
    issue = f"hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover.json {tid}"
    first = confirmed_recovery(fleet.receiver.succeed(issue))
    fleet.receiver.succeed(f"test $(cat {path}) = {job}")
    assert not receiver_is_cold(fleet, path), f"Warm receiver incorrectly qualified as cold for {path}"
    # A second lookup against this receiving store and registry must
    # reuse the same retained closure, not count as a second cold recovery.
    assert first['reference'] and first['narHash'] and int(first['narSize']) > 0
    again = json.loads(fleet.receiver.succeed(issue))
    assert again == (first | {'status': 'skipped'}), (tid, first, again)
    return fleet.recoveries.record(lane, tid, first, directory=f"/tmp/recover-{tid}")


def audit_balances(fleet: Fleet, ledger=None, *, unfinished=0, held=0):
    # Run the packaged, least-privileged check, not a local count with DBA
    # access. An installation can be compatible while work is outstanding.
    commands = [OPERATOR_CMD + f'{verb} --controller {fleet.active.name}' for verb in ('verify-released', 'verify-settled')]
    if ledger is None:
        fleet.admin.succeed(*commands)
        return
    expected = {db: dict(unfinished=0, held=0, unpaired=0) for db in ('managed', 'ledger_a', 'ledger_b')}
    expected[ledger].update(unfinished=unfinished, held=held)
    for cmd in commands:
        result = fleet.admin.fail(cmd + ' 2>&1')
        assert 'outstanding ledger obligations: ' + json.dumps(expected, sort_keys=True) in result, result
