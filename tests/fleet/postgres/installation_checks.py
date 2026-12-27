import json
import subprocess
import sys

from .fleet import Installation
from .shared_evaluation import check_shared_installation


def check_smoke(install: Installation, smoke: str):
    lab = install.lab
    # Use both actual setup receipts with the packaged operator reader. This
    # is a structural preflight, not proof of a successful realization.
    def preflight(current):
        return subprocess.run([sys.executable, '-B', smoke, 'recovery-inputs'],
                              input=json.dumps(current), text=True, capture_output=True, timeout=10)

    preflight_result = preflight(install.record)
    assert preflight_result.returncode == 0, preflight_result.stderr
    assert json.loads(preflight_result.stdout) == {'a': install.receipt_a, 'b': install.receipt_b}
    for key in ('scope', 'wireHistory', 'rule', 'destination', 'evaluator', 'evaluationPlacement'):
        partial = json.loads(json.dumps(install.record))
        del partial['receipt_b']['managedWarmQueue'][key]
        preflight_result = preflight(partial)
        assert preflight_result.returncode and not preflight_result.stdout
        assert 'AssertionError' in preflight_result.stderr, preflight_result.stderr
    print('Recovery preflight: both genuine setup receipts, six partial second-lane controls', flush=True)

    # Exercise the actual setup pair and the Nix safety fingerprint. Only
    # the local EKS file envelope, deployment and worker UIDs are fixtures.
    import hashlib
    state = lab.work / 'smoke-state'
    state.mkdir()
    settings = dict(cluster='fixture', endpoint='https://example.invalid', region='us-east-2',
                    writer='127.0.0.1', cache_bucket='test')
    saved = lab.nix_cfg('installation', dict(install.desired, live=install.initial_state, boot=install.boot,
                                         bindings=settings | dict(cacheKey='fixture-public')))
    body = json.dumps(saved | dict(version=2)).encode() + b'\n'
    intent = 'd' * 64
    done = hashlib.sha256(body).hexdigest() + ':' + intent + ':' + 'e' * 64
    pins = {'worker-a': 'uid-a', 'worker-b': 'uid-b'}
    (state / 'fleet-receipts.json').write_bytes(body)
    (state / 'fleet-roster.started').write_text(intent + '\n')
    (state / 'fleet-roster.complete').write_text(done + '\n')
    (state / 'worker-deployments.json').write_text(json.dumps(pins))

    def submission():
        return subprocess.run([sys.executable, '-B', smoke, 'submission-inputs',
                               str(state), 'fixture-public'], input=json.dumps(settings),
                              text=True, capture_output=True, timeout=10)

    result = submission()
    assert result.returncode == 0, result.stderr
    fingerprint = lab.nix_cfg('installationFingerprint', dict(receiptA=install.receipt_a, receiptB=install.receipt_b,
                                                             authorities=install.authorities))
    assert json.loads(result.stdout) == dict(a=install.receipt_a, b=install.receipt_b, pins=pins, fingerprint=fingerprint)
    (state / 'fleet-receipts.json').write_bytes(body[:-1])
    result = submission()
    assert result.returncode and 'mismatched roster witnesses' in result.stderr and not result.stdout
    print('Submission preflight: both genuine receipts, refused changed file with identical JSON', flush=True)


def check_paired_installation(install: Installation, old_saved):
    lab = install.lab
    assert lab.nix_cfg("installation", dict(install.desired, saved=install.legacy, adoptLegacy=True, live=install.initial_state)) == install.record
    # Upgrading the demo image may not rewrite the old report profile. Only
    # this exact transition is supported; the reverse, a mixed pair and a
    # simultaneous source change must still fail closed.
    def profile(extra):
        args = ["--impure", "--workers", "1", "--force-recurse", "--eval-store", "daemon", *extra]
        return {lane: src | {"evaluationArgs": args} for lane, src in install.sources.items()}

    prior = profile([])
    current = profile(["--max-memory-size", "0"])
    def install_profiles(profiles, **options):
        return lab.nix_cfg("installation", dict(install.desired, live=install.initial_state) | {"sources": profiles} | options)

    bootstrap = {'saved': old_saved | {'sources': prior}, 'adoptLegacy': True} if lab.options.reverse == 'legacy' else {'boot': install.boot}
    old_record = install_profiles(prior, **bootstrap)
    assert old_record["sources"] == prior
    assert install_profiles(current, saved=old_record) == old_record
    assert install_profiles(current, saved=install.legacy | {"sources": prior}, adoptLegacy=True) == old_record
    fresh = install_profiles(current, **({'saved': old_saved | {'sources': current}, 'adoptLegacy': True}
                                         if lab.options.reverse == 'legacy' else {'boot': install.boot}))
    assert fresh["sources"] == current
    install.refuse("Unsupported or changed installation", saved=fresh, sources=prior)
    for changed in [dict(current, b=prior["b"]), dict(current, a=current["b"]), profile(["--max-memory-size", "8"])]:
        install.refuse("Unsupported or changed installation", saved=old_record, sources=changed)


def check_installation(install: Installation, expected_cpu: int, old_saved):
    lab = install.lab
    if 'smoke' in lab.paths:
        check_smoke(install, lab.paths['smoke'])
    assert [r['managedWarmQueue']['evaluator']['resourceLimits'][0]['maximum']
            for r in (install.receipt_a, install.receipt_b)] == [8 if lab.options.budget is not None else 4, expected_cpu]
    if lab.options.shared:
        check_shared_installation(install)
    else:
        check_paired_installation(install, old_saved)
    for incompatible in [install.legacy, install.record | {"version": 2}, install.record | {"safety_fingerprint": "modified"}]:
        install.refuse("Unsupported or changed installation", saved=incompatible)
    install.refuse("Unsupported or changed installation", sources=dict(a=install.sources["b"], b=install.sources["a"]))
    install.refuse("Unsupported or changed installation", bindings={"bucket": "another"})
    install.refuse("Live fleet", saved=install.record | {"authorities": install.authorities[::-1]})
    # Same saved receipts and matching fingerprint, but another live database
    # or admission policy. Each observation must be independently necessary.
    import copy
    assert install.initial_state["managed"]["scalerElection"] is True
    # Reject both a single wrong binding and a consistently foreign pair.
    # Change only the observation, never the live database or the renderer.
    foreign = copy.deepcopy(install.initial_state)
    for name in 'ab':
        for side in ('source', 'managed'):
            altered = copy.deepcopy(install.initial_state)
            for observation in (altered, foreign):
                policy = observation['lanes'][name]['ledger']['policy'][1]
                registration = policy[0] if side == 'source' else policy[1][0][0]
                assert registration['stream'] == 'registration-v2'
                registration['stream'] = 'registration-v1'
            install.refuse('Desired configuration', live=altered)
    install.refuse('Desired configuration', live=foreign)
    if not lab.options.shared:
        install.refuse('Desired configuration', live=foreign, saved=install.legacy, adoptLegacy=True)
    assert lab.observe() == install.initial_state
    # Neither a receipt nor a live ledger alone may select a different limit.
    other = 4 if expected_cpu != 4 else 1
    altered = copy.deepcopy(install.initial_state)
    altered['lanes']['b']['ledger']['binding'][1][0]['maximum'] = other
    install.refuse('Desired configuration', live=altered)
    altered = copy.deepcopy(install.record)
    altered['receipt_b']['managedWarmQueue']['evaluator']['resourceLimits'][0]['maximum'] = other
    install.refuse('Desired configuration', saved=altered)
    altered = copy.deepcopy(install.initial_state)
    altered["managed"]["scalerElection"] = False
    install.refuse("Live fleet", live=altered)
    # Omitting false fields is normal for a fixed fleet; removing a true
    # field in an elastic installation is not a compatibility shortcut.
    hosts = lab.options.budget is not None and lab.options.budget['hosts']
    flags = ['scalerElection'] if hosts else ['reserveWhileCold', 'scalerElection']
    for flag in flags:
        altered = copy.deepcopy(install.record)
        del altered["receipt_b"][flag]
        install.refuse("Desired configuration", saved=altered)
    for path, reason in [
        ("managed.scope", "Live fleet"), ("managed.workers", "Live fleet"),
        ("lanes.a.journal.authority", "Live fleet"),
        ("lanes.b.ledger.policy", "Desired configuration"),
        ("lanes.a.source.ledgerHistory", "Desired configuration"),
        ("lanes.b.ledger.lineage", "Desired configuration"),
        ("lanes.b.source.allocation", "Desired configuration"),
    ]:
        altered = copy.deepcopy(install.initial_state)
        target = altered
        *prefix, key = path.split(".")
        for name in prefix:
            target = target[name]
        target[key] = "foreign"
        install.refuse(reason, live=altered)
    # The legacy fingerprint covers only lane A's shared destination.
    altered = copy.deepcopy(install.record)
    altered["receipt_b"]["managedWarmQueue"]["destination"]["ledgerHistory"] = "0" * 32
    install.refuse("Desired configuration", saved=altered)
