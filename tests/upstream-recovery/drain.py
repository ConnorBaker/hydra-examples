import json
import socket
import subprocess

from postgres.fleet import Fleet, Services
from postgres.runtime import run, wait_for
from runner import DemoRun
from settlement import exact_evaluations, read_evidence


# Shared PostgreSQL test, candidate only. No control
# RPC traverses a Service: bind every mutation to one process incarnation.
def drain_listener(fleet: Fleet, services: Services, request):
    install = fleet.install
    lab = fleet.lab
    from concurrent.futures import ThreadPoolExecutor

    address = f'127.0.0.1:{install.eval_ports[0]}'
    roster = [fleet.reconciler, '--visit-roster', str(fleet.cfg_files['reconcile-a.json'])]

    def control(instance=None, *, drain=False):
        assert not drain or instance
        cmd = [lab.paths['evaluator'], '--drain-listener' if drain else '--inspect-listener',
               str(install.eval_cfg_paths[0]), address]
        if instance:
            cmd.extend(['--expected-instance', instance])
        return subprocess.run(cmd, text=True, capture_output=True, timeout=12, env=lab.evaluator_env)

    def status(instance=None, *, drain=False, pending=0, active=False, fenced=False):
        result = control(instance, drain=drain)
        assert result.stdout, result.stderr
        report = json.loads(result.stdout)
        name = report['listenerInstance']
        assert name and (instance is None or name == instance)
        attempts = [{'invocation': '1', 'attempt': '0'}] if active else []
        idle = not pending and not active
        safe = fenced and idle
        expected = dict(authority=install.authorities[0], epoch=0, listenerInstance=name,
                        draining=fenced, pendingStarts=pending, activeProducers=len(attempts),
                        activeAttempts=attempts, quiescent=idle, safeToRemove=safe,
                        status='drained' if safe else ('draining' if fenced else 'serving'),
                        drainReceipt=f'listener-drained-v1:{install.authorities[0]}:0:{name}' if safe else None)
        assert report == expected, (report, expected)
        if drain and not safe:
            assert result.returncode == 1 and 'wait for completion before removal' in result.stderr, result
        else:
            assert result.returncode == 0, result
        return name, result.stdout

    def evidence():
        # A listener receipt is NOT an evaluation release. Observe that
        # transition separately, including the exact assignment and operation.
        return lab.read_rows('ledger_a', 'SELECT request_id,generation,operation,held '
                         'FROM hydra_resource_reserved.slot_grants ORDER BY request_id').strip()

    name, _ = status()
    (lab.work / 'a.nix').write_text('drain-a')
    (lab.work / 'a.nix.release').unlink()
    job = DemoRun(request, 'a', 'drain-a', force=True)
    assert job.run_id == 1
    # A SHARE lock admits readers but blocks the producer's Begin INSERT.
    # Observe the actual PostgreSQL wait, not an estimated delay. The first
    # visit drives a real Start RPC and must remain outstanding at the fence.
    with ThreadPoolExecutor(max_workers=1) as executor:
        with subprocess.Popen([lab.psql, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', 'journal_a'],
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as lock:
            assert lock.stdin is not None and lock.stdout is not None
            lock.stdin.write("BEGIN; SET LOCAL idle_in_transaction_session_timeout='20s'; "
                             'LOCK TABLE hydra_evaluation_journal.attempts IN SHARE MODE; '
                             'SELECT pg_backend_pid();\n')
            lock.stdin.flush()
            pid = int(lock.stdout.readline())
            pending = executor.submit(run, roster)

            def waiter():
                if pending.done():
                    raise AssertionError(('visit returned before Begin', pending.result()))
                return lab.read_rows('journal_a', f"""SELECT count(*) FROM pg_locks
                  WHERE relation='hydra_evaluation_journal.attempts'::regclass
                    AND mode='RowExclusiveLock' AND NOT granted
                    AND {pid}=ANY(pg_blocking_pids(pid))""").strip() == '1'

            wait_for(waiter, 'no producer waiting to insert Begin', seconds=8)
            assert not lab.read_rows('journal_a', 'SELECT invocation FROM hydra_evaluation_journal.attempts')
            status(name, pending=1, active=True)
            status(name, drain=True, pending=1, active=True, fenced=True)
            assert not pending.done() and waiter() and evidence() == '1|0|3|t'
            lock.stdin.write('COMMIT;\n')
            lock.stdin.close()
            assert lock.wait(timeout=5) == 0
        assert pending.result(timeout=12).startswith('invocation 1 advanced')
    wait_for(lambda: lab.read_rows('journal_a', 'SELECT invocation,number,next_ordinal,outcome IS NULL '
                               'FROM hydra_evaluation_journal.attempts').strip() == '1|0|1|t',
             'blocked producer did not publish its prefix')
    status(name, drain=True, active=True, fenced=True)
    assert evidence() == '1|0|3|t'
    (lab.work / 'a.nix.release').touch()
    (lab.work / 'a.nix.done').touch()
    wait_for(lambda: lab.read_rows('journal_a', 'SELECT invocation,number,next_ordinal,outcome IS NOT NULL '
                               'FROM hydra_evaluation_journal.attempts').strip() == '1|0|2|t',
             'producer did not seal')
    wait_for(lambda: json.loads(control(name).stdout)['quiescent'], 'listener did not quiesce')
    receipt = status(name, drain=True, fenced=True)
    assert status(name, drain=True, fenced=True) == receipt
    assert evidence() == '1|0|3|t' and not read_evidence(lab.read_rows)['children']
    # No supervisor can respawn the old process here. Reuse the endpoint but
    # not the instance ID. The replacement alone must finish delivery.
    assert services.eval_a.poll() is None
    services.eval_a.terminate()
    services.eval_a.wait(timeout=5)
    replacement = lab.spawn(services.eval_a.args, env=lab.evaluator_env)

    def ready():
        assert replacement.poll() is None
        with socket.socket() as sock:
            return sock.connect_ex(('127.0.0.1', install.eval_ports[0])) == 0

    wait_for(ready, 'replacement listener did not start')
    new, _ = status()
    assert new != name
    refused = control(name, drain=True)
    assert refused.returncode == 1 and not refused.stdout and 'wrong evaluator listener instance' in refused.stderr, refused
    status(new)

    def delivered():
        run(roster)
        return evidence() == '1|0|3|f' and bool(read_evidence(lab.read_rows)['children'])

    wait_for(delivered, 'original grant did not settle with one delivered child')
    final = read_evidence(lab.read_rows)
    chosen, holds = exact_evaluations(final, {1: ('a', 'drain-a')}, None, shared=True, prefixes='ab', prefix='prefix')
    assert chosen == {1: '/nix/store/' + '1' * 32 + '-fleet-drain-a.drv'} and not holds and not final['builds']
    for _ in range(2):
        job.replay()
        run(roster)
        assert read_evidence(lab.read_rows) == final and job.read()['evaluation']['status'] == 'succeeded'
    print('Listener drain: pending Start and blocked producer both unsafe; stable idle receipt, stale target '
          'refused, replacement delivered the original child, one released grant, exact replay.', flush=True)
