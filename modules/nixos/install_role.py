"""Local, root-only installation of one *already provisioned* Hydra role.

The provisioner authenticates the inputs and compares receipts with PostgreSQL.
This layer protects the host boundary: exact file sets, role/route validation,
immutable checkpoints and no implicit worker start. Never evaluate secrets in Nix.
"""
import fcntl
import grp
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile


STATE = Path('/var/lib/hydra-fleet-install')
RUN = Path('/run/hydra-fleet')


def decode(raw):
    # Check the original response as well as local receipt copies. Parsing
    # with last-key-wins here would hide conflicts from the operator.
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('ambiguous JSON key')
        return result

    return json.loads(raw, object_pairs_hook=unique)


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def private(path, directory=False):
    s = path.lstat()
    valid_type = stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)
    require(valid_type and s.st_uid == 0 and not s.st_mode & 0o077,
            f'{path}: expected a private, root-owned {"directory" if directory else "file"}')


def bundle(path, names):
    private(path, directory=True)
    require({p.name for p in path.iterdir()} == set(names), 'wrong installation file set')
    data = {}
    for name in names:
        item = path / name
        private(item)
        data[name] = item.read_bytes()
        require(data[name], f'{name}: empty file')
    return data


def checkpoint(path, data):
    if path.exists():
        require(bundle(path, data) == data, f'{path.name}: incompatible reinstall; original checkpoint retained')
        return
    stage = Path(tempfile.mkdtemp(dir=STATE))
    try:
        for name, content in data.items():
            with (stage / name).open('xb') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
        sync(stage)
        stage.rename(path)
        sync(STATE)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def sync(directory):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install(name, content, shared=False):
    with tempfile.NamedTemporaryFile(dir=RUN, delete=False) as f:
        f.write(content)
        if shared:
            os.fchown(f.fileno(), 0, grp.getgrnam('hydra-fleet').gr_gid)
            os.fchmod(f.fileno(), 0o640)
    os.replace(f.name, RUN / name)


def public_key(key):
    result = subprocess.run(['nix', 'key', 'convert-secret-to-public'], input=key,
                            capture_output=True, check=True)
    return result.stdout.decode().strip()


def check_login(spec, data, live=None):
    # Probe exactly the files about to be installed. Never put a password on
    # argv or require a live DB at boot. Only read this host's own databases.
    with tempfile.TemporaryDirectory(dir=RUN) as tmp:
        ca = Path(tmp) / 'ca.pem'
        ca.write_bytes(data['ca.pem'])
        conf = Path(tmp) / 'pg.conf'
        template = spec['pg'].replace(str(RUN / 'ca.pem'), str(ca))
        conf.write_bytes(template.encode().replace(b'@PASSWORD@', data['password']))
        for database in spec['databases']:
            query, expected = ('SELECT 1', '1') if live is None else local_pin(database, live)
            actual = subprocess.check_output(
                [spec['psql'], '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', f'service={database}', '-c', query],
                env={'PGSERVICEFILE': str(conf), 'PGCONNECT_TIMEOUT': '5',
                     'PGOPTIONS': '-c default_transaction_read_only=on -c statement_timeout=10000'},
                stderr=subprocess.PIPE, timeout=15, text=True)
            require(actual.splitlines() == [expected], f'live database pin mismatch: {database}')


def local_pin(database, live):
    # Independent positive check, even for a matching *pair* of foreign
    # record and observation files. Not a test of within-history rollback.
    kind, _, lane = database.partition('_')
    if kind == 'journal':
        # Physical journal slot, not the initial authority in a jobset receipt.
        return ("SELECT convert_from(identity,'UTF8') FROM hydra_evaluation_journal.authority WHERE epoch=0",
                live['lanes'][lane]['journal']['authority'])
    if kind == 'ledger':
        return ("SELECT replace(lineage::text,'-','') FROM hydra_resource_reserved.pool",
                live['lanes'][lane]['ledger']['lineage'])
    origin = live['managed'] if database == 'managed' else live['lanes'][lane]['source']
    return ("SELECT encode(ledger,'hex') FROM hydra_jobset_run_registry.queue_origin",
            origin['ledgerHistory'])


def check_snapshot(spec, data):
    saved = bundle(STATE / 'credentials', [*spec['credentials'], 'identity'])
    require(saved.pop('identity') == spec['identity'].encode(), 'credentials belong to another host')
    check_login(spec, saved, decode(data['live.json']))


def credentials(spec, data):
    pw = data['password']
    require(pw.strip() == pw and not any(b in pw for b in [b'\0', b'\n', b'\r']),
            'password: expected one literal value without whitespace at either end')
    require(b'-----BEGIN CERTIFICATE-----' in data['ca.pem'], 'missing PostgreSQL trust anchor')
    if spec['role'] == 'worker':
        keys = data['trusted'].split()
        require(len(keys) == spec['replicas'] and len({k.split(b':')[0] for k in keys}) == len(keys)
                and all(re.fullmatch(rb'[A-Za-z0-9_.-]+:[A-Za-z0-9+/]{43}=', k) for k in keys),
                'expected one distinct input public key per staging replica')
        # Only the generated EnvironmentFile, never arbitrary shell syntax.
        # A healthy replica can be incomplete or carry a bad signature.
        # Revalidate on retry instead of caching the rejection across failover.
        yield 'trust', (b'NIX_CONFIG="trusted-public-keys = ' + b' '.join(keys) +
                        b'\nnarinfo-cache-positive-ttl = 0\nnarinfo-cache-negative-ttl = 0"\n'), False
        yield 'signing', data['signing'], False
        if 'aws' in data:  # Garage in the VM drill only. EC2 uses the instance profile.
            yield 'aws', data['aws'], False
    for key in ('input-key', 'signing'):
        if key in data:
            public_key(data[key])
    shared = spec['role'] != 'worker'
    yield 'ca.pem', data['ca.pem'], shared
    yield 'pg.conf', spec['pg'].encode().replace(b'@PASSWORD@', pw), False


def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False).encode()


def configuration(spec, data):
    # Render from the full verified record, not independently supplied worker,
    # scheduler or evaluator files. live.json is a trusted operator observation
    # at install time; a reboot rechecks that snapshot, NOT the current DB.
    record = decode(data['record.json'])
    live = decode(data['live.json'])
    files = plan('files', {'saved': record, 'live': live})
    keys = record['bindings']['keys']
    creds = STATE / 'credentials'
    if spec['role'] == 'control':
        require(public_key((creds / 'input-key').read_bytes()) == keys['staging'][spec['name']],
                'staging signer does not match the installation')
    if spec['role'] == 'worker':
        require(public_key((creds / 'signing').read_bytes()) == keys['artifact'] and
                sorted((creds / 'trusted').read_text().split()) == sorted(keys['staging'].values()),
                'publication signer or staging trust does not match the installation')
    # A different serialization of an unchanged backup is still the same
    # installation. Preserve array order, including ordered placement rules.
    data.update({'record.json': canonical(record), 'live.json': canonical(live)})
    for name, value in files.items():
        yield name, canonical(value), spec['role'] != 'worker'


def systemctl(*args):
    subprocess.run(['systemctl', *args], check=True)


def plan(phase, request):
    result = subprocess.run(['hydra-fleet-plan', phase], input=canonical(request),
                            stdout=subprocess.PIPE, check=True)
    return decode(result.stdout)


JOURNAL = Path('/etc/hydra-fleet/journal.json')


def staged(name, request, issue, *, readonly):
    # Publish intent before crossing the process/DB boundary. A failed
    # client or checkpoint write is *not* evidence of a failed transaction.
    intent = STATE / f'{name}-started'
    done = STATE / name
    if not readonly and not intent.exists() and not done.exists():
        checkpoint(intent, request)
        receipt = issue()
        checkpoint(done, {'receipt': canonical(receipt)})
    require(intent.is_dir() and bundle(intent, request) == request,
            f'{name}: missing or changed intent; reconcile before proceeding')
    require(done.is_dir(), f'{name}: uncertain commit without receipt; do not repeat')
    return decode(bundle(done, ['receipt'])['receipt'])


def journal(spec, *, readonly=False):
    require(spec['role'] == 'evaluator', 'journal requires an evaluator')
    request = {'identity': spec['identity'].encode(), 'request': JOURNAL.read_bytes()}

    def issue():
        return subprocess.check_output(['hydra-evaluator-worker', '--provision-journal', str(JOURNAL)]).decode().strip()

    if not readonly:
        require(not (STATE / 'config').exists(), 'restore the existing journal, do not reprovision')
        systemctl('start', 'hydra-fleet-credentials.service')
    authority = staged('journal', request, issue, readonly=readonly)
    require(re.fullmatch('hydra-journal-v1:[a-f0-9]{64}', authority), 'invalid journal receipt')
    print(authority)


def shared_evaluation(spec):
    enabled = spec.get('descriptor', {}).get('shared_evaluation', False)
    require(isinstance(enabled, bool), 'invalid shared evaluation flag')
    return enabled


def setup_request(spec, lane, authorities, first):
    primary = 'a' if shared_evaluation(spec) else lane
    params = plan('setup', {'lane': lane, 'authority': authorities[primary], 'firstReceipt': first})
    # Pin BOTH authorities before A. Even a changed B authority which
    # doesn't occur in A's command must prevent a subsequent attachment.
    return {'identity': spec['identity'].encode(), 'lanes': canonical(authorities), 'request': canonical(params)}


def provision(spec, lane, *, readonly=False):
    require(spec['role'] == 'control' and lane in ('a', 'b'), 'setup requires a controller and a lane')
    authorities = decode(sys.stdin.read())
    require(isinstance(authorities, dict) and set(authorities) == {'a', 'b'}
            and all(re.fullmatch('hydra-journal-v1:[a-f0-9]{64}', v) for v in authorities.values())
            and authorities['a'] != authorities['b'], 'expected two distinct journal authorities')
    if not readonly:
        require(not (STATE / 'config').exists(), 'provision only on the original, unconfigured controller')
        systemctl('start', 'hydra-fleet-credentials.service')

    def setup(which, first=None):
        request = setup_request(spec, which, authorities, first)

        def issue():
            with tempfile.NamedTemporaryFile(dir=RUN) as f:
                f.write(request['request'])
                f.flush()
                attach = [] if which == 'a' else ['--attach-group']
                result = subprocess.check_output(['hydra-managed-warm-setup-postgres', *attach, f.name])
            return decode(result)

        return staged('setup-' + which, request, issue, readonly=readonly or lane != which)

    # Never create A as part of a request to attach B. The operator must
    # independently inspect A and the managed group between the two calls.
    first = setup('a')
    print(json.dumps(first if lane == 'a' else setup('b', first)))


def roster(spec):
    require(spec['role'] == 'control', 'roster requires a controller')
    data = bundle(STATE / 'config', [*spec['config'], 'identity'])
    require(data['identity'] == spec['identity'].encode(), 'configuration is for another host')
    # Compare a new operator observation before any writes. Do not take
    # successors from mutable service files or accept a stale checkpoint.
    data['live.json'] = canonical(decode(sys.stdin.read()))
    files = {name: content for name, content, _ in configuration(spec, data)}
    check_snapshot(spec, data)
    done = STATE / 'roster'
    receipt = {'identity': data['identity'], 'record.json': data['record.json']}
    if not done.exists():
        require(not (STATE / 'armed').exists(), 'do not reinstall the roster on an active controller')
        systemctl('start', 'hydra-fleet-config.service')
        roster_plan = spec['rosterPlan']
        lanes, steps = roster_plan['lanes'], roster_plan['steps']
        require(isinstance(lanes, list) and lanes and isinstance(steps, list) and steps, 'invalid roster plan')
        for step in steps:
            require(isinstance(step['flag'], str) and step['flag'].startswith('--install-')
                    and isinstance(step['omit'], list) and all(isinstance(k, str) for k in step['omit']),
                    'invalid roster step')
        configs = {lane: decode(files[f'reconcile-{lane}.json']) for lane in lanes}
        require(all(isinstance(cfg, dict) for cfg in configs.values()), 'invalid roster configuration')
        for lane in lanes:
            for step in steps:
                cfg = {k: v for k, v in configs[lane].items() if k not in step['omit']}
                with tempfile.NamedTemporaryFile(dir=RUN) as f:
                    f.write(canonical(cfg))
                    f.flush()
                    subprocess.run(['hydra-evaluation-reconciler-postgres', step['flag'], f.name],
                                   stdout=subprocess.DEVNULL, check=True)
    checkpoint(done, receipt)
    print(data['record.json'].decode())


def check_lock(path):
    # Ignore only an actual installer lock, not arbitrary backup state
    # under that name. Never create one from the read-only probe.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    private(path)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 0 and
            stat.S_IMODE(info.st_mode) == 0o600, 'invalid installer lock')


def check_provisioning(spec, present, config):
    # A replacement needs no bootstrap state. If it survived, never mix
    # another installation's receipts with a new set of role checkpoints.
    retained = present - {'.lock', 'credentials', 'config', 'armed'}
    if not retained:
        return
    require(config is not None, 'prior provisioning state on a fresh host; reconcile first')
    require('credentials' in present, 'prior provisioning without matching credentials')
    identity = spec['identity'].encode()
    record = decode(config['record.json'])

    def match(name, expected):
        require(bundle(STATE / name, expected) == expected, f'incompatible {name} receipt or intent')

    if spec['role'] == 'evaluator':
        require(retained == {'journal-started', 'journal'}, 'incomplete or unexpected journal checkpoints')
        database, = spec['databases']
        _, authority = local_pin(database, decode(config['live.json']))
        match('journal-started', {'identity': identity, 'request': JOURNAL.read_bytes()})
        match('journal', {'receipt': canonical(authority)})
        return
    setup = {'setup-a-started', 'setup-a', 'setup-b-started', 'setup-b'}
    require(spec['role'] == 'control' and retained in (setup, setup | {'roster'}),
            'incomplete or unexpected setup checkpoints')
    authorities = dict(zip('ab', record['authorities'], strict=True))
    for lane in 'ab':
        first = None if lane == 'a' else record['receipt_a']
        match('setup-' + lane + '-started', setup_request(spec, lane, authorities, first))
        match('setup-' + lane, {'receipt': canonical(record['receipt_' + lane])})
    if 'roster' in retained:
        require('config' in present, 'roster without configuration checkpoint')
        match('roster', {'identity': identity, 'record.json': config['record.json']})


def check_inputs(spec, request):
    # The operator has already checked every host descriptor and, after
    # provisioning, all role projections. Check the exact proposed login
    # through this host's own route and compare local checkpoints. Do not
    # create STATE or start a service, even on a completely blank machine.
    require(isinstance(request, dict) and set(request) == {'credentials', 'config'}, 'invalid input probe')
    shared = shared_evaluation(spec)
    values = request['credentials']
    require(isinstance(values, dict) and set(values) == set(spec['credentials']) and
            all(isinstance(v, str) and v for v in values.values()), 'invalid credential set')
    data = {name: value.encode() for name, value in values.items()}
    list(credentials(spec, data))
    identity = spec['identity'].encode()
    live = config = None
    if request['config'] is not None:
        files = request['config']
        require(isinstance(files, dict) and set(files) == set(spec['config']), 'invalid configuration set')
        parsed = {name: decode(value) for name, value in files.items()}
        live = parsed['live.json']
        require(isinstance(live, dict), 'expected a live observation')
        # A replacement may have no local provisioning checkpoints. Check
        # routing even there, before checking any logins or receiving files.
        record = parsed['record.json']
        require(isinstance(record, dict), 'expected an installation record')
        if shared:
            require(record.get('evaluationRouting') == 'shared-v1', 'incompatible evaluation routing')
            physical = [live['lanes'][slot]['journal']['authority'] for slot in 'ab']
            require(physical[0] != physical[1] and record['authorities'] == physical,
                    'incompatible journal authorities')
        else:
            require('evaluationRouting' not in record, 'incompatible evaluation routing')
        config = {name: canonical(value) for name, value in parsed.items()}
    if STATE.exists() or STATE.is_symlink():
        private(STATE, directory=True)
        check_lock(STATE / '.lock')
        present = {p.name for p in STATE.iterdir()}
        if 'credentials' in present:
            expected = dict(data, identity=identity)
            require(bundle(STATE / 'credentials', expected) == expected, 'incompatible credentials checkpoint')
        if 'config' in present:
            require(config is not None and 'credentials' in present, 'unexpected configuration checkpoint')
            expected = dict(config, identity=identity)
            require(bundle(STATE / 'config', expected) == expected, 'incompatible configuration checkpoint')
        if 'armed' in present:
            require(spec['role'] != 'worker' and 'config' in present and
                    bundle(STATE / 'armed', ['host']) == {'host': identity}, 'incompatible activation checkpoint')
        check_provisioning(spec, present, config)
    check_login(spec, data, live)


def main(spec, action='', *args):
    require(os.geteuid() == 0, 'run as root')
    os.umask(0o077)
    if action == 'describe' and not args:
        print(json.dumps(spec['descriptor']))
        return
    if action == 'check-inputs' and not args:
        check_inputs(spec, decode(sys.stdin.read()))
        print('validated')
        return
    if action == 'match-credentials' and not args:
        values = decode(sys.stdin.read())
        require(set(values) == set(spec['credentials']), 'wrong credential set')
        request = {name: value.encode() for name, value in values.items()}
        request['identity'] = spec['identity'].encode()
        require(bundle(STATE / 'credentials', request) == request, 'preparation credentials changed')
        return
    if action == 'journal-receipt' and not args:
        return journal(spec, readonly=True)
    if action == 'setup-receipt' and len(args) == 1:
        return provision(spec, args[0], readonly=True)
    if action == 'receipt' and not args:
        # No mutation, including when the operator has lost an SSH reply.
        data = bundle(STATE / 'roster', ['identity', 'record.json'])
        require(data['identity'] == spec['identity'].encode(), 'foreign roster receipt')
        print(data['record.json'].decode())
        return
    if action == 'receive' and len(args) == 1:
        # Never put installation secrets in argv, logs or store inputs. Use
        # the same private directory interface as the local host commands.
        phase = args[0]
        require(phase in ('config', 'credentials'), 'invalid transfer phase')
        values = decode(sys.stdin.read())
        require(set(values) == set(spec[phase]), 'wrong installation file set')
        with tempfile.TemporaryDirectory(dir=RUN) as tmp:
            for name in spec[phase]:
                (Path(tmp) / name).write_text(values[name])
            return main(spec, phase, tmp)
    STATE.mkdir(exist_ok=True)
    private(STATE, directory=True)
    # Serialize installers, not the restore jobs they start through systemd.
    if action != 'restore':
        check_lock(STATE / '.lock')
        lock = os.fdopen(os.open(STATE / '.lock', os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'a')
        fcntl.flock(lock, fcntl.LOCK_EX)
    identity = spec['identity'].encode()
    if action == 'journal' and not args:
        return journal(spec)
    if action == 'setup' and len(args) == 1:
        return provision(spec, args[0])
    if action == 'roster' and not args:
        return roster(spec)
    if action == 'autostart' and not args:
        require(spec['role'] != 'worker' and bundle(STATE / 'armed', ['host'])['host'] == identity,
                'activation belongs to another host or role')
        systemctl('--no-block', 'start', 'hydra-fleet.target')
        return
    if action == 'enable' and not args:
        require(spec['role'] != 'worker', 'worker activation requires an explicit start and fresh registration')
        systemctl('start', 'hydra-fleet-config.service')
        checkpoint(STATE / 'armed', {'host': identity})
        if subprocess.run(['systemctl', 'is-active', '--quiet', 'hydra-fleet.target']).returncode:
            systemctl('start', 'hydra-fleet.target')
        return
    if action == 'restore' and len(args) == 1:
        phase = args[0]
        src = STATE / phase
    elif action in ('credentials', 'config') and len(args) == 1:
        phase = action
        src = Path(args[0])
    else:
        raise SystemExit('usage: hydra-fleet-install credentials DIR | journal[-receipt] | setup[-receipt] LANE | config DIR | roster | enable')
    require(phase in ('credentials', 'config'), 'unknown installation phase')
    if phase == 'config':
        require((STATE / 'credentials').is_dir(), 'install credentials first')
    restoring = action == 'restore'
    data = bundle(src, spec[phase] + (['identity'] if restoring else []))
    if restoring:
        require(data.pop('identity') == identity, 'checkpoint belongs to another host or role')
    files = list((credentials if phase == 'credentials' else configuration)(spec, data))
    if restoring:
        for item in files:
            install(*item)
    else:
        if phase == 'credentials' and not (STATE / phase).exists():
            check_login(spec, data)
        elif phase == 'config':
            check_snapshot(spec, data)
        checkpoint(STATE / phase, dict(data, identity=identity))
        systemctl('start', f'hydra-fleet-{phase}.service')


if __name__ == '__main__':
    try:
        main(decode(Path(sys.argv[1]).read_text()), *sys.argv[2:])
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        # Do not echo an offending credential, input document or subprocess arguments.
        raise SystemExit(f'role installation failed ({type(exc).__name__}); check role files and systemd logs') from None
