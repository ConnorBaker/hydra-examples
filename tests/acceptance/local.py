"""Serial, offline execution and immutable per-test receipts for a trusted Git checkout."""
import fcntl
import hashlib
import json
import os
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path

from evidence import ROOTS

OFFLINE = ['--offline', '--no-write-lock-file', '--builders', '', '--cores', '1']


class Deferred(Exception):
    """The host cannot start this job now. No workload failure or pass."""


def output(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def revision():
    if output('git', 'status', '--porcelain'):
        raise ValueError('run from a clean checkout')
    return output('git', 'rev-parse', 'HEAD')


@contextmanager
def scheduled(lock):
    with lock.open('a') as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Deferred('another local suite holds the lock') from exc
        yield


def capacity(gib=0):
    """Keep one guest suite on the host. Do not count the ZFS ARC below its floor."""
    competing = 0
    for row in output('ps', '-eo', 'comm=,rss=').splitlines():
        command, rss = row.rsplit(None, 1)
        if command.startswith('qemu-system'):
            raise Deferred('another guest is running')
        if re.search(r'^lean$|^lake$|clang|cc1|^python|kani-driver|^cbmc|rustc', command):
            competing += int(rss)
    mem = Path('/proc/meminfo').read_text()
    memory = re.search(r'MemAvailable:\s+(\d+)', mem)
    pressure = Path('/proc/pressure/memory').read_text()
    averages = re.search(r'full avg10=([\d.]+) avg60=([\d.]+)', pressure)
    if not memory or not averages:
        raise Deferred('cannot establish memory headroom')
    available = int(memory[1])
    avg10, avg60 = averages.groups()
    if (float(avg10) >= 1.2 or float(avg60) >= 1.5 or available <= 24_000_000
            or competing > (3_200_000 if gib else 5_100_000)):
        raise Deferred(f'{competing} KiB competing, {available} KiB available, full pressure {avg10}/{avg60}')
    arc = Path('/proc/spl/kstat/zfs/arcstats')
    if gib and arc.exists():
        stats = {row[0]: int(row[2]) for line in arc.read_text().splitlines()
                 if (row := line.split()) and row[0] in ('size', 'c_min')}
        available += max(0, stats['size'] - stats['c_min']) // 1024
    if available < gib * 1024**2:
        raise Deferred(f'guest needs {gib} GiB headroom')


def evaluate(*args, **variables):
    return json.loads(output('nix', 'eval', *OFFLINE, '--max-jobs', '0', '--impure', '--json', *args,
                             env=os.environ | variables))


def registered(target):
    path = target['out']
    subprocess.run(['nix-store', '--check-validity', path], check=True)
    if output('nix-store', '-q', '--deriver', path) != target['drv']:
        raise ValueError(f'wrong deriver for {path}')


def build(directory, target, gib=0, *, log=False):
    drv, path = target['drv'], target['out']
    cmd = ['nix', 'build', *OFFLINE, '--max-jobs', '1', '--no-link', drv + '^out']
    before = Path(path).exists()
    if before:
        registered(target)
    else:
        plan = output(*cmd, '--dry-run', stderr=subprocess.STDOUT)
        (directory / 'dry-run').write_text(plan)
        if re.search('hydra-lean-(production|runtime)|will be fetched|will be downloaded', plan):
            raise ValueError('missing offline prerequisites; inspect dry-run')
        if len(plan.splitlines()) > (175 if gib else 100):
            raise ValueError('unexpected build fan-out; inspect dry-run')
    capacity(gib)
    with (directory / 'build.log').open('w') as stream:
        rows = json.loads(output(*cmd, '--json', '-L', stderr=stream))
    if len(rows) != 1 or rows[0]['drvPath'] != drv or rows[0]['outputs']['out'] != path:
        raise ValueError(f'unexpected Nix output for {drv}')
    registered(target)
    if log:
        # Read only the selected derivation's log, not interleaved dependency output.
        with (directory / 'test.log').open('w') as stream:
            subprocess.run(['nix', 'log', '--offline', drv], stdout=stream, check=True)
    return {'target': target, 'status': 'already registered' if before else 'newly registered'}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def validate(identity, result, files):
    """Only the requested phase can decide what a complete receipt looks like."""
    phase = identity['phase']
    status = result.get('status')
    if phase == 'inventory':
        expected = {'before.json', 'current.json'}
        valid = status == 'compared'
    elif 'programs' in identity:
        expected = {'cli.log'}
        valid = status == 'executed'
    elif 'library' in identity:
        expected = {'test.log'}
        valid = status == 'executed'
        registered(identity['library'])
    else:
        expected = {'build.log'}
        if phase == 'plans':
            expected.add('plans.log')
            expected.update(Path(root).name + '.providers' for root in ROOTS)
        elif phase == 'cli':
            expected.add('usage')
        elif phase in ('guests', 'candidate'):
            expected.add('test.log')
        if status == 'newly registered':
            expected.add('dry-run')
        valid = status in ('newly registered', 'already registered') and result.get('target') == identity['target']
        if phase == 'guests' and not result.get('guest_seconds', 0) > 0:
            raise ValueError('no guest completion time')
        if valid:
            registered(identity['target'])
    if not valid or expected != files.keys():
        raise ValueError(f'incomplete {phase} evidence: {status}, expected {sorted(expected)}')


def step(directory, identity, action, gib=0):
    """A failed or interrupted job is never automatically reissued."""
    receipt = directory / 'passed.json'
    previous = directory.exists()
    if previous:
        if not receipt.is_file():
            raise ValueError(f'no pass recorded; inspect {directory} before starting a new run')
        data = json.loads(receipt.read_text())
    else:
        capacity(gib)
        directory.mkdir(parents=True)
        print('Running', directory, flush=True)
        try:
            data = action(directory)
        except Deferred:
            # Preflight found new contention. Keep the plan, not a failed job.
            directory.rename(directory.with_name(directory.name + '.deferred-' + os.urandom(6).hex()))
            raise
        if revision() != identity['examples']:
            raise ValueError('checkout changed during the run')
    files = {p.name: digest(p) for p in directory.iterdir() if p != receipt}
    if previous and (data.get('identity') != identity or data.get('files') != files):
        raise ValueError(f'stale or changed evidence: {directory}')
    validate(identity, data, files)
    if not previous:
        receipt.write_text(json.dumps(dict(data, identity=identity, files=files), sort_keys=True, indent=2) + '\n')
    print(directory.name, 'retained:' if previous else 'completed:', data['status'], flush=True)
