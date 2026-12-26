# Both deployments must retain the same raw report through evaluator loss.
import json
import shlex

from artifacts import _WINNERS
from settlement import exact_builds, exact_evaluations, read_evidence


def rescue_source(orig_a):
    return "\n".join([
        "let",
        f"  orig = import {orig_a};",
        "in {",
        "  ci = {",
        "    a_prefix = derivation {",
        '      name = "hydra-fleet-a-prefix";',
        '      system = "x86_64-linux";',
        '      builder = "/bin/sh";',
        '      args = [ "-c" "true" ];',
        "    };",
        "    b_hold =",
        '      if builtins.pathExists "/tmp/slow-eval-a" then',
        "        let",
        # Keep an observation window between reports, without retaining a
        # long chain of intermediate values if this Iets process resumes.
        '          block = builtins.concatStringsSep "" (builtins.genList (_: "0123456789abcdef") 65536);',
        '          step = _: _: builtins.hashString "sha256" block;',
        "        in",
        "        builtins.seq (builtins.foldl' step null (builtins.genList (i: i) 40960)) { }",
        "      else",
        "        { };",
        "    inherit (orig.ci) job;",
        "  };",
        "}",
    ])


def initial_reports(infra, lane, *, patroni=False):
    query = ("SELECT invocation,number,encode(report,'hex') FROM hydra_evaluation_journal.reports "
             "WHERE ordinal=0 ORDER BY invocation,number")
    command = f"psql -XAt -d journal_{lane} -c {shlex.quote(query)}"
    rows = infra.succeed(f"PGHOST=/var/lib/patroni PGUSER=postgres {command}" if patroni
                         else f"su - postgres -c {shlex.quote(command)}")
    return set(rows.splitlines())


def compare_reports(infra, before, last, *, patroni=False):
    reports = {}
    for lane in ("a", "b"):
        added = initial_reports(infra, lane, patroni=patroni) - before[lane]
        if not added and not last:
            return False
        assert len(added) == 1, (lane, added)
        reports[lane] = bytes.fromhex(added.pop().split("|")[2])
    assert reports["a"] == reports["b"], reports
    prefix = json.loads(reports["a"])
    assert prefix["attrPath"] == ["ci", "a_prefix"] and "stats" not in prefix, prefix
    return True


def settled_fleet(node, requests, rescued, *, recoveries, patroni=False, reassigned=None, prefixes=None, physical=None,
                  unused=None, joined=None, before_recovery=()):
    """Inspect all histories directly, without the serving process's read model."""
    def read_rows(db, sql):
        command = f'psql -XqAtw -v ON_ERROR_STOP=1 -d {db} -c {shlex.quote(sql)}'
        return node.succeed(f'PGHOST=/var/lib/patroni PGUSER=postgres {command}' if patroni
                            else 'su - postgres -c ' + shlex.quote(command))

    expected = {run.run_id: (run.lane, run.trigger_id) for run in requests}
    assert len(expected) == len(requests)
    evidence = read_evidence(read_rows)
    selected, _ = exact_evaluations(evidence, expected, rescued, prefixes=prefixes)
    exact_builds(evidence, selected, reassigned=reassigned, physical=physical, unused=unused, joined=joined)
    winners = [json.loads(line) for line in read_rows('managed', _WINNERS).splitlines()]
    recoveries.check(winners, evidence, expected, selected, {run.run_id: run.output for run in requests},
                     pending=before_recovery)
    for run in requests:
        if record := recoveries.recovered_run(run, physical):
            print('Recovered build:', json.dumps(record, separators=(',', ':')), flush=True)
    print(f'Exact registrations, reports, deliveries, winning builds and execution retirement: {len(expected)} runs; '
          f'{len(recoveries.confirmations)} matching recovered NARs and closure digests')
    return evidence
