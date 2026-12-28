"""Exercise the packaged EC2 preflights and shared psql input on a private PG18."""
import os
import shlex
import subprocess
import sys
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from threading import Timer


OWNERS = {
    'source_a': 'hydra_control', 'ledger_a': 'hydra_control',
    'source_b': 'hydra_control', 'ledger_b': 'hydra_control',
    'managed': 'hydra_managed_owner',
    'journal_a': 'hydra_eval_a', 'journal_b': 'hydra_eval_b',
}
ROLES = sorted(set(OWNERS.values()) | {'hydra_worker'})


@contextmanager
def interactive(args, env):
    # Never wait forever for a changed prompt, including during error cleanup.
    with subprocess.Popen(args, env=env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        deadline = Timer(25, proc.kill)
        deadline.start()
        try:
            yield proc
            assert proc.wait() == 0, args
        finally:
            deadline.cancel()
            if proc.poll() is None:
                proc.kill()


def check(env, wrapper, grouped, shared, receiver):
    client = ['psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1']
    admin = [*client, '-U', 'hydra_admin', '-d', 'postgres']

    def sql(statement, db='postgres'):
        return subprocess.check_output([*client, '-U', 'lab', '-d', db, '-c', statement],
                                       env=env, text=True, timeout=10).strip()

    def occupied(script):
        # The refusal must not even replace or update a reserved role/database.
        catalog = """SELECT rolname, oid, xmin FROM pg_authid WHERE rolname LIKE 'hydra_%'
                     UNION ALL SELECT datname, oid, xmin FROM pg_database WHERE NOT datistemplate ORDER BY 2"""
        def snapshot():
            members = sql('SELECT *, xmin FROM pg_auth_members ORDER BY oid')
            acls = (sql('SELECT *, xmin FROM pg_default_acl ORDER BY oid', 'managed')
                    if sql("SELECT 1 FROM pg_database WHERE datname='managed'") else '')
            return sql(catalog), members, acls

        before = snapshot()
        result = subprocess.check_output([*admin, '-f', script], env=env, text=True, timeout=10)
        assert result.strip() == 'occupied' and snapshot() == before, (script, result)

    def install(script, expected):
        # Single-step the actual file (including \gexec). Before each
        # statement inspect its backend from an independent postgres session.
        steps, output = [], []
        with interactive([*admin, '-s', '-f', script], env) as proc:
            for line in proc.stdout:
                if line.startswith('/**(press return to proceed'):
                    step = sql("""
                      SELECT datname, EXISTS (SELECT FROM pg_locks WHERE pid=a.pid
                        AND locktype='advisory' AND mode='ExclusiveLock' AND granted
                        AND classid=0 AND objid=71564371 AND objsubid=1)
                      FROM pg_stat_activity a WHERE usename='hydra_admin'
                      ORDER BY backend_start DESC LIMIT 1""")
                    if step == 'managed|f' and step not in steps:
                        # The original backend must release its remaining hold
                        # on disconnect, not when the entire script exits.
                        sql('SELECT pg_advisory_lock(71564371)')
                    steps.append(step)
                    print(file=proc.stdin, flush=True)
                elif line.strip() in ('initialized', 't'):
                    output.append(line.strip())
        # Exactly one unlocked statement (the acquisition), then continuous
        # coverage of preflight and DDL, and no lock after either reconnect.
        assert steps[:1] == ['postgres|f'] and [s for s, _ in groupby(steps[1:])] == [
            'postgres|t', 'managed|f', 'postgres|f'], steps
        assert output == expected, (script, output)

    def grants(phase):
        actual = sql("""
          SELECT datname, pg_get_userbyid(datdba), rolname, privilege
          FROM pg_database d CROSS JOIN pg_roles r CROSS JOIN unnest(ARRAY['CONNECT','CREATE','TEMP']) privilege
          WHERE NOT datistemplate AND datname <> 'postgres' AND rolname LIKE 'hydra_%'
            AND has_database_privilege(r.oid, d.oid, privilege)""")
        want = {f'{db}|{owner}|{user}|{priv}' for db, owner in OWNERS.items()
                for user in ([owner, 'hydra_control', 'hydra_worker'] if db == 'managed' else [owner])
                for priv in ('CONNECT', 'CREATE', 'TEMP')}
        assert set(actual.splitlines()) == want, (phase, set(actual.splitlines()) ^ want)
        unsafe = sql("""
          SELECT rolname FROM pg_roles WHERE rolname LIKE 'hydra_%' AND rolname <> 'hydra_admin'
            AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolcanlogin <> (rolname <> 'hydra_managed_owner')
                 OR pg_has_role('hydra_admin', oid, 'SET') OR pg_has_role('hydra_admin', oid, 'USAGE'))""")
        assert not unsafe, (phase, unsafe)
        grants = sql("""
          SELECT pg_get_userbyid(defaclrole), defaclobjtype, privilege_type
          FROM pg_default_acl CROSS JOIN LATERAL aclexplode(defaclacl)
          WHERE defaclnamespace=0 AND grantee='hydra_managed_owner'::regrole""", 'managed')
        privileges = {'f': 'EXECUTE', 'n': 'USAGE CREATE', 'S': 'USAGE SELECT UPDATE',
                      'r': 'SELECT INSERT UPDATE DELETE TRUNCATE REFERENCES TRIGGER MAINTAIN'}
        expected = {f'{creator}|{obj}|{priv}' for creator in ('hydra_worker', 'hydra_control')
                    for obj, perms in privileges.items() for priv in perms.split()}
        assert set(grants.splitlines()) == expected, (phase, set(grants.splitlines()) ^ expected)
        for creator, peer in [('hydra_control', 'hydra_worker'), ('hydra_worker', 'hydra_control')]:
            assert sql(f'''BEGIN; SET ROLE {creator}; CREATE SCHEMA probe; CREATE TABLE probe.t (id serial);
                           SET ROLE {peer}; INSERT INTO probe.t DEFAULT VALUES RETURNING id; ROLLBACK''', 'managed') == '1'
        print(f'{phase}: lock through creation, release at reconnect, ownership and grants verified')

    # The guarded file must be self-contained: the client-side Nix store
    # path of the shared SQL is not available inside the bootstrap Pod.
    assert Path(shared).read_text() in Path(wrapper).read_text()
    sql('CREATE ROLE hydra_admin LOGIN CREATEDB CREATEROLE')
    # Each reserved name alone must suffice, including the fleet-only logins.
    roles = ROLES + (['hydra_observer', 'hydra_capacity'] if grouped else [])
    for kind, names in [('DATABASE', OWNERS), ('ROLE', roles)]:
        for name in names:
            sql(f'CREATE {kind} {name}')
            occupied(wrapper)
            sql(f'DROP {kind} {name}')

    if not grouped:
        # Fleet-only names must fence the grouped wrapper, not the static one.
        for role in ('hydra_observer', 'hydra_capacity'):
            sql(f'CREATE ROLE {role} LOGIN')
    install(wrapper, ['t', 'initialized'])
    grants('grouped EC2 fresh' if grouped else 'static EC2 fresh')
    occupied(wrapper)
    install(shared, ['t'])
    grants('EKS repeat')

    if grouped:
        sql('CREATE ROLE hydra_receiver LOGIN NOINHERIT')
        for db in OWNERS:
            cmd = [*client, '-1', '-U', 'lab', '-d', db, '-f', receiver]
            if db.startswith('journal_'):
                result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
                assert result.returncode and "no rows returned for \\gset" in result.stderr, result
                assert sql(f"SELECT has_database_privilege('hydra_receiver','{db}','CONNECT')") == 'f'
                continue
            sql('CREATE SCHEMA hydra_resource_reserved; CREATE TABLE hydra_resource_reserved.example (id int); '
                'CREATE SCHEMA hydra_fleet_observer; CREATE VIEW hydra_fleet_observer._private AS SELECT 1', db)
            subprocess.run(cmd, env=env, check=True, timeout=10)
            assert sql("""SELECT has_database_privilege('hydra_receiver', current_database(), 'CONNECT')
                AND has_table_privilege('hydra_receiver','hydra_resource_reserved.example','SELECT')
                AND NOT has_table_privilege('hydra_receiver','hydra_resource_reserved.example','UPDATE')
                AND NOT has_schema_privilege('hydra_receiver','hydra_fleet_observer','USAGE')
                AND NOT has_table_privilege('hydra_receiver','hydra_fleet_observer._private','SELECT')""", db) == 't'


def trial(wrapper, grouped, shared, receiver):
    with TemporaryDirectory() as root:
        env = dict(PATH=os.environ['PATH'], LC_ALL='C', PGDATA=root + '/data', PGHOST=root,
                   PGOPTIONS='-c statement_timeout=5000', **{
                       f'HYDRA_{role}_PASSWORD': 'fixture' for role in ('CONTROL', 'WORKER', 'EVAL_A', 'EVAL_B')})
        for tool in ('initdb', 'pg_ctl', 'psql'):
            if not which(tool):
                sys.exit(f'missing PostgreSQL tool: {tool}')
            version = subprocess.check_output([tool, '--version'], env=env, text=True)
            if not version.startswith(f'{tool} (PostgreSQL) 18.'):
                sys.exit(f'expected PostgreSQL 18, got {version}')
        subprocess.run(['initdb', '--no-sync', '--no-locale', '--encoding=UTF8', '--username=lab',
                        '--auth-host=reject', '--auth-local=trust'], env=env, check=True)
        subprocess.run(['pg_ctl', '-w', '-l', root + '/log', '-o',
                        f'-k {shlex.quote(root)} -c listen_addresses=', 'start'], env=env, check=True)
        try:
            check(env, wrapper, grouped, shared, receiver)
        finally:
            subprocess.run(['pg_ctl', '-w', '-m', 'immediate', 'stop'], env=env, check=True)


def main():
    if len(sys.argv) != 5:
        sys.exit('usage: bootstrap_contract.py STATIC_SQL FLEET_SQL SHARED_SQL RECEIVER_SQL')
    for script in sys.argv[1:]:
        if not Path(script).is_file():
            sys.exit(f'missing SQL input: {script}')
    trial(sys.argv[1], False, *sys.argv[3:])
    trial(sys.argv[2], True, *sys.argv[3:])


if __name__ == '__main__':
    main()
