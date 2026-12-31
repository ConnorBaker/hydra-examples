"""Install and verify the grouped VM roles. Only the fleet operator invokes first registration.

The inventory is evaluated by Nix. Pin SSH host keys independently; PostgreSQL
observations are local to the operator, never delegated to a fleet member.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile

from host_identity import capture, machine, pending_first, unique_object


PSQL = ['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1']
ADMIN_PSQL = [*PSQL, '-U', 'hydra_admin', '-d', 'postgres']
EC2_TARGET = re.compile('i-[0-9a-f]{17}')
REGISTRATION = 'registration-v2'
PREPARATION = ('journal-a', 'journal-b', 'setup-a', 'setup-b')
VERIFICATION = ('checkpoint', 'verify', 'verify-released', 'verify-settled')
LEDGERS = ('managed', 'ledger_a', 'ledger_b')
DELIVERY = (*LEDGERS, 'journal_a', 'journal_b', 'source_a', 'source_b')
# hydra_control created the application tables (including managed, whose
# database owner cannot log in). Each journal has its own evaluator.
OWNERS = dict(managed='control', source_a='control', source_b='control', ledger_a='control', ledger_b='control',
              journal_a='eval_a', journal_b='eval_b')
DATABASES = tuple(OWNERS)


def decode(raw):
    # A conflicting earlier member must not disappear when re-encoding a
    # saved request, an observation or a reply for the next machine.
    return json.loads(raw, object_pairs_hook=unique_object)


def canonical(value):
    # Python equality conflates False with 0 and True with 1. Preserve JSON
    # types and array order, but not object order or formatting.
    return json.dumps(value, sort_keys=True, allow_nan=False)


def matches(left, right):
    return canonical(left) == canonical(right)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def digest(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value)


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def workload_binding(data):
    # Absent on the stock recipe. Null isn't an alias for an absent binding.
    require(isinstance(data, dict) and 'site' not in data and
            ('workload' not in data or isinstance(data['workload'], dict)), 'invalid VM workload binding')
    return {'workload': data['workload']} if 'workload' in data else {}


def check_packaged_workload(inventory):
    # The wrapper pins this JSON, including on a capacity replica where the
    # inventory comes from a private file rather than a fresh Nix evaluation.
    workload = decode(os.environ.get('HYDRA_VM_WORKLOAD', 'null'))
    require(matches(workload_binding(inventory).get('workload'), workload), 'wrong packaged VM workload')


def occupied(path):
    # A dangling symlink is not permission to recreate an intent or witness.
    return path.exists() or path.is_symlink()


def private(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    require(expected(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            f'expected a private operator-owned {"directory" if directory else "file"}: {path.name}')


@contextmanager
def locked(state):
    fd = os.open(state, os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def read(path):
    private(path)
    value = path.read_text()
    require(value, f'empty operator file: {path.name}')
    return value


def load(path):
    return decode(read(path))


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path, value, *, advance=False):
    """Only the independently checked progress floor can advance in place."""
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete_on_close=False) as temp:
        json.dump(value, temp, sort_keys=True, allow_nan=False)
        temp.flush()
        os.fsync(temp.fileno())
        temp.close()
        commit = os.replace if advance else os.link
        commit(temp.name, path)
    sync_directory(path.parent)


def initial_progress(saved):
    # A checkpoint consumes this pre-roster reservation by atomic replacement.
    # Missing files can never authorize a new floor, even on an empty ledger.
    return {'initial': fingerprint(saved)}


def empty_progress():
    return {db: [] for db in DATABASES} | {'directory': {}}


def progress_witness(completed, facts):
    # Detect a damaged file, wrong installation or incompatible version.
    # As with the roster, authenticate the backup separately.
    return {'format': 2, 'binding': fingerprint([completed, facts]), 'facts': facts}


def journal_routes(record):
    """Physical journals for assignments 0 and 1, never inferred from attempts."""
    require(isinstance(record, dict) and type(record.get('version')) is int and record['version'] in (1, 2),
            'unsupported installation record')
    if 'evaluationRouting' not in record:
        routes = {'a': ('a', 'b'), 'b': ('b', 'a')}
    else:
        require(record['evaluationRouting'] == 'shared-v1', 'unsupported evaluation routing')
        routes = {'a': ('a', 'b'), 'b': ('a', 'b')}
    require(record.get('successors') == {lane: peer for lane, (_, peer) in routes.items()},
            'wrong successor routing')
    authorities = record.get('authorities')
    require(isinstance(authorities, list) and len(authorities) == 2 and authorities[0] != authorities[1]
            and all(isinstance(a, str) and re.fullmatch('hydra-journal-v1:[0-9a-f]{64}', a) for a in authorities),
            'invalid journal authorities')
    physical = dict(zip('ab', authorities, strict=True))
    for lane, (primary, _) in routes.items():
        receipt = record['receipt_' + lane]
        rule = receipt['managedWarmQueue']['rule']
        require(receipt['groupedManaged'] is True and receipt['jobset'] == lane and rule['profile'] == 'lane-' + lane
                and rule['authority'] == physical[primary], 'wrong evaluator binding: ' + lane)
    return routes


def registration_receipt(result, model, invocation):
    require(result['status'] == 'registered' and result['elected'] is True and
            type(result['epoch']) is int and result['epoch'] > 0 and
            result['claimant'] == model['claimant'] and result['admitted'] == invocation and
            result['pool'] == model['pool'] and result['history'] == model['history'] and
            result['directoryUpdated'] is False and type(result['directoryRevision']) is int and
            result['directoryRevision'] == 0 and result['reopened'] is True,
            'unexpected registration receipt; keep dispatch disabled and reconcile')


def public_key(secret):
    cmd = ['nix', '--extra-experimental-features', 'nix-command', 'key', 'convert-secret-to-public']
    return subprocess.run(cmd, input=secret, text=True, capture_output=True, check=True).stdout.strip()


def password(path):
    value = read(path)
    require(value.strip() == value and not any(c in value for c in ('\n', '\r', '\0')),
            f'invalid password format: {path.name}')
    return value


def role_password(inputs, name):
    return password(inputs / ('password-' + name.replace('_', '-')))


def owner_login(inputs, db):
    name = OWNERS[db]
    return 'hydra_' + name, role_password(inputs, name)


def observation(query, phase='live'):
    # One read-only statement per database, not a cross-database snapshot.
    # Delivery is public only through snapshot; avoid computing it on routine reads.
    if phase == 'delivery':
        sql = "SELECT evidence->'delivery' FROM hydra_fleet_observer.snapshot"
        return {db: query(db, sql) for db in DELIVERY}
    if phase == 'balances':
        sql = 'SELECT evidence FROM hydra_fleet_observer.balances WHERE NOT pg_is_in_recovery()'
        return {db: query(db, sql) for db in LEDGERS}
    if phase == 'progress':
        facts = {}
        # Read consequences before their prerequisites. During a canary,
        # concurrent append-only work cannot orphan a child in this order.
        for db in ('managed', 'journal_a', 'journal_b', 'ledger_a', 'ledger_b', 'source_a', 'source_b'):
            row = query(db, 'SELECT evidence FROM hydra_fleet_observer.progress WHERE NOT pg_is_in_recovery()')
            require(isinstance(row, dict) and set(row) == {'facts', 'directory'} and
                    (db == 'managed' or row['directory'] == {}), 'invalid progress: ' + db)
            facts[db] = row['facts']
            if db == 'managed':
                facts['directory'] = row['directory']
        return facts

    require(phase in ('live', 'roster'), 'unknown observer phase')
    # Project exactly the pre-grant renderer inputs. The ledger's immutable
    # scope is checked separately against the original completed roster.
    rows = {}
    # Detect mixed reads, not a site replacement. Logical restore may change OIDs;
    # the deployment must authenticate its writer and backup independently.
    cluster, oids = set(), set()
    for db in ('ledger_a', 'ledger_b') if phase == 'roster' else DATABASES:
        row = query(db, 'SELECT evidence FROM hydra_fleet_observer.installation WHERE NOT pg_is_in_recovery()')
        require(isinstance(row, dict) and row.pop('db') == db and row.pop('kind') == db.split('_')[0]
                and type(row['oid']) is int and row['oid'] > 0 and isinstance(row['sysId'], str)
                and re.fullmatch('[1-9][0-9]*', row['sysId']), 'wrong database identity: ' + db)
        cluster.add(row.pop('sysId'))
        oids.add(row.pop('oid'))
        rows[db] = row
    require(len(cluster) == 1 and len(oids) == len(rows), 'mixed or repeated database identities')
    roster = [dict(lane=lane, scope=rows['ledger_' + lane].pop('scope')) for lane in 'ab']
    if phase == 'roster':
        return roster
    return dict(managed=rows['managed'], lanes={
        lane: {kind: rows[kind + '_' + lane] for kind in ('source', 'journal', 'ledger')} for lane in 'ab'})


def expected_account(account, inventory=None):
    if inventory is not None and 'provider' in inventory:
        require(account == inventory['account'], 'wrong expected VM owner')
    else:
        require(re.fullmatch('[0-9]{12}', account), 'invalid expected owner')
    return account


def require_native_vm(io, name):
    # Nothing to do for the fixture or the existing EC2/SSM transport.
    if 'provider' in io.inventory:
        require(io.instance(name) == 'running', 'VM unavailable: ' + name)


class Transport:
    # Set only for the initial elected tracking pass. A single SSH command
    # can take 240s, so bound the idle time *before* each remote operation.
    tracking = None

    def check_session(self):
        if self.tracking is not None:
            self.tracking.prove()

    def __init__(self, inventory, state, fixture, *, direct=False):
        # Only the grouped operator validates a native-provider inventory.
        require(direct == ('provider' in inventory) and not (direct and fixture), 'unexpected transport')
        check_packaged_workload(inventory)
        self.state, self.inventory, self.fixture = state, inventory, fixture
        self.port = '5432' if fixture else '15432'
        self.targets = {name: name if fixture else host['ip' if direct else 'instance_id']
                        for name, host in inventory['hosts'].items()}
        # The history and observer packages use the record checks without SSH.
        from ssh_transport import SSH
        if not (fixture or direct):
            require(all(EC2_TARGET.fullmatch(target) for target in self.targets.values()),
                    'invalid EC2 target')
        self.ssh = SSH(state, region=inventory.get('region'), fixture=fixture, direct=direct)
        private(state / 'identity')
        # Exactly one independently pinned, distinct key per inventory target.
        pins = self.pins = sorted(line.split() for line in read(state / 'known_hosts').splitlines())
        require(all(len(row) == 3 and row[1] == 'ssh-ed25519' for row in pins)
                and sorted(row[0] for row in pins) == sorted(self.targets.values())
                and len({row[2] for row in pins}) == len(self.targets), 'invalid SSH host pins')

    def database_route(self):
        # Service values are literal. Never take a route from the environment or a backup.
        ca = self.state / 'inputs/ca.pem'
        require(ca.is_absolute() and not re.search(r'[\r\n\0]', str(ca)), 'invalid PostgreSQL CA path')
        private(ca.parent, directory=True)
        require('-----BEGIN CERTIFICATE-----' in read(ca), 'missing PostgreSQL trust anchor')
        writer = self.inventory['writer']
        require(re.fullmatch(r'[a-zA-Z0-9.-]+', writer) and self.port.isdecimal(), 'invalid database writer')
        route = dict(host=writer, port=self.port, sslmode='verify-full', sslrootcert=str(ca))
        if not self.fixture:  # Forward over SSH but verify the logical writer's certificate.
            route['hostaddr'] = '127.0.0.1'
        return route

    def database_env(self):
        route = {'PG' + key.upper(): value for key, value in self.database_route().items()}
        return dict(route, PATH=os.environ['PATH'], PGCONNECT_TIMEOUT='10', PGPASSFILE='/dev/null')

    def bootstrap(self):
        # The administrative login is a one-time input, never transferred over SSH.
        env = self.database_env()
        inputs = self.state / 'inputs'
        roles = {'control': 'source_a', 'worker': 'managed', 'eval_a': 'journal_a', 'eval_b': 'journal_b'}
        passwords = {name: role_password(inputs, name) for name in roles}
        params = {f'HYDRA_{name.upper()}_PASSWORD': value for name, value in passwords.items()}
        # Do not expose a failed CREATE ROLE statement or its env in logs.
        result = subprocess.run([*ADMIN_PSQL, '-f', os.environ['HYDRA_STATIC_BOOTSTRAP']],
                                env=dict(env, **params, PGPASSWORD=password(self.state / 'admin-password')),
                                text=True, capture_output=True, timeout=180)
        require(result.returncode == 0, 'bootstrap failed; check TLS, admin access and partial database state')
        require(result.stdout.splitlines()[-1:] == ['initialized'], 'database or role already present; do not repeat bootstrap')
        for name, db in roles.items():
            login = subprocess.run([*PSQL, '-U', 'hydra_' + name, '-d', db, '-c', 'SELECT 1'],
                                   env=dict(env, PGPASSWORD=passwords[name]), capture_output=True, timeout=20)
            require(login.returncode == 0, 'database initialized but role login failed: ' + name)
        self.observe('fresh')

    def run(self, name, command, payload=None):
        self.check_session()
        args = self.ssh.command(self.targets[name], command)
        result = subprocess.run(args, cwd=self.state, text=True, input='' if payload is None else json.dumps(payload, allow_nan=False),
                                stdout=subprocess.PIPE, timeout=240)
        require(result.returncode == 0, f'{name}: {command} failed; check host and operator checkpoints')
        return result.stdout.strip()

    def observer_query(self, db, sql):
        self.check_session()
        env = dict(self.database_env(), PGPASSWORD=password(self.state / 'inputs/observer-password'),
                   PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=10000')
        cmd = [*PSQL, '-U', 'hydra_observer', '-d', db, '-c', sql]
        return decode(subprocess.check_output(cmd, text=True, env=env, timeout=30))

    def observe(self, phase='live'):
        # Only bootstrap, prepare and the original roster operation may use
        # owner logins. A missing or broken observer is never a fallback.
        inputs = self.state / 'inputs'
        observer = inputs / 'observer-password'
        if phase not in ('fresh', *PREPARATION, 'owner-live', 'owner-roster'):
            check = 'verification of installation and progress' if phase == 'live' else phase
            require(occupied(observer), f'{check} requires the independent observer')
            return observation(self.observer_query, phase)
        require(not occupied(observer) and not occupied(self.state / 'grants-started.json'),
                'owner observations disabled after grants')
        # Hydra clears every PG variable except the private service file.
        route = ''.join(f'{key}={value}\n' for key, value in self.database_route().items())
        with tempfile.NamedTemporaryFile(mode='w', dir=self.state) as services:
            for db in DATABASES:
                name, pw = owner_login(inputs, db)
                services.write(f'[{db}]\n{route}dbname={db}\nuser={name}\npassword={pw}\n')
            services.flush()
            cmd = ['hydra-fleet-observe', phase.removeprefix('owner-')]
            env = dict(PATH=os.environ['PATH'], PGSERVICEFILE=services.name)
            output = subprocess.check_output(cmd, text=True, env=env, timeout=120)
        return None if phase == 'fresh' else decode(output)

    def describe(self, name):
        expected = {k: self.inventory[k] for k in ('endpoints', 'writer', 'cache', 'staging')}
        expected.update(name=name, registration=REGISTRATION, host=self.inventory['hosts'][name])
        expected.update(workload_binding(self.inventory))
        if 'shared_evaluation' in self.inventory:
            require(self.inventory['shared_evaluation'] is True, 'invalid shared evaluation inventory')
            expected['shared_evaluation'] = True
        actual = decode(self.run(name, 'hydra-fleet-install describe'))
        require(matches(actual, expected), f'{name}: wrong installed host, route or deployment')

    def ready(self, name):
        self.run(name, 'hydra-fleet-install enable')
        self.run(name, 'hydra-fleet-ready')


def check_worker(io, name, model, message):
    actual = decode(io.run(name, 'cat /run/hydra-fleet/worker.json'))
    require(matches(actual, model), message)


def one_shot(io, cfg, args, *, renderer=None):
    # Initial registration targets the explicit renderer. Capacity callers
    # hold both session locks and use the elected pass's selected controller.
    target, prefix = (io.control, 'capacity') if renderer is None else (renderer, 'register')
    cmd = (f'umask 077; cfg=$(mktemp /run/hydra-{prefix}.XXXXXXXX) || exit 1; '
           "trap 'rm -f -- \"$cfg\"' EXIT; cat > \"$cfg\" && hydra-scheduler-postgres " + args)
    return decode(io.run(target, cmd, cfg))


class Operator:
    # Set only after checking the installation, roster and progress together.
    # A lower-bound comparison alone (e.g. a capacity replica) cannot set it.
    _verified_progress = None

    def __init__(self, transport, state):
        self.io, self.state = transport, state
        self.hosts = transport.inventory['hosts']
        self.controls = sorted(n for n, h in self.hosts.items() if h['role'] == 'control')
        # Keep the distributed operator's sorted first host as the sole
        # journal writer, including for lost-reply recovery. Activation and
        # service restore must still visit every listener for that journal.
        self.listeners = sorted(n for n, h in self.hosts.items() if h['role'] == 'evaluator')
        self.journal_owners = {}
        for name in self.listeners:
            self.journal_owners.setdefault(self.hosts[name]['lane'], name)
        self.primary = self.controls[0]
        self.preparing = state / 'preparing.json'
        self.steps = {phase: state / f'{phase}-started.json' for phase in PREPARATION}
        self.pending = state / 'pending.json'
        self.started = state / 'roster-started.json'
        self.completed = state / 'completed.json'
        self.progress = state / 'progress.json'

    def plan(self, host, action, payload):
        return decode(self.io.run(host, 'hydra-fleet-plan ' + action, payload))

    def inputs(self, names):
        # Read and check *every* required file before the first transfer. A
        # controller restore needs neither artifact private key nor worker DB password.
        secrets = self.state / 'inputs'
        private(secrets, directory=True)
        keys = load(self.state / 'public.json')
        require(set(keys) == {'staging', 'artifact'} and sorted(keys['staging']) == self.controls,
                'public trust does not cover the inventory')
        ca = read(secrets / 'ca.pem')
        roles = {}
        for name in names:
            host = self.hosts[name]
            role = host['role']
            login = 'eval_' + host['lane'] if role == 'evaluator' else role
            if role == 'worker':
                require((secrets / 'artifacts').exists(), 'missing artifact signing key')
            files = {'ca.pem': ca, 'password': role_password(secrets, login)}
            if role == 'control':
                files['input-key'] = read(secrets / f'staging-{name}')
                require(public_key(files['input-key']) == keys['staging'][name], 'wrong staging key: ' + name)
            elif role == 'worker':
                files['signing'] = read(secrets / 'artifacts')
                require(public_key(files['signing']) == keys['artifact'], 'wrong artifact signing key')
                files['trusted'] = ' '.join(keys['staging'][n] for n in self.controls)
                if self.io.fixture:
                    files['aws'] = read(secrets / 'garage')
            roles[name] = files
        return keys, roles

    def check_inputs(self, roles, config=None, roster=None):
        # An observer login cannot vouch for application passwords or for
        # existing host checkpoints. Send only each host's own inputs over
        # pinned SSH. Never accept an empty or interrupted response as proof.
        for name, files in roles.items():
            probe = dict(credentials=files, config=config)
            if roster is not None and name in self.controls:
                probe['roster'] = roster
            require(self.io.run(name, 'hydra-fleet-install check-inputs', probe) == 'validated',
                    f'{name}: invalid host input check')

    def require_new(self, *, resuming=False):
        paths = [self.pending, self.started, self.completed, self.progress]
        if not resuming:
            paths += [self.preparing, *self.steps.values()]
        require(not any(map(occupied, paths)), 'operator state exists; do not provision again')

    def preparation(self, keys):
        # Preparation through roster completion is bound to the original hosts.
        request = dict(format=1, registration=REGISTRATION, keys=keys, hosts=self.io.pins, inventory=self.io.inventory)
        if not self.io.fixture:
            # The EC2 inventory alone does not identify the account.
            require(isinstance(getattr(self.io, 'owner', None), str) and self.io.owner, 'missing VM owner')
            request['owner'] = expected_account(self.io.owner, self.io.inventory)
        return request

    def check_owner(self, keys):
        # Completed restores may replace hosts and SSH pins, not the cloud
        # owner or workload. Keep the original authenticated preparation.
        if self.io.fixture:
            return
        require(self.preparing.is_file(), 'missing original preparation')
        original = load(self.preparing)
        current = self.preparation(keys)
        inventory = original.get('inventory')
        require(isinstance(inventory, dict) and isinstance(original.get('hosts'), list) and
                inventory.get('provider') == self.io.inventory.get('provider') and
                inventory.get('account') == self.io.inventory.get('account') and
                matches(original, dict(current, inventory=inventory, hosts=original['hosts'])),
                'changed preparation; restore the original VM owner')
        require(matches(workload_binding(inventory), workload_binding(self.io.inventory)),
                'changed preparation; restore the original VM workload')

    def _setup(self, verb, lane, authorities):
        payload = dict(zip('ab', authorities, strict=True))
        return decode(self.io.run(self.primary, f'hydra-fleet-install {verb} {lane}', payload))

    def prepare(self, *, resuming=False):
        self.require_new(resuming=resuming)
        keys, roles = self.inputs(self.hosts)
        request = self.preparation(keys)
        started = [k for k, p in self.steps.items() if occupied(p)]
        if resuming:
            require(matches(load(self.preparing), request), 'changed preparation; restore the original inputs')
            require(started == list(self.steps)[:len(started)], 'noncontiguous preparation intents')
        if not started:
            self.io.observe('fresh')
        for name in roles:
            self.io.describe(name)
        require(self.plan(self.primary, 'validKeys', keys) is True,
                'expected independent staging and artifact signing keys')
        if not started:
            self.check_inputs(roles)
        if not resuming:
            publish(self.preparing, request)
        transfer = 'match-credentials' if started else 'receive credentials'
        for name, files in roles.items():
            self.io.run(name, 'hydra-fleet-install ' + transfer, files)

        # A started command is never sent again. Gather its durable receipt
        # from the original host. Each next intent pins the complete prefix.
        # Validate the *latest* prefix against the live databases before any
        # new invocation: a stale backup must fail even on matching SSH pins.
        boot = {'authorities': []}
        for index, (stage, path) in enumerate(self.steps.items()):
            operation, lane = stage.split('-')
            retrieving = stage in started
            intent = dict(request=request, stage=stage, before=boot)
            if retrieving:
                require(matches(load(path), intent), f'{stage}: conflicting request or earlier receipt')
            else:
                publish(path, intent)
            verb = operation + ('-receipt' if retrieving else '')
            if operation == 'journal':
                authority = self.io.run(self.journal_owners[lane], 'hydra-fleet-install ' + verb)
                require(re.fullmatch('hydra-journal-v1:[a-f0-9]{64}', authority), f'{stage}: invalid authority')
                boot['authorities'].append(authority)
            else:
                boot['receipt_' + lane] = self._setup(verb, lane, boot['authorities'])
            if index + 1 < len(started):
                continue
            live = self.io.observe(stage)
            if stage != 'setup-b':
                valid = self.plan(self.primary, 'preparing', dict(boot=boot, live=live))
                require(valid is True, f'{stage}: receipt or live binding mismatch')
            else:
                publish(self.pending, self.plan(self.primary, 'installation', dict(boot=boot, keys=keys, live=live)))

    def _original_intents(self, saved):
        return all(matches(load(path), saved) for path in (self.pending, self.started))

    def check_progress(self, completed, *, advance=False):
        # A retained, independently backed-up lower bound; NOT the current
        # count of busy workers or a timestamp. A valid transition may add
        # grants and results, but must never replace an observed fact.
        def validate(facts):
            require(isinstance(facts, dict) and set(facts) == {*DATABASES, 'directory'}, 'incomplete progress observations')
            for db in DATABASES:
                rows = facts[db]
                require(isinstance(rows, list) and all(map(digest, rows)) and len(rows) == len(set(rows)),
                        'invalid evidence: ' + db)
            routes = facts['directory']
            require(isinstance(routes, dict) and all(
                digest(key) and isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str)
                and re.fullmatch('[1-9][0-9]*', entry[0]) and digest(entry[1]) for key, entry in routes.items()),
                'invalid directory evidence')

        current = self.io.observe('progress')
        validate(current)
        missing = 'missing progress witness; restore the latest backup'
        require(self.progress.exists(), missing)
        old = load(self.progress)
        if old == initial_progress(completed['record']):
            require(advance and not any(current.values()), missing)
            require(self._original_intents(completed['record']), 'initial checkpoint requires original activation records')
        else:
            previous = old['facts']
            validate(previous)
            require(matches(old, progress_witness(completed, previous)), 'damaged or foreign progress witness')
            for db in DATABASES:
                require(set(previous[db]).issubset(current[db]), 'progress regressed: ' + db)
            for role, before in previous['directory'].items():
                now = current['directory'].get(role)
                # Decimal strings: revision is an unbounded PostgreSQL numeric,
                # not a machine integer or an exactly representable jq number.
                require(now and (now == before or (len(now[0]), now[0]) > (len(before[0]), before[0])),
                        'progress regressed: executor directory')
        if advance:
            old = progress_witness(completed, current)
            publish(self.progress, old, advance=True)
        return completed, old['binding']

    def check_roster(self, receipt, saved, phase):
        # At first seal both the direct reply and the recovered receipt must
        # match a fresh, ordered observation. Thereafter the observer view
        # must reproduce the same witness, not just another valid roster.
        scopes = self.io.observe(phase)
        if phase == 'owner-roster':
            require(isinstance(scopes, list) and len(scopes) == 2 and all(
                isinstance(row, dict) and set(row) == {'lane', 'scope'} and row['lane'] == lane
                and isinstance(row['scope'], str) and re.fullmatch('(?:[0-9a-f]{2})+', row['scope'])
                for lane, row in zip('ab', scopes)), 'invalid roster scopes')
        require(matches(receipt, dict(record=saved, roster=scopes)), 'roster checkpoint mismatch')

    def verified(self, completed, *, advance=False, renderer=None):
        self._verified_progress = None
        data = load(self.completed if completed else self.pending)
        saved = data['record'] if completed else data
        require(matches(workload_binding(saved['bindings']), workload_binding(self.io.inventory)),
                'changed installation workload')
        keys = load(self.state / 'public.json')
        self.check_owner(keys)
        # Before first roster intent, even a valid pending receipt must still
        # refer to two unused lanes. After intent, recover only from evidence.
        phase = 'live' if completed else ('owner-live' if occupied(self.started) else 'setup-b')
        live = self.io.observe(phase)
        checked = self.plan(renderer or self.primary, 'installation', dict(saved=saved, live=live, keys=keys))
        require(matches(checked, saved), 'record differs from live installation')
        if completed:
            self.check_roster(data, saved, 'roster')
            self._verified_progress = self.check_progress(data, advance=advance)
        return saved, live

    def verify_hosts(self, names, *, completed=True, renderer=None, advance=False):
        for name in names:
            self.io.describe(name)
        saved, live = self.verified(completed, renderer=renderer, advance=advance)
        return dict(saved=saved, live=live)

    def projections(self, names, payload, *, renderer=None):
        # A good primary does not prove the last replacement was built
        # against the same model. Force every role's own pure renderer
        # before sending *any* credentials, even on a blank machine.
        required = {'worker': 'worker.json', 'evaluator': 'evaluator.json', 'control': 'shared-schedule.json'}
        remote = [n for n in names if self.hosts[n]['role'] != 'control']
        expected = {}
        if remote:
            expected = self.plan(renderer or self.primary, 'expected', dict(names=remote, **payload))
            require(isinstance(expected, dict) and set(expected) == set(remote), 'incomplete reference projections')
        reference = None
        for name in names:
            files = self.plan(name, 'files', payload)
            role = self.hosts[name]['role']
            require(isinstance(files, dict) and isinstance(files.get(required[role]), dict)
                    and files[required[role]], f'{name}: missing {role} projection')
            if role == 'control':
                # A rolling release can change cadence, not routes, worker
                # identities, jobsets or placement policy between replicas.
                for filename in ('shared-schedule.json', 'lane-a-schedule.json', 'lane-b-schedule.json'):
                    interval = files[filename].pop('interval')
                    require(type(interval) is int and 250 <= interval <= 60_000,
                            f'{name}: invalid controller cadence')
                encoded = canonical(files)
                require(reference is None or encoded == reference, f'{name}: controller projections disagree')
                reference = encoded
            else:
                require(matches(files, expected[name]),
                        f'{name}: {role} projection disagrees with provisioning controller')
        return expected

    def require_released(self):
        # Count charges independently of terminal requests: an acknowledged
        # child does not imply its evaluator's slot grants have been released.
        # This is a read-only maintenance check, not a drain or a fence.
        balances = self.io.observe('balances')
        require(isinstance(balances, dict) and set(balances) == set(LEDGERS) and all(
            isinstance(row, dict) and set(row) == {'unfinished', 'held', 'unpaired'} and
            all(type(n) is int and n >= 0 for n in row.values()) for row in balances.values()),
            'incomplete or invalid ledger balances')
        if any(any(row.values()) for row in balances.values()):
            raise SystemExit('outstanding ledger obligations: ' + json.dumps(balances, sort_keys=True))

    def require_delivery(self):
        # Use the exact verified record, including any EKS roster witness.
        # Neither an edited floor nor a second read of completed.json may
        # select a different route after the live installation check.
        require(self._verified_progress is not None, 'delivery requires verified installation and progress')
        completed, binding = self._verified_progress

        # These are separate observations; require quiescent writers. A
        # registration can be durable before any ledger holds a reservation.
        rows = self.io.observe('delivery')
        require(isinstance(rows, dict) and set(rows) == set(DELIVERY), 'incomplete delivery evidence')
        seen = {}
        for db in DELIVERY:
            row = rows[db]
            invalid = 'invalid or unsuccessful delivery evidence: ' + db
            # Require all assignment links, retirements and cursors. A v5
            # view can miss a pending selection on the winning transfer.
            require(isinstance(row, dict) and set(row) == {'format', 'invalid', 'tokens'} and
                    type(row['format']) is int and row['format'] == 7 and
                    type(row['invalid']) is int and row['invalid'] == 0 and isinstance(row['tokens'], list), invalid)
            observed = {}
            ledger = db.startswith('ledger_')
            journal = db.startswith('journal_')
            source = db.startswith('source_')
            for token in row['tokens']:
                require(isinstance(token, list) and len(token) == 5, invalid)
                identity, enrollment, selection, pages, extra = token
                require(digest(identity) and identity not in observed and
                        (digest(enrollment) if ledger or source else enrollment is None) and
                        (digest(selection) if ledger or db == 'managed' else selection is None) and
                        (digest(pages) if ledger or journal else pages is None), invalid)
                if journal:
                    require(isinstance(extra, list) and len(extra) == 4 and type(extra[0]) is int and
                            extra[0] in (0, 1) and type(extra[1]) is bool and type(extra[2]) is int and
                            extra[2] > 0 and digest(extra[3]), invalid)
                elif ledger and extra is not None:
                    require(isinstance(extra, list) and len(extra) == 4 and
                            extra[1] in ('external-termination', 'journal-quiescent') and
                            all(digest(extra[i]) for i in (0, 2, 3)), invalid)
                else:
                    require(digest(extra) if source else extra is None, invalid)
                observed[identity] = enrollment, selection, pages, extra
            seen[db] = observed

        # check_progress has already checked that this independently saved
        # lower bound is a subset. Require coverage of every registration
        # and retirement, not just equality of the current row counts.
        progress = load(self.progress)
        floor = progress['facts']
        require(progress['binding'] == binding and matches(progress, progress_witness(completed, floor)),
                'changed progress witness')
        routes = journal_routes(completed['record'])
        selected = {}
        journals = {lane: dict(seen['journal_' + lane]) for lane in 'ab'}
        for lane in 'ab':
            ledger = seen['ledger_' + lane]
            source = seen['source_' + lane]
            require(source.keys() == ledger.keys() and all(source[k][0] == v[0] for k, v in ledger.items()),
                    'accepted triggers and successful evaluations differ: ' + lane)
            require(selected.keys().isdisjoint(ledger), 'overlapping invocation ranges')
            selected.update({k: (None, v[1], None, None) for k, v in ledger.items()})
        require(seen['managed'] == selected, 'accepted triggers and successful builds differ')

        for lane, (primary, peer) in routes.items():
            mismatch = 'sealed journal and successful evaluations differ: ' + lane
            for key, (_, _, pages, transfer) in seen['ledger_' + lane].items():
                original = journals[primary].pop(key, None)
                require(original and original[3][0] == 0, mismatch)
                if transfer is None:
                    require(original[2] == pages and original[3][1], mismatch)
                    continue
                trigger, mode, prefix, retirement = transfer
                require(trigger == seen['source_' + lane][key][3], 'transfer does not match trigger: ' + lane)
                require(retirement in floor['ledger_' + lane], 'unwitnessed evaluator retirement: ' + lane)
                # An original that returned may have different late bytes.
                # Compare only the frozen prefix, never select that suffix.
                # An external exit requires the exact, unsealed prefix.
                other = journals[peer].pop(key, None)
                require(other and other[2] == pages and other[3][:3] == [1, True, 2] and
                        original[3][3] == prefix, mismatch)
                if mode == 'external-termination':
                    require(original[2] == prefix and original[3][1:3] == [False, 1], mismatch)
                else:
                    require(original[3][1:3] == [True, 2], mismatch)
        for lane in 'ab':
            require(not journals[lane], 'unexpected journal attempt: ' + lane)
            db = 'source_' + lane
            require(len(floor[db]) == len(seen[db]), 'unwitnessed trigger registrations: ' + db)
        return progress

    def preflight(self):
        names = sorted(self.hosts)
        self.projections(names, self.verify_hosts(names))

    def configure(self, action):
        restoring = action in ('restore-controllers', 'restore-services')
        configured = restoring or action in ('activate', 'reinstall')
        services = self.controls if action == 'restore-controllers' else self.listeners + self.controls
        names = sorted(services if restoring else self.hosts)
        if not configured:
            require(action in ('configure', 'finalize'), 'unknown installation action')
            require(not occupied(self.completed), 'use reinstall for a completed installation')
        keys, roles = self.inputs(names)
        if not configured:
            require(matches(load(self.preparing), self.preparation(keys)),
                    'changed preparation; restore the original inputs')
        payload = self.verify_hosts(names, completed=configured)
        saved = payload['saved']
        require(saved['bindings']['keys'] == keys, 'changed installation trust')
        if action == 'activate':
            require(self._original_intents(saved), 'initial activation requires the original intent; use reinstall for recovery')
        started = occupied(self.started)
        reserved = occupied(self.progress)
        if not configured:
            require(reserved or not started, 'missing progress witness after roster intent; reconcile before retry')
            require(not reserved or load(self.progress) == initial_progress(saved),
                    'expected an initial progress reservation; restore the completed installation')
            if not started:
                # B binds only part of A. Check both original receipts before
                # sending even the first credential-bearing probe.
                for lane in 'ab':
                    reply = self._setup('setup-receipt', lane, saved['authorities'])
                    require(matches(reply, saved['receipt_' + lane]), f'wrong setup receipt: {lane}')
        if not configured and started:
            # A lost reply is NOT a new request. Recover without mutating any role.
            require(action == 'finalize', 'roster already started; reconcile with finalize')
            require(matches(load(self.started), saved), 'changed pending installation')
            result = self.io.run(self.primary, 'hydra-fleet-install receipt')
        else:
            self.projections(names, payload)
            config = {'record.json': json.dumps(saved), 'live.json': json.dumps(payload['live'])}
            self.check_inputs(roles, config, self._verified_progress[0]['roster'] if configured else None)
            for name in names:
                self.io.run(name, 'hydra-fleet-install receive credentials', roles[name])
                self.io.run(name, 'hydra-fleet-install receive config', config)
            if action == 'finalize':
                if not reserved:
                    publish(self.progress, initial_progress(saved))
                require(matches(self.io.observe('setup-b'), payload['live']), 'changed installation before roster')
                publish(self.started, saved)
                result = self.io.run(self.primary, 'hydra-fleet-install roster', payload['live'])
        if action == 'finalize':
            receipt = decode(result)
            self.check_roster(receipt, saved, 'owner-roster')
            publish(self.completed, receipt)
        elif configured:
            # Never open ingress before grants and a verified progress floor. Never enable workers.
            for name in services:
                self.io.ready(name)

    def check_controllers(self, renderer, names, expected, *, guard, mismatch):
        # The renderer was described before verification. Still check its
        # phase-specific guard and running policy, just like every peer.
        for name in names:
            if name != renderer:
                self.io.describe(name)
            if guard is not None:
                self.io.run(name, guard)
            actual = decode(self.io.run(name, 'cat /run/hydra-fleet/host-group.json'))
            require(matches(actual, expected), mismatch + ': ' + name)

    def worker_context(self, worker, renderer):
        require(not self.io.fixture and worker in self.hosts and self.hosts[worker]['role'] == 'worker',
                'select an EC2 worker for admission or registration')
        account = expected_account(read(self.state / 'expected-account'), self.io.inventory)
        require(account == self.io.owner, 'changed VM owner')
        payload = self.verify_hosts([renderer, worker], renderer=renderer)
        files = self.projections([worker], payload, renderer=renderer)
        return account, files[worker]['worker.json'], payload

    def inspect(self, renderer):
        raw = self.io.run(renderer, 'hydra-scheduler-postgres inspect-managed-host-group /run/hydra-fleet/host-group.json')
        return decode(raw)

    def actor(self, worker):
        return self.io.run(worker, 'systemctl is-active --quiet hydra-worker && systemctl show -p InvocationID --value hydra-worker')

    def capture_admissions(self, models, renderer, account):
        # Bracket the same read-only group inspection for every invocation.
        first = {name: self.actor(name) for name in models}
        report = self.inspect(renderer)
        proofs = {}
        for name, model in models.items():
            require(first[name] == self.actor(name), 'worker restarted during inspection')
            proofs[name] = capture(self.io.inventory, name, model, account, first[name], report)
        return proofs

    def register_initial(self, worker, renderer, invocation):
        # An operator-supplied ID plus a pinned SSH observation, never an
        # identity learned by probing an untrusted route. No worker start,
        # directory advertisement, post-drain reopening or loss recovery.
        require(isinstance(invocation, str) and re.fullmatch('[a-f0-9]{32}', invocation),
                'supply the exact systemd invocation for first registration')
        account, model, payload = self.worker_context(worker, renderer)
        claimant = model['claimant']
        require(isinstance(claimant, str) and re.fullmatch('[1-9][0-9]*', claimant), 'invalid claimant')
        check_worker(self.io, worker, model, 'running worker configuration differs from projection')
        # Serialize all operators and quiesce ingress externally. A sequence
        # of reads cannot fence concurrent fleet or machine administration.
        check = ('for u in hydra-gateway hydra-scheduler hydra-host-group.timer hydra-host-group; do '
                 'test "$(systemctl show -p LoadState --value "$u")" = loaded && '
                 'test "$(systemctl show -p ActiveState --value "$u")" = inactive || exit 1; done')
        expected = self.plan(renderer, 'files', payload)['host-group.json']
        require(expected['allowReopen'] is False, 'initial registration requires reopening disabled')
        require(all('expectedWorker' not in m for m in expected['members']),
                'first registration requires unbound worker policies')
        self.check_controllers(renderer, self.controls, expected, guard=check,
                               mismatch='controller policy differs from initial installation')
        require(self.io.observe('progress') == empty_progress(), 'not a fresh fleet; cannot register')

        # A no-work admission followed by closeIdle need not leave any
        # directory or progress facts. Preserve the original attempt before
        # crossing SSH. A closed gate after intent is never permission to retry.
        binding = fingerprint([account, self.io.inventory, self.io.pins, payload['saved'], expected])

        def routes(members):
            # The earlier intent pins the entire policy, but its worker
            # name alone does not bind this inspection to the same port.
            return sorted((m['claimant'], m['host'], m['port']) for m in members)

        def pending():
            require(self.actor(worker) == invocation, 'worker invocation mismatch')
            report = self.inspect(renderer)
            needs_write = pending_first(self.io.inventory, worker, model, invocation, report)
            require(self.actor(worker) == invocation, 'worker restarted during inspection')
            require(all(type(m['port']) is int for m in report['members']) and
                    routes(report['members']) == routes(expected['members']), 'changed inspected routes')
            for m in report['members']:
                who = m['claimant']
                require(re.fullmatch('[1-9][0-9]*', who), 'invalid roster claimant')
                path = self.state / f'register-{who}.json'
                if m['admitted'] is None:
                    require(not occupied(path),
                            'registration intent with a closed gate; reconcile before proceeding')
                else:
                    require(path.exists() and load(path) ==
                            dict(binding=binding, claimant=who, worker=m['host'], invocation=m['admitted']),
                            'missing or incompatible registration intent')
            return needs_write

        issued = pending()
        if issued:
            require_native_vm(self.io, worker)
            publish(self.state / f'register-{claimant}.json',
                    dict(binding=binding, claimant=claimant, worker=worker, invocation=invocation))
            # From this point an error may mean a lost acknowledgement.
            # An identical retry verifies the already-open gate by inspection.
            # The v2 CLI requires allowReopen even for an empty gate. Bind
            # this one elected call to the verified actor. Never change the
            # installed timer policy or store a reusable reopening config.
            members = [dict(m, expectedWorker=invocation) if m['claimant'] == claimant else m
                       for m in expected['members']]
            once = dict(expected, allowReopen=True, members=members)
            args = f'register-managed-host-group "$cfg" {claimant} {invocation} --no-advertise --once'
            result = one_shot(self.io, once, args, renderer=renderer)
            registration_receipt(result, model, invocation)
            require(not pending(), 'registration not confirmed; keep dispatch disabled and reconcile')
        return dict(machine(self.io.inventory, worker, account), claimant=claimant, invocation=invocation,
                    issued=issued, status='awaiting-advertisement')

    def apply(self, action, *, renderer=None):
        if renderer is not None:
            require(action in VERIFICATION and renderer in self.controls,
                    'select a pinned controller for verification or checkpoint only')
        if action == 'bootstrap':
            self.require_new()
            self.io.bootstrap()
        elif action in ('prepare', 'resume-prepare'):
            self.prepare(resuming=action == 'resume-prepare')
        elif action == 'preflight':
            self.preflight()
        elif action in VERIFICATION:
            self.verify_hosts([renderer or self.primary], advance=action == 'checkpoint', renderer=renderer)
            if action in ('verify-released', 'verify-settled'):
                self.require_released()
            if action == 'verify-settled':
                self.require_delivery()
        else:
            self.configure(action)
