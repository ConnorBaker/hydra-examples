# H8 controls for the grouped PostgreSQL driver. The authority in this lab
# is the real supervisor of a separate, local evaluator process group. No
# production/EC2 evidence, fabricated worker identity, or ledger writes.
def stop_evaluator_group(process, lane):
    import signal
    pid = process.pid
    assert process.poll() is None and os.getpgid(pid) == pid and pid != os.getpgrp()
    assert str(eval_cfg_paths['ab'.index(lane)]) in process.args
    os.killpg(pid, signal.SIGKILL)
    assert process.wait(timeout=5) == -signal.SIGKILL

    def empty():
        # An exited process can await reaping by PID 1 in the test namespace.
        for path in Path('/proc').glob('[0-9]*/stat'):
            try:
                state, parent, group, *_ = path.read_text().rsplit(')', 1)[1].split()
            except (FileNotFoundError, ProcessLookupError):
                continue
            if int(group) == pid and state != 'Z':
                return False
        return True

    wait_for(empty, 'evaluator group still running', seconds=5)
    return pid


def terminate_evaluator(process, lane, run_id, *, reports=1):
    snap = read_evidence(read_rows)['lanes'][lane]
    [row] = [r for r in snap['ledger'] if r[0] == run_id and r[5] == 0]
    [attempt] = [r for r in snap['attempts'] if r[:2] == [run_id, 0]]
    assert row[2] == 'pending' and row[6] and attempt[3:5] == [reports, None]
    pid = stop_evaluator_group(process, lane)
    instance = f'local-{lane}-{pid}'
    proof = f'killed-{run_id}-{row[4]}-{pid}'
    return lane, run_id, row[4], ['--host-termination', 'local-group', instance, proof]


def retire_evaluation(lane, rid, trigger, evidence=None, *, no_job=False):
    def issue(action, *args):
        p = subprocess.run([reconciler_bin, '--' + action, str(work / f'succ-{lane}.json'),
                            trigger, *args], capture_output=True, text=True, timeout=25)
        return p.returncode, p.stdout, p.stderr

    return verify_evaluator_release(read_rows, issue, lane, rid, trigger, evidence, no_job=no_job)
