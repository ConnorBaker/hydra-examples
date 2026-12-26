import json
import os
import subprocess
import sys

from runner import DemoRun
from settlement import _BUILDS, unique_by

from .fleet import Fleet
from .runtime import run


# Isolated PostgreSQL demo; the driver supplies gateway, wait_transferred,
# scheduler configuration, the operator's exact read and response checker.
# No real worker starts. No edits to grants. Only serial CLI calls.
def fallback_race(fleet: Fleet, lookup, replan):
    lab = fleet.lab
    def schedule(lane):
        job = DemoRun(fleet.gateway, lane, f'cold-{lane}', force=True)
        fleet.wait_transferred(lane, job.trigger_id)
        run([fleet.scheduler, 'schedule-managed-warm-shared-group', str(fleet.cfg_files['shared-schedule.json']), '--once'])
        return job

    def inspect(job):
        row = json.loads(run(['bash', lookup, job.lane, job.trigger_id], env=os.environ | {'PGSERVICEFILE': lab.service_file}))
        assert (row['invocation'], row['state'], row['generation']) == (str(job.run_id), 'pending', '0')
        native = json.loads(run([fleet.scheduler, 'inspect-assignment-managed-warm-group',
            str(fleet.cfg_files[f'lane-{job.lane}-schedule.json']), job.trigger_id]))
        assert native.pop('project') == 'demo' and native.pop('jobset') == job.lane
        assert native | {'lane': job.lane} == row, native
        return row

    def validate(args, raw, refusal=None):
        result = subprocess.run([sys.executable, replan, *args], input=raw, text=True, capture_output=True, timeout=10)
        if refusal:
            assert result.returncode and not result.stdout and refusal in result.stderr, result
        else:
            assert not result.returncode, result
            return result.stdout.strip()

    def preflight(job, claimant, fallback, refusal=None):
        slot = slots[claimant]
        row = inspect(job)
        assert row['winning'] == slot
        expected = validate(['inspect', 'unused', job.lane, job.trigger_id, claimant, slot, '', fallback],
                            json.dumps(row), refusal)
        if not refusal:
            assert expected == '1'
            return [fleet.scheduler, 'replan-unused-managed-warm-group', str(fleet.cfg_files[f'lane-{job.lane}-schedule.json']),
                    job.trigger_id, claimant, fallback]

    def grants():
        return unique_by([json.loads(line) for line in lab.read_rows('managed', _BUILDS).splitlines()],
                         lambda r: (str(r[0]), r[5]))

    slots = {'19': '81', '20': '82'}
    first = schedule('a')
    one = inspect(first)
    [actor] = one['occupied']
    [fallback] = slots.keys() - {actor}
    original = grants()
    saved = preflight(first, actor, fallback)
    assert len(original) == 1 and original == grants()
    second = schedule('b')
    two = inspect(second)
    assert two['occupied'] == ['19', '20'] and two['request'] != one['request']
    assert inspect(first) == one | {'occupied': two['occupied']}
    before = grants()
    assert len(before) == 2 and original.items() <= before.items()
    for job, owner in [(one, actor), (two, fallback)]:
        grant = before[job['request'], 0]
        op = int(slots[owner])
        assert grant[1:12] == [0, 'pending', op, op, 0, True, int(owner), None, None, None, None]
    # A fresh preflight rejects the write. A stale one cannot make the
    # upstream retirement and requested replacement atomic.
    preflight(first, actor, fallback, 'already occupied')
    assert before == grants()
    # The writer always preserves a competing claim. Require the requested
    # replacement too; compare omitting just this option after two refusals.
    flags = ['--require-replacement']
    for _ in range(2):
        refused = run(saved + flags).strip()
        assert refused == 'fallback-occupied', refused
        assert before == grants() and inspect(first)['occupied'] == two['occupied']
    print('H11: stale cold preflight against occupied fallback, two no-write refusals', flush=True)
    raw = run(saved)
    validate(['check', 'unused', fallback, slots[fallback], '1'], raw, 'retired-unused without replacement')
    old = before[one['request'], 0]
    old[6], old[8] = False, 'retired-unused'
    assert before == grants()
    assert inspect(first) == one | dict(occupied=[fallback], assignments=[
        one['assignments'][0] | dict(held=False, launch='retired-unused')])
    first.replay()
    assert first.read()['status'] == 'pending' and before == grants()
    print(f'H11: {actor} -> {fallback} preflight accepted, then {fallback} occupied; fresh read refused. '
          'Saved command retired without replacing. Reply refused; original pending and unheld.', flush=True)

    # Reverse the order. The free slot stays free from preflight to write.
    raw = run(preflight(second, fallback, actor) + flags)
    checked = validate(['check', 'unused', actor, slots[actor], '1'], raw)
    assert json.loads(checked) == dict(action='replanned', assignment=1, operation=slots[actor], claimant=actor)
    prior = before[two['request'], 0]
    prior[6], prior[8] = False, 'retired-unused'
    prior[3] = int(slots[actor])
    after = grants()
    assert len(after) == 3 and before.items() <= after.items()
    replacement = after[two['request'], 1]
    assert replacement[1:12] == [0, 'pending', prior[3], prior[3], 1, True, int(actor), None, None, None, None]
    assert replacement[12] == prior[12] and inspect(second)['occupied'] == [actor]
    for job in (first, second):
        job.replay()
        assert job.read()['status'] == 'pending'
    assert after == grants()
    print(f'H11: reverse {fallback} -> {actor} stayed free, reply and assignment 1 matched, both intents replayed.', flush=True)
