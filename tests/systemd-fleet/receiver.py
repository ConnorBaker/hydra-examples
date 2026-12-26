import json

from rescue import settled_fleet

from .evidence import Prepared, Settlement
from .recovery import receiver_is_cold
from .setup import DIRECTORY, Fleet, secret, write


def reject_wrong_key(fleet: Fleet, prepared: Prepared, settlement: Settlement):
    # Peer-loss installation only. An independently recorded exact receipt
    # does not establish that the cache satisfies the receiver's trust policy.
    with fleet.machines.subtest('Reject the wrong artifact key both before first import and after local retention'):
        assert not fleet.db_nodes and fleet.lose_peer and settlement.loss.output == fleet.outputs['resumed']
        assert (
            prepared.reused_pub != fleet.cache_pub
            and prepared.reused_pub.split(':')[0] == fleet.cache_pub.split(':')[0] == 'artifacts-1'
        )
        assert fleet.active is fleet.control and all(
            vm.process is None or vm.process.poll() is not None for vm, _ in fleet.workers
        )
        fleet.receiver.shutdown()
        fleet.receiver.start()
        fleet.receiver.wait_for_unit('multi-user.target')
        secret(fleet.receiver, 'aws', prepared.recv_creds)
        fleet.receiver.succeed(
            f'ln -s /etc/hydra-receiver.conf {DIRECTORY}/pg.conf',
            f'test ! -e {DIRECTORY}/signing',
            f'test ! -e {DIRECTORY}/input-key',
        )
        path = fleet.outputs['resumed']
        tid = settlement.loss.trigger_id
        local = f'/tmp/recover-{tid}'
        fleet.receiver.succeed(f'mkdir -m 700 {local}')
        assert receiver_is_cold(fleet, path)
        issue = f'hydra-managed-warm-issuer-postgres --recover-published-from-cache /tmp/recover.json {tid}'

        def recover_with(key, *, reject=False):
            profile = fleet.render(
                'recoveryConfig',
                receipt=fleet.receipts[settlement.loss.lane],
                trustedPublicKey=key,
                directory=local,
                receiver='probe-receiver',
                **fleet.cache,
            )
            write(fleet.receiver, 'recover', profile)
            if reject:
                error = fleet.receiver.fail(issue + ' 2>&1')
                assert f"path '{path}' is untrusted" in error, error
                assert '"confirmed"' not in error and '"skipped"' not in error, error
                return None
            return json.loads(fleet.receiver.succeed(issue))

        # The wrong public key is a genuine, distinct key under the expected
        # name. A name check alone cannot expose the mismatch.
        recover_with(prepared.reused_pub, reject=True)
        assert receiver_is_cold(fleet, path)
        first = recover_with(fleet.cache_pub)
        assert fleet.recoveries.record(settlement.loss.lane, tid, first, directory=local) == path
        fleet.receiver.succeed(f'test $(cat {path}) = resumed')
        assert not receiver_is_cold(fleet, path)
        recover_with(prepared.reused_pub, reject=True)
        assert recover_with(fleet.cache_pub) == (first | {'status': 'skipped'})
        assert (
            settled_fleet(
                fleet.infra,
                settlement.finished,
                settlement.loss.run_id,
                recoveries=fleet.recoveries,
                reassigned=settlement.lost.run_id,
                unused=settlement.unused_id,
                physical=settlement.physical,
            )
            == settlement.snapshot
        )
        print('Same-name wrong artifact key refused cold and retained; same directory, exact confirmation and replay')
