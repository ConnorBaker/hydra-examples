"""Install narrowly scoped observer views as the owners, not a persistent DBA."""
import os
from pathlib import Path
import secrets
import subprocess

from static_operator import (ADMIN_PSQL, DATABASES, PSQL, decode, empty_progress, initial_progress, matches,
                             occupied, owner_login, password, publish, read, require)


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
    result = subprocess.run(ADMIN_PSQL, text=True, env=env,
                            capture_output=True, timeout=30, input='\n'.join([*statements, 'COMMIT;']))
    require(result.returncode == 0, 'databases initialized but observer creation uncertain; inspect before continuing')


def grant_file(path):
    require(path.is_file(), f'missing grant file: {path.name}')
    # Fail before publishing intent, even for an unreadable late file.
    path.read_text(encoding='utf-8')
    return str(path)


def unprivileged(role):
    return f"""EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}' AND rolcanlogin
                    AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
                    AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = pg_roles.oid))"""


def install(io):
    op = io.operator
    state, inputs = io.state, io.state / 'inputs'
    original = state / 'observer-password'
    final = inputs / 'observer-password'
    require(not occupied(final), 'observer already configured')
    started = state / 'grants-started.json'
    require(not occupied(started), 'grant installation started; reconcile before continuing')
    password(original)
    saved, _ = op.verified(False)
    require(matches(decode(read(op.completed)), dict(record=saved, roster=io.observe('owner-roster')))
            and matches(decode(read(op.progress)), initial_progress(saved)), 'expected a fresh, finalized group')
    for name in op.controls:
        io.run(name, 'test ! -e /var/lib/hydra-fleet-install/armed')
    env = io.database_env() | {'PGOPTIONS': '-c statement_timeout=15000 -c lock_timeout=5000'}
    checks = f"""NOT pg_is_in_recovery()
        AND has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')
        AND to_regnamespace('hydra_fleet_observer') IS NULL AND {unprivileged('hydra_observer')}"""
    if io.managed:
        checks += f" AND to_regnamespace('fleet_capacity') IS NULL AND {unprivileged('hydra_capacity')}"
    # Preflight every login, view namespace and observer before the first write.
    # Hydra includes both projections relative to fleet-observer.sql. Keep
    # CONNECT and any capacity grants in that same owner transaction.
    here = Path(__file__).parent
    installer = grant_file(here / 'postgres/fleet-observer.sql')
    grant_file(here / 'postgres/fleet-binding.sql')
    grant_file(here / 'postgres/fleet-delivery.sql')
    capacity = grant_file(here / 'grant-capacity.sql') if io.managed else None
    prepare = r"""SELECT true AS target WHERE current_database() = :'fleet_database' \gset
        GRANT CONNECT ON DATABASE :"fleet_database" TO hydra_observer;
    """
    sessions = {}
    for db in DATABASES:
        login, pw = owner_login(inputs, db)
        args = [*PSQL, '-U', login, '-d', db]
        opts = dict(env=env | {'PGPASSWORD': pw}, text=True, timeout=45)
        command = [*args, '-1', '-v', f'fleet_database={db}', '-v', 'fleet_observer=hydra_observer',
                   '-v', 'fleet_kind=' + db.split('_')[0], '-f', '-', '-f', installer]
        if db == 'managed' and capacity:
            command.extend(['-f', capacity])
        sessions[db] = command, opts
        query = f"SELECT current_user = '{login}' AND current_database() = '{db}' AND {checks}"
        result = subprocess.check_output([*args, '-c', query], **opts)
        require(result.strip() == 't', 'not a fresh observer installation: ' + db)
    publish(started, saved)
    for command, opts in sessions.values():
        subprocess.run(command, input=prepare, check=True, **opts)
    # Switch the operator to the observer only after all seven transactions.
    os.link(original, final)
    require(io.observe('progress') == empty_progress(), 'observer did not see a fresh group')
    op.require_released()
    print('Installed observer grants; run checkpoint and verify-settled before first registration')
