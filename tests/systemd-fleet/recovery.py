def receiver_is_cold(path):
    return receiver.execute(f"test ! -e {path}")[0] == 0


def recover(lane, tid):
    # The receiver has no builder disk, staging input key or publisher credentials.
    receipt = receipts[lane]
    profile = render("recoveryConfig", receipt=receipt, trustedPublicKey=cache_pub,
                     directory=f"/tmp/recover-{tid}", receiver="probe-receiver", **cache)
    write(receiver, "recover", profile)
    job = jobs[tid]
    path = outputs[job]
    # A successful mkdir must never mask a warm output or a signing key.
    assert receiver_is_cold(path), f"Receiver is not cold for {path}"
    receiver.succeed(f"test ! -e {directory}/signing", f"test ! -e {directory}/input-key",
                      f"mkdir -m 700 /tmp/recover-{tid}")
    issue = f"hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover.json {tid}"
    first = confirmed_recovery(receiver.succeed(issue))
    receiver.succeed(f"test $(cat {path}) = {job}")
    assert not receiver_is_cold(path), f"Warm receiver incorrectly qualified as cold for {path}"
    # A second lookup against this receiving store and registry must
    # reuse the same retained closure, not count as a second cold recovery.
    assert first['reference'] and first['narHash'] and int(first['narSize']) > 0
    again = json.loads(receiver.succeed(issue))
    assert again == (first | {'status': 'skipped'}), (tid, first, again)
    return recoveries.record(lane, tid, first, directory=f"/tmp/recover-{tid}")


# The VM channel is the out-of-band trust root for the test, not a substitute
# for SSH transport between the operator and the application machines.
state_dir = "/root/operator"
operator_cmd = f"hydra-static-operator {state_dir} "


def audit_balances(ledger=None, *, unfinished=0, held=0):
    # Run the packaged, least-privileged check, not a local count with DBA
    # access. An installation can be compatible while work is outstanding.
    commands = [operator_cmd + f'{verb} --controller {active.name}' for verb in ('verify-released', 'verify-settled')]
    if ledger is None:
        admin.succeed(*commands)
        return
    expected = {db: dict(unfinished=0, held=0, unpaired=0) for db in ('managed', 'ledger_a', 'ledger_b')}
    expected[ledger].update(unfinished=unfinished, held=held)
    for cmd in commands:
        result = admin.fail(cmd + ' 2>&1')
        assert 'outstanding ledger obligations: ' + json.dumps(expected, sort_keys=True) in result, result
