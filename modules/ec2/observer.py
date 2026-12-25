"""Install narrowly scoped observer views as the owners, not a persistent DBA."""
import os
from pathlib import Path
import secrets
import subprocess

from static_operator import DATABASES, decode, initial_progress, matches, password, publish, read, require


PSQL = ['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1']


def create_login(io):
    # The bootstrap role still has CREATEROLE on postgres. It must *not*
    # regain membership in or login access to the application databases.
    env = dict(io.database_env(), PGPASSWORD=password(io.state / 'admin-password'))
    statements = ['BEGIN;']
    for name in (['observer', 'capacity'] if io.managed else ['observer']):
        pending = io.state / (name + '-password')
        with pending.open('x') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(secrets.token_hex(32))
            f.flush()
            os.fsync(f.fileno())
        var = 'HYDRA_' + name.upper() + '_PASSWORD'
        env[var] = password(pending)
        statements.extend([rf'\getenv secret {var}', f"CREATE ROLE hydra_{name} LOGIN NOINHERIT PASSWORD :'secret';"])
    result = subprocess.run([*PSQL, '-U', 'hydra_admin', '-d', 'postgres'], text=True, env=env,
                            capture_output=True, timeout=30, input='\n'.join([*statements, 'COMMIT;']))
    require(result.returncode == 0, 'databases initialized but observer creation uncertain; inspect before continuing')


def owner(db):
    # The initial schema and tables in managed were created by hydra_control,
    # a member of the NOLOGIN database owner. The journals have distinct owners.
    return 'eval-' + db[-1] if db.startswith('journal_') else 'control'


def scripts(managed):
    # Keep the reviewed DBA projections verbatim. Only the initial multi-DB
    # GRANT CONNECT needs splitting. Each psql session runs on exactly one
    # database and gets just its own password. Reuse the shared \gset blocks.
    result = {db: f'GRANT CONNECT ON DATABASE {db} TO hydra_observer;\n' for db in DATABASES}
    files = ['observer', 'retirement-audit', 'release-audit', 'settlement-audit']
    if managed:
        files.append('capacity')
    for name in files:
        source = Path(__file__).with_name(f'grant-{name}.sql').read_text()
        if name == 'observer':
            initial, separator, source = source.partition('-- Opaque progress facts only.')
            grouped = initial.partition('GRANT CONNECT ON DATABASE ')[2].partition(' TO hydra_observer;')[0]
            require(separator and tuple(db.strip() for db in grouped.split(',')) == DATABASES
                    and tuple(db for db, _ in sections(initial)) == DATABASES, 'unexpected observer grants')
            for db, part in sections(initial):
                result[db] += part
            source = '-- Opaque progress facts only.' + source
        common = source.partition('\\connect ')[0]
        for db, part in sections(source):
            result[db] += common + part
    return result


def sections(sql):
    for block in sql.split('\\connect ')[1:]:
        db, _, part = block.partition('\n')
        require(db in DATABASES, 'unexpected grant target')
        yield db, part


def install(io):
    op = io.operator
    state, inputs = io.state, io.state / 'inputs'
    original = state / 'observer-password'
    final = inputs / 'observer-password'
    require(not (final.exists() or final.is_symlink()), 'observer already configured')
    started = state / 'grants-started.json'
    require(not (started.exists() or started.is_symlink()), 'grant installation started; reconcile before continuing')
    password(original)
    saved, _ = op.verified(False)
    require(matches(decode(read(op.completed)), dict(record=saved, roster=io.observe('roster')))
            and matches(decode(read(op.progress)), initial_progress(saved)), 'expected a fresh, finalized group')
    for name in op.controls:
        io.run(name, 'test ! -e /var/lib/hydra-fleet-install/armed')
    commands = scripts(io.managed)
    env = io.database_env() | {'PGOPTIONS': '-c statement_timeout=15000 -c lock_timeout=5000'}
    checks = """SELECT current_user = :USER_EXPECTED AND NOT pg_is_in_recovery()
        AND to_regnamespace('fleet_evidence') IS NULL
        AND EXISTS (SELECT FROM pg_roles WHERE rolname = 'hydra_observer' AND rolcanlogin
                    AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
                    AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = pg_roles.oid))"""
    if io.managed:
        checks += " AND to_regnamespace('fleet_capacity') IS NULL AND " + checks[checks.index('EXISTS'):].replace(
            'hydra_observer', 'hydra_capacity')
    # Preflight every login, view namespace and observer before the first write.
    sessions = {}
    for db in DATABASES:
        role = owner(db)
        login = 'hydra_' + role.replace('-', '_')
        args = [*PSQL, '-U', login, '-d', db]
        opts = dict(env=env | {'PGPASSWORD': password(inputs / ('password-' + role))}, text=True, timeout=45)
        sessions[db] = args, opts
        result = subprocess.check_output([*args, '-c', checks.replace(':USER_EXPECTED', "'" + login + "'")], **opts)
        require(result.strip() == 't', 'not a fresh observer installation: ' + db)
    publish(started, saved)
    for db, sql in commands.items():
        args, opts = sessions[db]
        subprocess.run([*args, '-1', '-f', '-'], input=sql, check=True, **opts)
    # Switch the operator to the observer only after all seven transactions.
    os.link(original, final)
    require(not any(io.observe('progress').values()), 'observer did not see a fresh group')
    op.require_released()
    if io.managed:
        require(matches(io.demand(), dict(pending=0, charged=0, selected=0, routes=[])), 'unexpected capacity on new group')
    print('Installed observer grants; run checkpoint and verify-settled before first registration')
