# Only the ordinary single-database VM test. Keep the original PostgreSQL
# and Garage disks but none of the seven application and operator disks.
def clone_database(source, earlier):
    # Clone the initial schema, histories, allocation and observer view through
    # a consistent pg_dump. No need for exclusive access to the live registry.
    dba_sql(f'CREATE DATABASE {earlier} OWNER hydra_control;\n'
            f'REVOKE ALL ON DATABASE {earlier} FROM PUBLIC;\n'
            f'GRANT CONNECT ON DATABASE {earlier} TO hydra_observer;')
    dba(f'set -o pipefail; pg_dump -Fc {source} | pg_restore --exit-on-error --dbname={earlier}')


def contrast_winning_work():
    # Earlier managed is a pg_dump clone only. Move the real winning work
    # and its result together to another path; keep the child citation
    # and all delivery tokens intact. Nothing is sent to Hydra or committed.
    def audit(mutation=''):
        sql = f"""BEGIN;
          {mutation}
          SET LOCAL ROLE hydra_observer;
          SELECT row_to_json(v) FROM fleet_evidence.delivery v;
          ROLLBACK;"""
        value = json.loads(dba('psql -XqAt -v ON_ERROR_STOP=1 earlier_managed -c ' + shlex.quote(sql)))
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
    assert audit(change + """
        UPDATE hydra_resource_reserved.recoverable_requests r
          SET success_reference = convert_to(replace(convert_from(r.success_reference,'UTF8'), m.drv, m.drv || '.other'), 'UTF8')
          FROM mismatch m WHERE r.request_id=m.request_id;
    """) == (1, tokens)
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
                                                      '{outputs['a']}', '{outputs['b']}'), 'UTF8')
          FROM hydra_realization_registration.bindings b WHERE b.request_id=r.request_id AND b.invocation=1;
    """
    assert audit(replace_path + f"""
        UPDATE hydra_resource_reserved.recoverable_grants g
          SET descriptor = convert_to(replace(convert_from(descriptor,'UTF8'),
                                               '{outputs['a']}', '{outputs['b']}'), 'UTF8')
          FROM hydra_realization_registration.bindings b WHERE b.request_id=g.request_id AND b.invocation=1;
    """) == (1, tokens)
    for key, value in [('path', outputs['b']), ('narHash', ''), ('narSize', 0), ('narSize', '1')]:
        assert audit(f"""
            UPDATE hydra_resource_reserved.recoverable_requests r
               SET success_reference = convert_to(jsonb_set(convert_from(success_reference,'UTF8')::jsonb,
                 '{{result,{key}}}', '{json.dumps(value)}'::jsonb)::text,'UTF8')
              FROM hydra_realization_registration.bindings b WHERE b.request_id=r.request_id AND b.invocation=1;
        """) == (1, tokens), key
    assert audit(f"""
        UPDATE hydra_resource_reserved.recoverable_grants g
           SET descriptor = convert_to(replace(convert_from(descriptor,'UTF8'),
                                               '{outputs['interrupted']}', '{outputs['a']}'), 'UTF8')
          FROM hydra_realization_registration.bindings b
         WHERE b.request_id=g.request_id AND b.invocation={lost.run_id} AND g.assignment=0;
    """) == (1, tokens)
    # Same actor, hold, winner, result, work and delivery token. A
    # nonempty byte string alone cannot settle an earlier assignment.
    for forged in ("'timeout'", "'host-terminated:qemu:machine:other:qemu-exit-42'",
                   "'host-terminated:qemu:machine:' || convert_from(instance,'UTF8') || ':timed-out'"):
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


def empty_applications():
    for host in applications:
        host.succeed('test ! -e /var/lib/hydra-fleet-install/credentials',
                     'test ! -e /var/lib/hydra-fleet-install/config',
                     'test ! -e /var/lib/hydra-fleet-install/armed')
        host.fail('systemctl is-active hydra-worker hydra-gateway hydra-evaluator')


def restore_all(directory_floor):
    global active
    # No charged-worker recovery or automatic re-admission is authorized.
    assert not launch_rows('s.held')
    settled = sorted(launch_rows('true'))
    assert active is peer and primary is control and reconstructed is not None and reconstructed.poll() is not None
    admin.fail(operator_cmd + 'checkpoint --controller worker1')
    admin.succeed(operator_cmd + 'checkpoint --controller peer', operator_cmd + 'verify --controller peer')
    progress = admin.succeed(f'cat {state_dir}/progress.json')
    now = json.loads(progress)['facts']
    assert all(now.values()) and len(now['source_a']) == len(now['source_b']) == 2
    admin.shutdown()
    receiver.shutdown()
    for vm in applications:
        if vm.process is not None and vm.process.poll() is None:
            vm.shutdown()
        assert vm.process is None or vm.process.poll() is not None
        if vm.name not in hosts:
            disk = vm.state_dir / ('controller.qcow2' if vm in controls else 'evaluator.qcow2')
            assert disk.is_file() and not disk.is_symlink()
            disk.unlink()
        vm.start()
    fresh = {}
    pins = connect_operator(applications, fresh)
    assert all(fresh[vm.name] != host_keys[vm.name] for vm in applications)
    active = control
    empty_applications()
    # The operator restoring services has neither a signer nor worker credentials.
    withheld = {'artifacts', 'garage', 'password-worker'}
    reduced = {k: v for k, v in operator_inputs.items() if k not in withheld}
    restore_inputs(reduced | {'observer-password': observer_password}, pins, keys)
    secret(admin, 'completed.json', json.dumps(completed), state_dir)
    assert 'missing progress witness' in admin.fail(operator_cmd + 'restore-controllers 2>&1')
    pristine = observe()
    with subtest('Old directory, identical execution grants: reject revision 1 after revision 2'):
        # Start with the actual backup taken between worker admission and the
        # next submission. No other changes to managed work may explain this
        # refusal. The surviving observer can validate subsequent progress.
        secret(admin, 'progress.json', directory_floor, state_dir)
        admin.succeed(operator_cmd + 'verify')
        prior = json.loads(directory_floor)['facts']
        old = dba('psql -XqAt earlier_managed -c "SELECT digest FROM fleet_evidence.progress ORDER BY digest"')
        assert old.splitlines() == prior['managed']
        dba_sql('ALTER DATABASE managed RENAME TO current_managed;\n'
                'ALTER DATABASE earlier_managed RENAME TO managed;')
        assert observe() == pristine
        for action in ('verify', 'checkpoint', 'restore-controllers'):
            assert 'progress regressed: executor directory' in admin.fail(operator_cmd + action + ' 2>&1')
        assert admin.succeed(f'cat {state_dir}/progress.json') == directory_floor
        empty_applications()
        dba_sql('ALTER DATABASE managed RENAME TO earlier_managed;\n'
                'ALTER DATABASE current_managed RENAME TO managed;')
        admin.succeed(operator_cmd + 'verify')
    secret(admin, 'progress.json', progress, state_dir)
    admin.succeed(operator_cmd + 'verify')
    with subtest('A locally valid transfer to a different child cannot pass cross-ledger settlement'):
        # The only mutated database here is a throwaway pg_dump copy.
        # Keep the request, grants, ticket, child citation and result intact.
        clone_database('ledger_a', 'wrong_child')
        dba_sql(r'''\connect wrong_child
          ALTER TABLE hydra_resource_reserved.successor_delivery DISABLE TRIGGER USER;
          UPDATE hydra_resource_reserved.successor_delivery SET child=child+1;
          ALTER TABLE hydra_resource_reserved.successor_delivery ENABLE TRIGGER USER;''')
        assert read_release_rows('wrong_child', 'SELECT count(*) FROM hydra_resource_reserved.successor_delivery').strip() == '1'
        assert read_release_rows('wrong_child', 'SELECT invalid FROM fleet_evidence.delivery').strip() == '0'
        dba_sql('ALTER DATABASE ledger_a RENAME TO original_ledger;\nALTER DATABASE wrong_child RENAME TO ledger_a;')
        try:
            assert observe() == pristine
            assert 'progress regressed: ledger_a' in admin.fail(operator_cmd + 'verify-settled 2>&1')
            # The actual floor taken before the transfer lacks this ticket.
            # With that floor the independent comparison must catch it.
            secret(admin, 'progress.json', directory_floor, state_dir)
            admin.succeed(operator_cmd + 'verify-released')
            assert 'accepted triggers and successful builds differ' in admin.fail(operator_cmd + 'verify-settled 2>&1')
            assert admin.succeed(f'cat {state_dir}/progress.json') == directory_floor
            empty_applications()
        finally:
            dba_sql('ALTER DATABASE ledger_a RENAME TO wrong_child;\nALTER DATABASE original_ledger RENAME TO ledger_a;')
        secret(admin, 'progress.json', progress, state_dir)
        admin.succeed(operator_cmd + 'verify-settled')
    with subtest('An earlier copy of the same history cannot authorize restoration'):
        # No clients are running. Swap in a genuine earlier database (not
        # a forged operator observation), preserving the original intact.
        dba_sql('ALTER DATABASE source_a RENAME TO current_a;\nALTER DATABASE earlier_a RENAME TO source_a;')
        assert observe() == pristine
        for action in ('verify', 'checkpoint', 'restore-controllers'):
            assert 'progress regressed: source_a' in admin.fail(operator_cmd + action + ' 2>&1')
        assert admin.succeed(f'cat {state_dir}/progress.json') == progress
        empty_applications()
        dba_sql('ALTER DATABASE source_a RENAME TO earlier_a;\nALTER DATABASE current_a RENAME TO source_a;')
        admin.succeed(operator_cmd + 'verify')
    with subtest('A stale last evaluator login must not partially restore the other three services'):
        # The observer and the public installation remain correct. The last
        # application password alone belongs to another role. Neither a
        # valid observation nor an earlier login authorizes a partial restore.
        secret(admin, 'password-eval-b', EVAL_A_PW, f'{state_dir}/inputs')
        admin.succeed(operator_cmd + 'verify-settled')
        message = admin.fail(operator_cmd + 'restore-services 2>&1')
        assert f"{evaluators['b'].name}: hydra-fleet-install check-inputs failed" in message, message
        assert EVAL_A_PW not in message and EVAL_B_PW not in message
        empty_applications()
        assert admin.succeed(f'cat {state_dir}/progress.json') == progress
        assert observe() == pristine
        secret(admin, 'password-eval-b', EVAL_B_PW, f'{state_dir}/inputs')
    with subtest('A restored directory in place of the peer installer lock stops both controllers'):
        state = '/var/lib/hydra-fleet-install'
        peer.succeed(f'install -d -m 0700 {state}', f'mkdir -m 0700 {state}/.lock')
        message = admin.fail(operator_cmd + 'restore-controllers 2>&1')
        assert f'{peer.name}: hydra-fleet-install check-inputs failed' in message, message
        empty_applications()
        assert admin.succeed(f'cat {state_dir}/progress.json') == progress
        assert observe() == pristine
        peer.succeed(f'rmdir {state}/.lock')  # empty test directory only
    with subtest('Missing artifact signer blocks new workers but not historical verification'):
        assert 'missing artifact signing key' in admin.fail(operator_cmd + 'reinstall 2>&1')
        empty_applications()
        admin.succeed(operator_cmd + 'restore-controllers')
        for vm, _ in workers:
            vm.fail('systemctl start hydra-worker')
            vm.succeed(f'test ! -e {directory}/signing', f'test ! -e {directory}/aws')
        receiver.start()
        receiver.wait_for_unit('multi-user.target')
        secret(receiver, 'aws', recv_creds)
        receiver.succeed(f'ln -s /etc/hydra-receiver.conf {directory}/pg.conf')
        # Only the controllers are online. The issuer has a direct read-only
        # Postgres link; the gateway may still need a live evaluator journal.
        before_evaluators = runs['a'].read()
        assert before_evaluators['builds'][0]['reportedPath'] == outputs['a']
        if before_evaluators['evaluation']['status'] != 'succeeded':
            assert before_evaluators['status'] == before_evaluators['evaluation']['status'] == 'pending'
            assert 'Cannot read evaluator journal' in before_evaluators['evaluation']['message']
        for vm in evaluators.values():
            vm.fail('systemctl is-active hydra-evaluator')
        for run in finished:
            assert run.output == outputs[jobs[run.trigger_id]]
            run.recover(recover)
        assert sorted(launch_rows('true')) == settled
        # Now require all terminal statuses independently, without supplying
        # the operator with any execution authority or changing the roster.
        admin.succeed(operator_cmd + 'restore-services')
        for name in withheld:
            admin.succeed(f'test ! -e {state_dir}/inputs/{name}')
        for vm, _ in workers:
            vm.succeed('test ! -e /var/lib/hydra-fleet-install/credentials')
            vm.fail('systemctl start hydra-worker')
        for run in finished:
            run.replay()
            assert run.wait(30) == outputs[jobs[run.trigger_id]]
        assert sorted(launch_rows('true')) == settled
    # A verified full backup can repopulate inert workers but is never a
    # live registration. No service starts or reopens an invocation here.
    for name in withheld:
        secret(admin, name, operator_inputs[name], f'{state_dir}/inputs')
    admin.succeed(operator_cmd + 'reinstall', operator_cmd + 'verify', operator_cmd + 'verify-settled')
    for vm in [*controls, *evaluators.values()]:
        vm.succeed('hydra-fleet-ready')
    for vm in applications:
        vm.succeed('test ! -e /var/lib/hydra-fleet-install/journal',
                   'test ! -e /var/lib/hydra-fleet-install/setup-a',
                   'test ! -e /var/lib/hydra-fleet-install/roster')
    for vm, _ in workers:
        vm.fail('systemctl is-active hydra-worker')
        vm.succeed(f'test -s {directory}/worker.json', 'test ! -e /var/lib/execution')
        assert vm.succeed(f'nix key convert-secret-to-public < {directory}/signing').strip() == cache_pub
    assert observe() == pristine and sorted(launch_rows('true')) == settled
