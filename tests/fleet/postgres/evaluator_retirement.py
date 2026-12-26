import os
import subprocess
from pathlib import Path

from release import verify_evaluator_release
from settlement import read_evidence

from .fleet import Fleet
from .runtime import wait_for


# H8 controls for the grouped PostgreSQL driver. The authority in this lab
# is the real supervisor of a separate, local evaluator process group. No
# production/EC2 evidence, fabricated worker identity, or ledger writes.
def stop_evaluator_group(fleet: Fleet, process, lane):
    install = fleet.install
    import signal
    pid = process.pid
    assert process.poll() is None and os.getpgid(pid) == pid and pid != os.getpgrp()
    assert str(install.eval_cfg_paths['ab'.index(lane)]) in process.args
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


def terminate_evaluator(fleet: Fleet, process, lane, run_id, *, reports=1):
    lab = fleet.lab
    snap = read_evidence(lab.read_rows)['lanes'][lane]
    [row] = [r for r in snap['ledger'] if r[0] == run_id and r[5] == 0]
    [attempt] = [r for r in snap['attempts'] if r[:2] == [run_id, 0]]
    assert row[2] == 'pending' and row[6] and attempt[3:5] == [reports, None]
    pid = stop_evaluator_group(fleet, process, lane)
    instance = f'local-{lane}-{pid}'
    proof = f'killed-{run_id}-{row[4]}-{pid}'
    return lane, run_id, row[4], ['--host-termination', 'local-group', instance, proof]


def retire_evaluation(fleet: Fleet, lane, rid, trigger, evidence=None, *, no_job=False):
    lab = fleet.lab
    def issue(action, *args):
        p = subprocess.run([fleet.reconciler, '--' + action, str(lab.work / f'succ-{lane}.json'),
                            trigger, *args], capture_output=True, text=True, timeout=25)
        return p.returncode, p.stdout, p.stderr

    return verify_evaluator_release(lab.read_rows, issue, lane, rid, trigger, evidence, no_job=no_job)
