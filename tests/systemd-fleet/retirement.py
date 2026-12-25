# Observe the producer before any pause or host termination. A successful
# transfer, failed RPC, absent route or missing SSH host is not termination.
def evaluator_identity(vm, request):
    proc = vm.process
    assert proc is not None and proc.poll() is None and vm is evaluators[request.lane]
    boot = vm.succeed('cat /proc/sys/kernel/random/boot_id').strip()
    assert re.fullmatch('[0-9a-f-]{36}', boot)
    vm.succeed('systemctl is-active hydra-evaluator', 'pgrep -u hydra-fleet -x iets')
    [original] = [row for row in evaluation_rows(request) if row[5] == 0]
    assert original[1:3] == [0, 'pending'] and original[6] and original[7] == 1, original[:9]
    return proc, boot, original[4]


def evaluation_rows(request):
    return [row for row in map(json.loads, read_release_rows('ledger_' + request.lane, _LEDGER).splitlines())
            if row[0] == request.run_id]


def read_release_rows(db, query):
    return dba(f'psql -XqAtw -v ON_ERROR_STOP=1 -d {db} -c {shlex.quote(query)}')


def retire_original(ctl, request, original, delayed):
    lane = request.lane
    proc, boot, operation = original
    if delayed:
        assert proc.poll() is None
        evidence = None
    else:
        assert proc.poll() is not None
        evidence = (lane, request.run_id, operation,
                    ['--host-termination', 'qemu', boot, f'qemu-exit-{proc.pid}'])
    # Polling is not a field of the standalone successor configuration.
    cfg = f'{directory}/settle-{lane}.json'
    ctl.succeed(f"umask 077; jq 'del(.managedSuccessorPolicy)' {directory}/reconcile-{lane}.json > {cfg}")

    def issue(action, *args):
        cmd = shlex.join(['timeout', '35', reconciler, '--' + action, cfg, request.trigger_id, *args])
        rc, out = ctl.execute(cmd + ' 2>/run/settle-error')
        return rc, out, ctl.succeed('cat /run/settle-error')

    result = verify_evaluator_release(read_release_rows, issue, lane, request.run_id, request.trigger_id, evidence)
    for data in result['lanes'].values():
        assert all(row[2] == 'succeeded' and not row[6] for row in data['ledger'])
    request.replay()
    assert request.wait(30) == outputs['resumed']
    assert result == read_evidence(read_release_rows)
    return result
