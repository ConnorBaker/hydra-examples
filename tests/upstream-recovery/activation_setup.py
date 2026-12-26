"""Standalone H16 attach and expansion comparison on disposable PostgreSQL 18."""
import argparse
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

# -I excludes the script directory. Trust only the checked-in sibling helpers.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import diagnose
import partial
from redirect import Targets

sys.path.pop(0)

FLAG = 'workerActivationBarrier'
ACTIVATIONS = 'hydra_resource_reserved.warm_worker_activations'
WORKERS = 'hydra_resource_reserved.warm_workers'


def databases(work, prefix):
    assert work == Path(os.environ['PGHOST'])
    names = ['sr_src_a', 'sr_led_a', 'sr_src_b', 'sr_led_b', 'sr_man']
    if not prefix:  # Only the upstream fixture uses the partial-install databases.
        names += ['sr_part_src', 'sr_part_led', 'sr_part_man']
    dbs = {name: prefix + name for name in names}
    with (work / 'services').open('w') as services:
        for name, db in dbs.items():
            subprocess.run(['createdb', db], check=True, timeout=20)
            services.write(f'[{name}]\nhost={work}\nport=5432\ndbname={db}\nuser=lab\n')
    return dbs


def expansion(work, invoke, sql, dbs, receipts, enabled):
    managed = dbs['sr_man']
    workers = f'SELECT claimant FROM {WORKERS} ORDER BY claimant'
    activations = ('SELECT claimant, activated, opening_seq, activation_token IS NULL '
                   f'FROM {ACTIVATIONS} ORDER BY claimant')
    assert sql(managed, workers) == '19'
    if enabled:
        assert sql(managed, activations) == '19|f|0|t'
    partial.expand(work, invoke, sql, dbs, receipts)
    assert sql(managed, workers) == '19\n20'
    if enabled:
        rows = sql(managed, activations)
        if rows == '19|f|0|t':
            print('H16 BLOCKER expansion: barrier=True warm_workers=19,20 but warm_worker_activations=19', flush=True)
            return True
        assert rows == '19|f|0|t\n20|f|0|t', rows
    else:
        assert sql(managed, f"SELECT to_regclass('{ACTIVATIONS}') IS NULL") == 't'
    print(f'H16 control expansion: barrier={enabled} workers=19,20', flush=True)
    return False


def exercise(work, setup, psql, enabled, case):
    dbs = databases(work, f'{case}_{int(enabled)}_')
    targets = Targets(psql, work / 'services', oid_pins=True)
    sql = targets.sql
    src, led, man = affected = (dbs['sr_src_b'], dbs['sr_led_b'], dbs['sr_man'])
    label = f'barrier={enabled} attach={case}'

    def identities():
        return [targets.route(service, dbs[service]) for service in ('sr_src_b', 'sr_led_b', 'sr_man')]

    routes_before = identities()

    def invoke(config, *options):
        content, routes = config.read_bytes(), targets.services.read_bytes()
        result = subprocess.run([setup, psql, *options, config], check=False, capture_output=True, timeout=30)
        assert config.read_bytes() == content and targets.services.read_bytes() == routes
        assert identities() == routes_before
        return result

    def counts():
        # Count all intents (B source, B ledger, managed) and managed receipts.
        def intents(db):
            if sql(db, f"SELECT to_regclass('{partial.INTENT}') IS NULL") == 't':
                return 0
            return int(sql(db, f'SELECT count(*) FROM {partial.INTENT}'))
        return tuple(map(intents, affected)), int(sql(man, f'SELECT count(*) FROM {partial.RECEIPTS}'))

    def receipt(lane, data, result):
        assert result.returncode == 0 and result.stdout, (label, lane, result.stderr[:240])
        planned = targets.pins(lane, dbs)
        saved = partial.verify_receipt(targets, dbs, lane, data, planned, result.stdout)
        assert saved.get(FLAG, False) is enabled
        return saved

    a = json.loads((work / 'templates' / 'setup-a.json').read_text())
    a[FLAG] = enabled
    first = work / 'a.json'
    first.write_text(json.dumps(a))
    original = invoke(first)
    installed = receipt('a', a, original)
    assert sql(man, f"SELECT to_regclass('{ACTIVATIONS}') IS NOT NULL") == ('t' if enabled else 'f')
    assert counts() == ((0, 0, 1), 1)

    # Rebind B to this fresh A, not to the template fixture's history.
    b = json.loads((work / 'templates' / 'attach-b.json').read_text())
    queue = installed['managedWarmQueue']
    pins = queue | queue['destination']
    b['existingManaged'] = {key: pins[key] for key in b['existingManaged']}
    assert FLAG not in b
    if case != 'omitted':
        b[FLAG] = enabled
    attach = work / 'b.json'
    attach.write_text(json.dumps(b))

    if case == 'mismatch':
        wrong = work / 'wrong.json'
        incompatible = b | {FLAG: not enabled}
        wrong.write_text(json.dumps(incompatible))
        before = targets.snapshot(affected)
        partial.refused(invoke(wrong, '--attach-group'), 'workerActivationBarrier mismatch on existing managed fleet')
        after = targets.snapshot(affected)
        if after != before:
            # Prove late refusal, not just a different dump or a failed command.
            assert all(after[db] != before[db] for db in affected)
            assert counts() == ((1, 1, 2), 1)
            targets.pins('b', dbs)
            for db in affected:
                raw = sql(db, f"SELECT convert_from(intent_json,'UTF8') FROM {partial.INTENT} "
                              "WHERE kind='attach-group'")
                assert json.loads(raw) == {'kind': 'attach-group', 'intent': incompatible}
            assert sql(src, "SELECT to_regclass('hydra_jobset_run_registry.runs') IS NOT NULL") == 't'
            assert sql(led, f'SELECT count(*) FROM {partial.POLICY}') == '1'
            partial.refused(invoke(wrong, '--recover-attach-receipt'),
                            'no installation receipt recorded for attach-group intent')
            partial.refused(invoke(attach, '--attach-group'),
                            'expected two fresh evaluator databases and one existing managed fleet database')
            assert targets.snapshot(affected) == after
            partial.refused(invoke(attach, '--continue-attach-group'),
                            'foreign or conflicting precommitted installation intent for attach-group')
            replay = invoke(first, '--recover-receipt')
            assert replay.returncode == 0 and replay.stdout == original.stdout
            assert targets.snapshot(affected) == after and counts() == ((1, 1, 2), 1)
            print('H16 BLOCKER', label, f'flag={not enabled} refused after all three dumps changed;'
                  ' intents (0,0,1) -> (1,1,2), receipts 1 -> 1 (A replay exact);'
                  ' corrected retry needs fresh databases, continuation conflicts', flush=True)
            return True
        assert counts() == ((0, 0, 1), 1)
        partial.refused(invoke(wrong, '--recover-attach-receipt'),
                        'no installation receipt recorded for attach-group intent')
        replay = invoke(first, '--recover-receipt')
        assert replay.returncode == 0 and replay.stdout == original.stdout
        assert targets.snapshot(affected) == before and counts() == ((0, 0, 1), 1)
        print('H16 control', label, 'refused without dump changes; A replay exact; retrying correct flag', flush=True)

    result = invoke(attach, '--attach-group')
    attached = receipt('b', b, result)
    assert counts() == ((1, 1, 2), 2)
    committed = targets.snapshot(affected)
    if case == 'mismatch':
        # A B receipt now exists. Looking it up by kind instead of intent must still fail.
        partial.refused(invoke(wrong, '--recover-attach-receipt'),
                        'no installation receipt recorded for attach-group intent')
        assert targets.snapshot(affected) == committed and counts() == ((1, 1, 2), 2)
        print('H16 control', label, 'incompatible intent still refused after B commit', flush=True)
    # Treat stdout as lost. Neither recovery nor continuation may write again.
    for action in ('--recover-attach-receipt', '--continue-attach-group'):
        replay = invoke(attach, action)
        assert replay.returncode == 0 and replay.stdout == result.stdout, (label, action)
        assert targets.snapshot(affected) == committed and counts() == ((1, 1, 2), 2)
    print('H16 control', label, 'one B receipt; recovery and continuation byte-identical, dumps unchanged', flush=True)
    if case == 'matching':
        return expansion(work, invoke, sql, dbs, [installed, attached], enabled)
    return False


def candidate(description):
    """Both H16 probes default to the original fixture; only reviewed objects are eligible."""
    revisions = (diagnose.ACTIVATION, diagnose.STAGED)
    choices = {key: rev for rev in revisions for key in (rev[:9], rev)}
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('repo', type=Path, help='local Hydra Git checkout containing the activation candidate')
    parser.add_argument('--revision', choices=choices, default=diagnose.ACTIVATION, metavar='SHA',
                        help='full SHA or exact alias: ' + ', '.join(rev[:9] for rev in revisions))
    args = parser.parse_args()
    if not __debug__:
        parser.error('Do not disable assertions')
    return args.repo.resolve(), choices[args.revision]


def main():
    repo, revision = candidate(__doc__)
    tools = diagnose.library(repo, revision)
    setup = tools / 'hydra-managed-warm-setup-postgres'
    print(f'H16 candidate {revision}, tools {tools}', flush=True)
    with diagnose.cluster() as (work, psql):
        databases(work, '')
        fixture = work / 'templates.lean'
        fixture.write_text(diagnose.program(repo, 'h13', revision))
        marker = 'SetupReceiptRecovery: partial DB refusal and exact setup/attach receipt recovery verified'
        args = [tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture,
                setup, psql, work / 'services', work / 'templates']
        fixture_blockers = diagnose.lean(args, cwd=work, evidence=[marker])
        assert fixture_blockers == 0
        blockers = 0
        for case in ('matching', 'omitted', 'mismatch'):
            for enabled in (False, True):
                blockers += exercise(work, setup, psql, enabled, case)
    print(f'H16 setup comparison: {blockers} blockers', flush=True)
    return int(blockers != 0)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        # Distinguish a broken fixture or unexpected result from a proven blocker.
        traceback.print_exc()
        raise SystemExit(2) from exc
