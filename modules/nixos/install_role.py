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
AUTHORITY = re.compile('hydra-journal-v1:[a-f0-9]{64}')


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


def text_bundle(names, values, convert=str.encode):
    # Validate the same exact, nonempty file set as bundle() without staging stdin.
    require(isinstance(values, dict) and set(values) == set(names) and
            all(isinstance(v, str) and v for v in values.values()), 'wrong installation file set')
    return {name: convert(values[name]) for name in names}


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


def check_login(spec, data, live=None, roster=None):
    # Probe exactly the files about to be installed. Never put a password on
    # argv or require a live DB at boot. Only read this host's own databases.
    scopes = {} if roster is None else {'ledger_' + row['lane']: row['scope'] for row in roster}
    require(scopes.keys() <= set(spec['databases']), 'missing controller ledger login')
    with tempfile.TemporaryDirectory(dir=RUN) as tmp:
        ca = Path(tmp) / 'ca.pem'
        ca.write_bytes(data['ca.pem'])
        conf = Path(tmp) / 'pg.conf'
        template = spec['pg'].replace(str(RUN / 'ca.pem'), str(ca))
        conf.write_bytes(template.encode().replace(b'@PASSWORD@', data['password']))
        for database in spec['databases']:
            kind, _, slot = database.partition('_')
            login = 'eval_' + slot if kind == 'journal' else spec['role']
            check = 'roster' if database in scopes else 'binding'
            probe = ['-c', 'SELECT 1'] if live is None else [
                '-v', f'fleet_login=hydra_{login}', '-v', f'fleet_database={database}', '-v', f'fleet_kind={kind}',
                '-v', f'fleet_check={check}', '-f', spec['inspect']]
            actual = subprocess.check_output(
                [spec['psql'], '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', f'service={database}', *probe],
                env={'PGSERVICEFILE': str(conf), 'PGCONNECT_TIMEOUT': '5',
                     'PGSYSCONFDIR': '/dev/null', 'PGPASSFILE': '/dev/null',
                     'PGOPTIONS': '-c default_transaction_read_only=on -c statement_timeout=10000'},
                stderr=subprocess.PIPE, timeout=15, text=True)
            if live is None:
                require(actual.splitlines() == ['1'], f'login failed: {database}')
                continue
            # A foreign record and its own snapshot can agree. Compare this
            # database's entire binding through the role login instead.
            row = decode(actual)
            expected = live['managed'] if database == 'managed' else live['lanes'][slot][kind]
            if database in scopes:
                # The public roster read returns the entire binding plus scope.
                # Compare both in one read through this controller's own route.
                require(isinstance(row, dict) and row.pop('scope', None) == scopes[database],
                        f'live roster scope mismatch: {database}')
            require(isinstance(row, dict) and canonical(row) == canonical(expected) and valid_pin(kind, row),
                    f'live database pin mismatch: {database}')


def valid_pin(kind, row):
    if kind == 'journal':
        return (type(row.get('epoch')) is int and row['epoch'] == 0
                and isinstance(row.get('authority'), str) and AUTHORITY.fullmatch(row['authority']))
    history = row.get('lineage' if kind == 'ledger' else 'ledgerHistory')
    return isinstance(history, str) and re.fullmatch('[a-f0-9]{32}', history)


def check_snapshot(spec, data):
    saved = bundle(STATE / 'credentials', [*spec['credentials'], 'identity'])
    require(saved.pop('identity') == spec['identity'].encode(), 'credentials belong to another host')
    live = decode(data['live.json'])
    require(isinstance(live, dict), 'expected a live observation')
    check_login(spec, saved, live)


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
        slot = spec['databases'][0].removeprefix('journal_')
        return subprocess.check_output(['hydra-fleet-initialize', 'journal-' + slot, str(JOURNAL)]).decode().strip()

    if not readonly:
        require(not (STATE / 'config').exists(), 'restore the existing journal, do not reprovision')
        systemctl('start', 'hydra-fleet-credentials.service')
    authority = staged('journal', request, issue, readonly=readonly)
    require(AUTHORITY.fullmatch(authority), 'invalid journal receipt')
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
            and all(AUTHORITY.fullmatch(v) for v in authorities.values())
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
                result = subprocess.check_output(['hydra-fleet-initialize', 'setup-' + which, f.name])
            return decode(result)

        return staged('setup-' + which, request, issue, readonly=readonly or lane != which)

    # Never create A as part of a request to attach B. The operator must
    # independently inspect A and the managed group between the two calls.
    first = setup('a')
    print(json.dumps(first if lane == 'a' else setup('b', first)))


def check_scopes(scopes):
    require(isinstance(scopes, list) and len(scopes) == 2 and all(
        isinstance(row, dict) and set(row) == {'lane', 'scope'} and row['lane'] == lane
        and isinstance(row['scope'], str) and re.fullmatch('(?:[0-9a-f]{2})+', row['scope'])
        for lane, row in zip('ab', scopes)), 'invalid roster scopes')


def roster_receipt(spec):
    data = bundle(STATE / 'roster', ['identity', 'record.json', 'roster.json'])
    scopes = decode(data.pop('roster.json'))
    check_scopes(scopes)
    require(spec['role'] == 'control' and data['identity'] == spec['identity'].encode(), 'foreign roster receipt')
    intent = STATE / 'roster-started'
    require(intent.is_dir() and not intent.is_symlink() and bundle(intent, data) == data,
            'missing or conflicting roster intent')
    return dict(record=decode(data['record.json']), roster=scopes)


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
    if not (done.exists() or done.is_symlink()):
        require(not (STATE / 'armed').exists(), 'do not reinstall the roster on an active controller')
        intent = STATE / 'roster-started'
        require(not (intent.exists() or intent.is_symlink()), 'uncertain roster; recover the original receipt')
        check_setup(spec, decode(data['record.json']))
        systemctl('start', 'hydra-fleet-config.service')
        configs = {lane: decode(files[f'reconcile-{lane}.json']) for lane in 'ab'}
        require(all(isinstance(cfg, dict) for cfg in configs.values()), 'invalid roster configuration')
        request = {'identity': data['identity'], 'record.json': data['record.json']}
        checkpoint(intent, request)
        with tempfile.NamedTemporaryFile(dir=RUN) as f:
            f.write(canonical(configs))
            f.flush()
            subprocess.check_output(['hydra-fleet-initialize', 'install-rosters', f.name])
        # Seal the writer's own observation immediately. A later receipt
        # lookup must never fill in a missing scope from the current DB.
        scopes = decode(subprocess.check_output(
            ['hydra-fleet-observe', 'roster'], stderr=subprocess.PIPE, timeout=60,
            env={'PATH': os.environ['PATH'], 'PGSERVICEFILE': str(RUN / 'pg.conf')}))
        check_scopes(scopes)
        checkpoint(done, {**request, 'roster.json': canonical(scopes)})
    reply = roster_receipt(spec)
    require(canonical(reply['record']) == data['record.json'], 'incompatible roster receipt')
    print(json.dumps(reply))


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


def match_checkpoint(name, expected):
    require(bundle(STATE / name, expected) == expected, f'incompatible {name} receipt or intent')


def check_setup(spec, record):
    authorities = dict(zip('ab', record['authorities'], strict=True))
    for lane in 'ab':
        first = None if lane == 'a' else record['receipt_a']
        match_checkpoint('setup-' + lane + '-started', setup_request(spec, lane, authorities, first))
        match_checkpoint('setup-' + lane, {'receipt': canonical(record['receipt_' + lane])})


def check_provisioning(spec, present, config, roster):
    # A replacement needs no bootstrap state. If it survived, never mix
    # another installation's receipts with a new set of role checkpoints.
    retained = present - {'.lock', 'credentials', 'config', 'armed'}
    if not retained:
        return
    require(config is not None, 'prior provisioning state on a fresh host; reconcile first')
    require('credentials' in present, 'prior provisioning without matching credentials')
    identity = spec['identity'].encode()
    if spec['role'] == 'evaluator':
        require(retained == {'journal-started', 'journal'}, 'incomplete or unexpected journal checkpoints')
        database, = spec['databases']
        # The physical journal, even if both jobsets initially use A.
        slot = database.removeprefix('journal_')
        authority = decode(config['live.json'])['lanes'][slot]['journal']['authority']
        match_checkpoint('journal-started', {'identity': identity, 'request': JOURNAL.read_bytes()})
        match_checkpoint('journal', {'receipt': canonical(authority)})
        return
    setup = {'setup-a-started', 'setup-a', 'setup-b-started', 'setup-b'}
    if roster is not None:
        setup.update({'roster', 'roster-started'})
    require(spec['role'] == 'control' and retained == setup, 'incomplete or unexpected setup checkpoints')
    record = decode(config['record.json'])
    check_setup(spec, record)
    if roster is not None:
        require('config' in present, 'roster without configuration checkpoint')
        expected = dict(record=record, roster=roster)
        require(canonical(roster_receipt(spec)) == canonical(expected), 'incompatible roster receipt')


def check_inputs(spec, request):
    # The operator has already checked every host descriptor and, after
    # provisioning, all role projections. Check the exact proposed login
    # through this host's own route and compare local checkpoints. Do not
    # create STATE or start a service, even on a completely blank machine.
    require(isinstance(request, dict) and set(request) - {'roster'} == {'credentials', 'config'}, 'invalid input probe')
    if 'roster' in request:
        require(spec['role'] == 'control' and request['config'] is not None, 'unexpected roster probe')
        check_scopes(request['roster'])
    shared = shared_evaluation(spec)
    data = text_bundle(spec['credentials'], request['credentials'])
    list(credentials(spec, data))
    identity = spec['identity'].encode()
    live = config = None
    if request['config'] is not None:
        parsed = text_bundle(spec['config'], request['config'], decode)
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
        check_provisioning(spec, present, config, request.get('roster'))
    check_login(spec, data, live, request.get('roster'))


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
        request = text_bundle(spec['credentials'], decode(sys.stdin.read()))
        request['identity'] = spec['identity'].encode()
        require(bundle(STATE / 'credentials', request) == request, 'preparation credentials changed')
        return
    if action == 'journal-receipt' and not args:
        return journal(spec, readonly=True)
    if action == 'setup-receipt' and len(args) == 1:
        return provision(spec, args[0], readonly=True)
    if action == 'receipt' and not args:
        # No mutation, including when the operator has lost an SSH reply.
        print(json.dumps(roster_receipt(spec)))
        return
    require(action not in ('credentials', 'config'), 'use receive with validated stdin')
    data = None
    if action == 'receive':
        require(len(args) == 1 and args[0] in ('config', 'credentials'), 'invalid transfer phase')
        data = text_bundle(spec[args[0]], decode(sys.stdin.read()))
    STATE.mkdir(exist_ok=True)
    private(STATE, directory=True)
    # Serialize installers, not the restore jobs they start through systemd.
    if action == 'restore':
        return install_role(spec, action, args, data)
    path = STATE / '.lock'
    check_lock(path)
    with os.fdopen(os.open(path, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return install_role(spec, action, args, data)


def install_role(spec, action, args, data):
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
    require(len(args) == 1 and action in ('receive', 'restore'), 'unknown installation command')
    phase = args[0]
    require(phase in ('credentials', 'config'), 'unknown installation phase')
    if phase == 'config':
        require((STATE / 'credentials').is_dir(), 'install credentials first')
    restoring = action == 'restore'
    if restoring:
        data = bundle(STATE / phase, [*spec[phase], 'identity'])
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
