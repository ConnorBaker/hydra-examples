"""Check what happens if service names are unchanged but database targets change."""
import hashlib
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path


class Targets:
    """Observe the private cluster both directly and through the fixture's services."""

    def __init__(self, psql, services, *, oid_pins=False):
        self.oid_pins = oid_pins
        self.psql = psql
        self.services = services

    def sql(self, db, text):
        return subprocess.check_output([self.psql, '-XAtq', '-v', 'ON_ERROR_STOP=1', '-d', db, '-c', text],
                                       env=os.environ | {'PGSERVICEFILE': str(self.services)},
                                       text=True, timeout=15).strip()

    def route(self, service, expected):
        # Resolve the *same service*, independently of the setup process. A
        # changed text file alone does not establish that a redirect took.
        db, system, oid = self.sql('service=' + service, """
            SELECT current_database(), (SELECT system_identifier FROM pg_control_system()), oid
            FROM pg_database WHERE datname = current_database()
        """).split('|')
        assert db == expected and system.isdigit() and oid.isdigit(), (db, expected)
        return {'db': db, 'sysId': system}, int(oid)

    @contextmanager
    def redirect(self, service, source, target):
        original = self.services.read_text()
        assert original.count(f'dbname={source}\n') == 1
        try:
            self.services.write_text(original.replace(f'dbname={source}\n', f'dbname={target}\n'))
            yield self.route(service, target)
        finally:
            self.services.write_text(original)

    def pins(self, lane, dbs):
        kind = 'setup' if lane == 'a' else 'attach-group'
        planned = json.loads(self.sql(dbs['sr_man'], f"""
            SELECT planned_pins FROM hydra_installation_intent.precommitted WHERE kind = '{kind}'
        """))
        for key in ('src', 'led', 'man'):
            service = 'sr_man' if key == 'man' else f'sr_{key}_{lane}'
            actual, oid = self.route(service, dbs[service])
            assert planned[key + 'Identity'] == actual, (planned, actual)
            if self.oid_pins:
                value = planned[key + 'Oid']
                assert type(value) is int and value == oid, (key, value, oid)
        return planned

    @staticmethod
    def snapshot(dbs):
        # Stabilize pg_dump 18's random psql guard on these locally generated fixtures.
        def digest(db):
            dump = subprocess.check_output(['pg_dump', '--no-owner', '--restrict-key=hydraReview', db], timeout=20)
            return hashlib.sha256(dump).digest()
        return {db: digest(db) for db in dbs}


def check(work, setup, psql, dbs, *, pinned=False, oid_pins=False):
    assert work.parent == Path(os.environ['PGHOST']) and len(dbs) == 8
    services = work / 'services'
    original = services.read_text()
    targets = Targets(psql, services, oid_pins=oid_pins)
    copies = {}
    before = targets.snapshot(dbs)
    for lane, name, action in [('a', 'setup-a.json', '--recover-receipt'),
                               ('b', 'attach-b.json', '--recover-attach-receipt')]:
        path = work / 'work' / name
        config = path.read_bytes()

        def recover(action=action, path=path):
            return subprocess.run([setup, psql, action, path], check=False, capture_output=True, timeout=15)

        receipt = recover()
        assert receipt.returncode == 0 and receipt.stdout.strip(), receipt.stderr[:160]
        other = 'b' if lane == 'a' else 'a'
        kind = 'setup' if lane == 'a' else 'attach-group'
        if pinned:
            targets.pins(lane, {db: db for db in dbs})
        for source, target, reason in [
            (f'sr_src_{lane}', f'sr_src_{other}', 'PostgreSQL query failed (SQLSTATE P0001): Jobset registry invocation assignment differs'),
            (f'sr_led_{lane}', f'sr_led_{other}', 'missing held page'),
            (f'sr_src_{lane}', 'sr_part_src', 'source database "sr_part_src" is missing Hydra schemas'),
            (f'sr_led_{lane}', 'sr_part_led', 'ledger database "sr_part_led" is missing Hydra schemas'),
            (f'sr_src_{lane}', f'sr_led_{lane}', 'source, ledger, and managed must refer to three distinct databases'),
            ('sr_man', 'sr_part_man', f'installation receipt table missing for {kind} recovery'),
        ]:
            changed = original.replace('dbname=' + source + '\n', 'dbname=' + target + '\n')
            assert changed != original
            services.write_text(changed)
            try:
                if pinned:
                    targets.route(source, target)
                result = recover()
                error = result.stderr.decode().strip()
                print(lane, source, '=>', target, 'exit', result.returncode, 'bytes', len(result.stdout), error[:165])
                assert result.returncode == 1 and not result.stdout
                assert error == 'uncaught exception: ' + reason, error
                assert path.read_bytes() == config
            finally:
                services.write_text(original)
            restored = recover()
            assert restored.returncode == 0 and receipt.stdout == restored.stdout
        assert targets.snapshot(dbs) == before
        if not pinned:
            continue

        # Distinguish a foreign history (above) from a new database with
        # the *same* history. Do not edit or synthesize any Hydra rows.
        for source in (f'sr_src_{lane}', f'sr_led_{lane}', 'sr_man'):
            target = source + '_copy'
            if target not in copies:
                subprocess.run(['createdb', '--template', source, target], check=True, timeout=20)
                copies.update(targets.snapshot([target]))
            expected, old_oid = targets.route(source, source)
            with targets.redirect(source, source, target) as (actual, new_oid):
                assert actual['sysId'] == expected['sysId'] and old_oid != new_oid
                result = recover()
                assert result.returncode == 0 and result.stdout == receipt.stdout, result.stderr[:300]
                assert path.read_bytes() == config
            restored = recover()
            assert restored.returncode == 0 and receipt.stdout == restored.stdout
            print('H13 OBSERVATION', lane, source, '=>', target,
                  'committed receipt replayed on a same-history copy with different name and OID')
        assert targets.snapshot([*dbs, *copies]) == before | copies
    print('Verified 12 service redirects; byte-identical receipt replay and eight unchanged database dumps')
    if pinned:
        print('H13 six same-history redirects replayed exact receipts; five unchanged copies')
