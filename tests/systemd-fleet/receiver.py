# Peer-loss installation only. An independently recorded exact receipt
# does not establish that the cache satisfies the receiver's trust policy.
with subtest('Reject the wrong artifact key both before first import and after local retention'):
    assert not db_nodes and lose_peer and loss.output == outputs['resumed']
    assert reused_pub != cache_pub and reused_pub.split(':')[0] == cache_pub.split(':')[0] == 'artifacts-1'
    assert active is control and all(vm.process is None or vm.process.poll() is not None for vm, _ in workers)
    receiver.shutdown()
    receiver.start()
    receiver.wait_for_unit('multi-user.target')
    secret(receiver, 'aws', recv_creds)
    receiver.succeed(f'ln -s /etc/hydra-receiver.conf {directory}/pg.conf',
                     f'test ! -e {directory}/signing', f'test ! -e {directory}/input-key')
    path = outputs['resumed']
    tid = loss.trigger_id
    local = f'/tmp/recover-{tid}'
    receiver.succeed(f'mkdir -m 700 {local}')
    assert receiver_is_cold(path)
    issue = f'hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover.json {tid}'

    def recover_with(key, *, reject=False):
        profile = render('recoveryConfig', receipt=receipts[loss.lane], trustedPublicKey=key,
                         directory=local, receiver='probe-receiver', **cache)
        write(receiver, 'recover', profile)
        if reject:
            error = receiver.fail(issue + ' 2>&1')
            assert f"path '{path}' is untrusted" in error, error
            assert '"confirmed"' not in error and '"skipped"' not in error, error
            return None
        return json.loads(receiver.succeed(issue))

    # The wrong public key is a genuine, distinct key under the expected
    # name. A name check alone cannot expose the mismatch.
    recover_with(reused_pub, reject=True)
    assert receiver_is_cold(path)
    first = recover_with(cache_pub)
    assert recoveries.record(loss.lane, tid, first, directory=local) == path
    receiver.succeed(f'test $(cat {path}) = resumed')
    assert not receiver_is_cold(path)
    recover_with(reused_pub, reject=True)
    assert recover_with(cache_pub) == (first | {'status': 'skipped'})
    assert settled_fleet(infra, finished, loss.run_id, recoveries=recoveries, reassigned=lost.run_id, unused=unused_id,
                         physical=physical) == snapshot
    print('Same-name wrong artifact key refused cold and retained; same directory, exact confirmation and replay')
