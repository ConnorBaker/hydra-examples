"""Run an incident and a delayed reply in different Hydra processes on one database."""
import os
import subprocess
import sys
from pathlib import Path


def portion(src, start, end):
    assert src.count(start) == src.count(end) == 1 and src.index(start) < src.index(end)
    return src[src.index(start):src.index(end)]


def record(src):
    # Persist only the identity the next controller would get from its config.
    return src[:src.index('        let actor22 ←')] + '''
        IO.FS.writeFile _dir (String.intercalate "\\n" [fleet.history, fleet.wireHistory, fleet.scope])
''' + src[src.index('        let _ := dPin'):]


def reopen(src, busy, upgrade, historical):
    # Retain the actual election, worker endpoint, registration and inspection
    # from replay.lean.inc. Never run the fresh recovery/retry before the cut.
    return (src[:src.index('  let wireHistory :=')] + '''
  let [history, wireHistory, scope] := (← IO.FS.readFile _dir).splitOn "\\n"
    | throw (IO.userError "invalid original fleet identity")
''' + portion(src, '  let limits :', '  let fleet ←') + '''
  let fleet : WarmPool.Postgres.Config := ⟨history, wireHistory, "warm", limits, scope, claimants⟩
''' + portion(src, '  let actor19 ←', '        let desc22a ←')
            + portion(src, '        let recover :=', '        let first ← recover')
            + portion(src, '        let actor22 ←', '          let prior ← replacement false')
            + f'''          let busy := {str(busy).lower()}
          let upgrade := {str(upgrade).lower()}
          let historical := {str(historical).lower()}
''' + Path(__file__).with_suffix('.lean.inc').read_text()
            + src[src.index('  finally\n    Hydra.Sql.Postgres.closePool'):])


def check(work, psql, current, previous, *, expect_migration=False):
    """6ba reproduces the unsafe 04b upgrade; newer candidates must migrate both incidents."""
    blockers = 0
    completed = set()
    assert work.parent == Path(os.environ['PGHOST'])
    for label, start in [('restart', current), ('upgrade', previous)]:
        upgrade = label == 'upgrade'
        historical = upgrade and not expect_migration
        for busy in (False, True):
            db = label + ('_busy' if busy else '_idle')
            subprocess.run(['createdb', db], check=True, timeout=20)
            services = work / (db + '.conf')
            services.write_text(f'[hg_managed]\nhost={work.parent}\nport=5432\ndbname={db}\nuser=lab\n')
            pins = work / (db + '.fleet')
            for stage, (tools, src) in [('record', start), ('reopen', current)]:
                fixture = work / (db + '-' + stage + '.lean')
                fixture.write_text(record(src) if stage == 'record' else reopen(src, busy, upgrade, historical))
                result = subprocess.run([tools / 'hydra-lean', '-DwarningAsError=true', '--run', fixture,
                                         psql, services, pins], cwd=work, capture_output=True, check=False,
                                        text=True, timeout=90)
                print(db, stage, result.stdout.strip(), flush=True)
                print(result.stderr, end='', file=sys.stderr, flush=True)
                assert result.returncode == 0, result.stderr[:800]
                blockers += (result.stdout + result.stderr).count('BLOCKER')
                if stage == 'record':
                    assert 'incident 1 retired=2' in result.stdout and 'BLOCKER' not in result.stdout
                else:
                    assert f'replacement gate retained={str(not historical).lower()}' in result.stdout
                    assert ('BLOCKER' in result.stdout) == historical
                    if not historical:
                        assert f'Incident: migrated={str(upgrade).lower()}, reconciled=301,302' in result.stdout
                    if busy:
                        after = 'false:retired-unused' if historical else 'true:no-launch'
                        assert f'Later grant: before=true:no-launch, after={after}' in result.stdout
            completed.add(db)
    assert completed == {'restart_busy', 'restart_idle', 'upgrade_busy', 'upgrade_idle'}
    return blockers
