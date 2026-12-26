import json
import shlex
from functools import partial

from .boot import connect_operator, restore_inputs
from .evidence import Installed, Prepared, Settlement
from .recovery import recover
from .setup import DIRECTORY, OPERATOR_CMD, STATE_DIR, Fleet, secret


# Only the ordinary single-database VM test. Keep the original PostgreSQL
# and Garage disks but none of the seven application and operator disks.
def clone_database(fleet: Fleet, source, earlier):
    # Clone the initial schema, histories, allocation and observer view through
    # a consistent pg_dump. No need for exclusive access to the live registry.
    fleet.dba_sql(
        f'CREATE DATABASE {earlier} OWNER hydra_control;\n'
        f'REVOKE ALL ON DATABASE {earlier} FROM PUBLIC;\n'
        f'GRANT CONNECT ON DATABASE {earlier} TO hydra_observer;'
    )
    fleet.dba(f'set -o pipefail; pg_dump -Fc {source} | pg_restore --exit-on-error --dbname={earlier}')


def contrast_winning_work(fleet: Fleet, lost):
    # Earlier managed is a pg_dump clone only. Move the real winning work
    # and its result together to another path; keep the child citation
    # and all delivery tokens intact. Nothing is sent to Hydra or committed.
    def audit(mutation=''):
        sql = f"""BEGIN;
          {mutation}
          SET LOCAL ROLE hydra_observer;
          SELECT row_to_json(v) FROM fleet_evidence.delivery v;
          ROLLBACK;"""
        value = json.loads(fleet.dba('psql -XqAt -v ON_ERROR_STOP=1 earlier_managed -c ' + shlex.quote(sql)))
        return value['invalid'], sorted(value['tokens'])

    invalid, tokens = audit()
    assert invalid == 0 and len(tokens) == 3
    change = """
        CREATE TEMP TABLE mismatch ON COMMIT DROP AS
          SELECT b.request_id, (convert_from(b.evidence,'UTF8')::jsonb #>> '{firstEvaluation,1,1}')::jsonb
                 ->> 'drvPath' AS drv FROM hydra_realization_registration.bindings b WHERE invocation=1;
        UPDATE hydra_resource_reserved.recoverable_grants g
          SET descriptor = convert_to(replace(convert_from(g.descriptor,'UTF8'), m.drv, m.drv || '.other'), 'UTF8')
          FROM mismatch m WHERE g.request_id=m.request_id;
    """
    assert audit(change) == (1, tokens)
    assert audit(
        change
        + """
        UPDATE hydra_resource_reserved.recoverable_requests r
          SET success_reference = convert_to(replace(convert_from(r.success_reference,'UTF8'), m.drv, m.drv || '.other'), 'UTF8')
          FROM mismatch m WHERE r.request_id=m.request_id;
    """
    ) == (1, tokens)
    # Hold the transferred bytes, descriptor and result fixed. Neither
    # changing the derivation cited nor adding a second out is legitimate.
    for key, value in [('derivation', '"other.drv"'), ('outputs', '[["out",null],["out",null]]')]:
        assert audit(f"""
            UPDATE hydra_realization_registration.bindings
               SET evidence = convert_to(jsonb_set(convert_from(evidence,'UTF8')::jsonb,
                 '{{headlessReport,{key}}}', '{value}'::jsonb)::text,'UTF8')
             WHERE invocation=1;
        """) == (1, tokens), key
    # A valid descriptor and result for another root must not overrule
    # the producer's out. Keep native.binding.descriptor byte-identical to
    # the altered grant in the coordinated case. Operate only on the clone.
    replace_path = f"""
        UPDATE hydra_resource_reserved.recoverable_requests r
          SET success_reference = convert_to(replace(convert_from(success_reference,'UTF8'),
                                                      '{fleet.outputs['a']}', '{fleet.outputs['b']}'), 'UTF8')
          FROM hydra_realization_registration.bindings b WHERE b.request_id=r.request_id AND b.invocation=1;
    """
    assert audit(
        replace_path
        + f"""
        UPDATE hydra_resource_reserved.recoverable_grants g
          SET descriptor = convert_to(replace(convert_from(descriptor,'UTF8'),
                                               '{fleet.outputs['a']}', '{fleet.outputs['b']}'), 'UTF8')
          FROM hydra_realization_registration.bindings b WHERE b.request_id=g.request_id AND b.invocation=1;
    """
    ) == (1, tokens)
    for key, value in [('path', fleet.outputs['b']), ('narHash', ''), ('narSize', 0), ('narSize', '1')]:
        assert audit(f"""
            UPDATE hydra_resource_reserved.recoverable_requests r
               SET success_reference = convert_to(jsonb_set(convert_from(success_reference,'UTF8')::jsonb,
                 '{{result,{key}}}', '{json.dumps(value)}'::jsonb)::text,'UTF8')
              FROM hydra_realization_registration.bindings b WHERE b.request_id=r.request_id AND b.invocation=1;
        """) == (1, tokens), key
    assert audit(f"""
        UPDATE hydra_resource_reserved.recoverable_grants g
           SET descriptor = convert_to(replace(convert_from(descriptor,'UTF8'),
                                               '{fleet.outputs['interrupted']}', '{fleet.outputs['a']}'), 'UTF8')
          FROM hydra_realization_registration.bindings b
         WHERE b.request_id=g.request_id AND b.invocation={lost.run_id} AND g.assignment=0;
    """) == (1, tokens)
    # Same actor, hold, winner, result, work and delivery token. A
    # nonempty byte string alone cannot settle an earlier assignment.
    for forged in (
        "'timeout'",
        "'host-terminated:qemu:machine:other:qemu-exit-42'",
        "'host-terminated:qemu:machine:' || convert_from(instance,'UTF8') || ':timed-out'",
    ):
        assert audit(f"""
            UPDATE hydra_resource_reserved.launches l
               SET quiet_evidence = convert_to({forged}, 'UTF8')
              FROM hydra_realization_registration.bindings b
             WHERE b.request_id=l.request_id AND b.invocation={lost.run_id} AND l.assignment=0;
        """) == (1, tokens), forged
    assert audit(f"""
        UPDATE hydra_resource_reserved.recoverable_grants g SET expected='9'
          FROM hydra_realization_registration.bindings b
         WHERE b.request_id=g.request_id AND b.invocation={lost.run_id} AND g.assignment=1;
    """) == (1, tokens)
    print('Delivery audit: refused wrong actor, timeout and broken assignment link on the isolated clone')
    print('Delivery audit: refused a swapped path, coordinated path, stale prior route and invalid NAR metadata')
    assert audit() == (0, tokens)


def empty_applications(fleet: Fleet):
    for host in fleet.applications:
        host.succeed(
            'test ! -e /var/lib/hydra-fleet-install/credentials',
            'test ! -e /var/lib/hydra-fleet-install/config',
            'test ! -e /var/lib/hydra-fleet-install/armed',
        )
        host.fail('systemctl is-active hydra-worker hydra-gateway hydra-evaluator')


def restore_all(fleet: Fleet, prepared: Prepared, installed: Installed, reconstructed, settlement: Settlement):
    # No charged-worker recovery or automatic re-admission is authorized.
    assert not fleet.launch_rows('s.held')
    settled = sorted(fleet.launch_rows('true'))
    assert (
        fleet.active is fleet.peer
        and fleet.primary is fleet.control
        and reconstructed is not None
        and reconstructed.poll() is not None
    )
    fleet.admin.fail(OPERATOR_CMD + 'checkpoint --controller worker1')
    fleet.admin.succeed(OPERATOR_CMD + 'checkpoint --controller peer', OPERATOR_CMD + 'verify --controller peer')
    progress = fleet.admin.succeed(f'cat {STATE_DIR}/progress.json')
    now = json.loads(progress)['facts']
    assert all(now.values()) and len(now['source_a']) == len(now['source_b']) == 2
    fleet.admin.shutdown()
    fleet.receiver.shutdown()
    for vm in fleet.applications:
        if vm.process is not None and vm.process.poll() is None:
            vm.shutdown()
        assert vm.process is None or vm.process.poll() is not None
        if vm.name not in fleet.hosts:
            disk = vm.state_dir / ('controller.qcow2' if vm in fleet.controls else 'evaluator.qcow2')
            assert disk.is_file() and not disk.is_symlink()
            disk.unlink()
        vm.start()
    fresh = {}
    pins = connect_operator(fleet, fleet.applications, fresh)
    assert all(fresh[vm.name] != prepared.host_keys[vm.name] for vm in fleet.applications)
    fleet.active = fleet.control
    empty_applications(fleet)
    # The operator restoring services has neither a signer nor worker credentials.
    withheld = {'artifacts', 'garage', 'password-worker'}
    reduced = {k: v for k, v in prepared.operator_inputs.items() if k not in withheld}
    restore_inputs(fleet, reduced | {'observer-password': installed.observer_password}, pins, prepared.keys)
    secret(fleet.admin, 'completed.json', json.dumps(installed.completed), STATE_DIR)
    assert 'missing progress witness' in fleet.admin.fail(OPERATOR_CMD + 'restore-controllers 2>&1')
    pristine = fleet.observe()
    with fleet.machines.subtest('Old directory, identical execution grants: reject revision 1 after revision 2'):
        # Start with the actual backup taken between worker admission and the
        # next submission. No other changes to managed work may explain this
        # refusal. The surviving observer can validate subsequent progress.
        secret(fleet.admin, 'progress.json', settlement.directory_floor, STATE_DIR)
        fleet.admin.succeed(OPERATOR_CMD + 'verify')
        prior = json.loads(settlement.directory_floor)['facts']
        old = fleet.dba('psql -XqAt earlier_managed -c "SELECT digest FROM fleet_evidence.progress ORDER BY digest"')
        assert old.splitlines() == prior['managed']
        fleet.dba_sql('ALTER DATABASE managed RENAME TO current_managed;\nALTER DATABASE earlier_managed RENAME TO managed;')
        assert fleet.observe() == pristine
        for action in ('verify', 'checkpoint', 'restore-controllers'):
            assert 'progress regressed: executor directory' in fleet.admin.fail(OPERATOR_CMD + action + ' 2>&1')
        assert fleet.admin.succeed(f'cat {STATE_DIR}/progress.json') == settlement.directory_floor
        empty_applications(fleet)
        fleet.dba_sql('ALTER DATABASE managed RENAME TO earlier_managed;\nALTER DATABASE current_managed RENAME TO managed;')
        fleet.admin.succeed(OPERATOR_CMD + 'verify')
    secret(fleet.admin, 'progress.json', progress, STATE_DIR)
    fleet.admin.succeed(OPERATOR_CMD + 'verify')
    with fleet.machines.subtest('A locally valid transfer to a different child cannot pass cross-ledger settlement'):
        # The only mutated database here is a throwaway pg_dump copy.
        # Keep the request, grants, ticket, child citation and result intact.
        clone_database(fleet, 'ledger_a', 'wrong_child')
        fleet.dba_sql(r'''\connect wrong_child
          ALTER TABLE hydra_resource_reserved.successor_delivery DISABLE TRIGGER USER;
          UPDATE hydra_resource_reserved.successor_delivery SET child=child+1;
          ALTER TABLE hydra_resource_reserved.successor_delivery ENABLE TRIGGER USER;''')
        assert (
            fleet.read_release_rows('wrong_child', 'SELECT count(*) FROM hydra_resource_reserved.successor_delivery').strip()
            == '1'
        )
        assert fleet.read_release_rows('wrong_child', 'SELECT invalid FROM fleet_evidence.delivery').strip() == '0'
        fleet.dba_sql('ALTER DATABASE ledger_a RENAME TO original_ledger;\nALTER DATABASE wrong_child RENAME TO ledger_a;')
        try:
            assert fleet.observe() == pristine
            assert 'progress regressed: ledger_a' in fleet.admin.fail(OPERATOR_CMD + 'verify-settled 2>&1')
            # The actual floor taken before the transfer lacks this ticket.
            # With that floor the independent comparison must catch it.
            secret(fleet.admin, 'progress.json', settlement.directory_floor, STATE_DIR)
            fleet.admin.succeed(OPERATOR_CMD + 'verify-released')
            assert 'accepted triggers and successful builds differ' in fleet.admin.fail(OPERATOR_CMD + 'verify-settled 2>&1')
            assert fleet.admin.succeed(f'cat {STATE_DIR}/progress.json') == settlement.directory_floor
            empty_applications(fleet)
        finally:
            fleet.dba_sql('ALTER DATABASE ledger_a RENAME TO wrong_child;\nALTER DATABASE original_ledger RENAME TO ledger_a;')
        secret(fleet.admin, 'progress.json', progress, STATE_DIR)
        fleet.admin.succeed(OPERATOR_CMD + 'verify-settled')
    with fleet.machines.subtest('An earlier copy of the same history cannot authorize restoration'):
        # No clients are running. Swap in a genuine earlier database (not
        # a forged operator observation), preserving the original intact.
        fleet.dba_sql('ALTER DATABASE source_a RENAME TO current_a;\nALTER DATABASE earlier_a RENAME TO source_a;')
        assert fleet.observe() == pristine
        for action in ('verify', 'checkpoint', 'restore-controllers'):
            assert 'progress regressed: source_a' in fleet.admin.fail(OPERATOR_CMD + action + ' 2>&1')
        assert fleet.admin.succeed(f'cat {STATE_DIR}/progress.json') == progress
        empty_applications(fleet)
        fleet.dba_sql('ALTER DATABASE source_a RENAME TO earlier_a;\nALTER DATABASE current_a RENAME TO source_a;')
        fleet.admin.succeed(OPERATOR_CMD + 'verify')
    with fleet.machines.subtest('A stale last evaluator login must not partially restore the other three services'):
        # The observer and the public installation remain correct. The last
        # application password alone belongs to another role. Neither a
        # valid observation nor an earlier login authorizes a partial restore.
        secret(fleet.admin, 'password-eval-b', fleet.storage.eval_a_pw, f'{STATE_DIR}/inputs')
        fleet.admin.succeed(OPERATOR_CMD + 'verify-settled')
        message = fleet.admin.fail(OPERATOR_CMD + 'restore-services 2>&1')
        assert f"{fleet.evaluators['b'].name}: hydra-fleet-install check-inputs failed" in message, message
        assert fleet.storage.eval_a_pw not in message and fleet.storage.eval_b_pw not in message
        empty_applications(fleet)
        assert fleet.admin.succeed(f'cat {STATE_DIR}/progress.json') == progress
        assert fleet.observe() == pristine
        secret(fleet.admin, 'password-eval-b', fleet.storage.eval_b_pw, f'{STATE_DIR}/inputs')
    with fleet.machines.subtest('A restored directory in place of the peer installer lock stops both controllers'):
        state = '/var/lib/hydra-fleet-install'
        fleet.peer.succeed(f'install -d -m 0700 {state}', f'mkdir -m 0700 {state}/.lock')
        message = fleet.admin.fail(OPERATOR_CMD + 'restore-controllers 2>&1')
        assert f'{fleet.peer.name}: hydra-fleet-install check-inputs failed' in message, message
        empty_applications(fleet)
        assert fleet.admin.succeed(f'cat {STATE_DIR}/progress.json') == progress
        assert fleet.observe() == pristine
        fleet.peer.succeed(f'rmdir {state}/.lock')  # empty test directory only
    with fleet.machines.subtest('Missing artifact signer blocks new workers but not historical verification'):
        assert 'missing artifact signing key' in fleet.admin.fail(OPERATOR_CMD + 'reinstall 2>&1')
        empty_applications(fleet)
        fleet.admin.succeed(OPERATOR_CMD + 'restore-controllers')
        for vm, _ in fleet.workers:
            vm.fail('systemctl start hydra-worker')
            vm.succeed(f'test ! -e {DIRECTORY}/signing', f'test ! -e {DIRECTORY}/aws')
        fleet.receiver.start()
        fleet.receiver.wait_for_unit('multi-user.target')
        secret(fleet.receiver, 'aws', prepared.recv_creds)
        fleet.receiver.succeed(f'ln -s /etc/hydra-receiver.conf {DIRECTORY}/pg.conf')
        # Only the controllers are online. The issuer has a direct read-only
        # Postgres link; the gateway may still need a live evaluator journal.
        before_evaluators = fleet.runs['a'].read()
        assert before_evaluators['builds'][0]['reportedPath'] == fleet.outputs['a']
        if before_evaluators['evaluation']['status'] != 'succeeded':
            assert before_evaluators['status'] == before_evaluators['evaluation']['status'] == 'pending'
            assert 'Cannot read evaluator journal' in before_evaluators['evaluation']['message']
        for vm in fleet.evaluators.values():
            vm.fail('systemctl is-active hydra-evaluator')
        for run in settlement.finished:
            assert run.output == fleet.outputs[fleet.jobs[run.trigger_id]]
            run.recover(partial(recover, fleet))
        assert sorted(fleet.launch_rows('true')) == settled
        # Now require all terminal statuses independently, without supplying
        # the operator with any execution authority or changing the roster.
        fleet.admin.succeed(OPERATOR_CMD + 'restore-services')
        for name in withheld:
            fleet.admin.succeed(f'test ! -e {STATE_DIR}/inputs/{name}')
        for vm, _ in fleet.workers:
            vm.succeed('test ! -e /var/lib/hydra-fleet-install/credentials')
            vm.fail('systemctl start hydra-worker')
        for run in settlement.finished:
            run.replay()
            assert run.wait(30) == fleet.outputs[fleet.jobs[run.trigger_id]]
        assert sorted(fleet.launch_rows('true')) == settled
    # A verified full backup can repopulate inert workers but is never a
    # live registration. No service starts or reopens an invocation here.
    for name in withheld:
        secret(fleet.admin, name, prepared.operator_inputs[name], f'{STATE_DIR}/inputs')
    fleet.admin.succeed(OPERATOR_CMD + 'reinstall', OPERATOR_CMD + 'verify', OPERATOR_CMD + 'verify-settled')
    for vm in [*fleet.controls, *fleet.evaluators.values()]:
        vm.succeed('hydra-fleet-ready')
    for vm in fleet.applications:
        vm.succeed(
            'test ! -e /var/lib/hydra-fleet-install/journal',
            'test ! -e /var/lib/hydra-fleet-install/setup-a',
            'test ! -e /var/lib/hydra-fleet-install/roster',
        )
    for vm, _ in fleet.workers:
        vm.fail('systemctl is-active hydra-worker')
        vm.succeed(f'test -s {DIRECTORY}/worker.json', 'test ! -e /var/lib/execution')
        assert vm.succeed(f'nix key convert-secret-to-public < {DIRECTORY}/signing').strip() == fleet.cache_pub
    assert fleet.observe() == pristine and sorted(fleet.launch_rows('true')) == settled
