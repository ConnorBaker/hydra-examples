import json
import subprocess

from .fleet import Fleet, Installation
from .installation_checks import check_installation
from .runtime import Lab, free_port, run


def prepare_sources(lab: Lab):
    sources: dict[str, dict] = {}
    label = 'placeholder'
    if lab.options.handover:
        label = 'old' if lab.options.old_stream else 'new'
    for lane in ("a", "b"):
        src = lab.work / f"{lane}.nix"
        src.write_text(f'{label}-{lane}\n')
        (lab.work / f"{lane}.nix.release").write_text("go\n")
        sources[lane] = {"source": str(src)}
    if lab.options.parallel_journal is not None:
        for source in sources.values():
            source['evaluationArgs'] = ['--impure', '--workers', '2', '--force-recurse', '--no-instantiate', '--deterministic-reports']
    return sources


def provision_journals(lab: Lab):
    lab.observe("fresh")
    # 1. Provision BOTH PostgreSQL evaluator journals (journal_a, journal_b) via config.nix!
    sources = prepare_sources(lab)
    eval_ports = [free_port(), free_port()]
    eval_cfg_paths = []
    authorities = []
    for svc_name in ("journal_a", "journal_b"):
        cfg = lab.nix_cfg("evaluatorConfig", {
            "journalService": svc_name, "sources": sources,
            "serviceFile": lab.service_file, "psql": lab.psql, "iets": lab.paths['producer'],
        })
        cfg_path = lab.work / f"{svc_name}.json"
        cfg_path.write_text(json.dumps(cfg))
        auth = run([lab.paths['evaluator'], "--provision-journal", str(cfg_path)], env=lab.evaluator_env).strip()
        assert auth.startswith("hydra-journal-v1:"), auth
        cfg = lab.nix_cfg("evaluatorConfig", {
            "journalService": svc_name, "sources": sources,
            "serviceFile": lab.service_file, "psql": lab.psql, "iets": lab.paths['producer'], "authority": auth,
        })
        cfg_path.write_text(json.dumps(cfg))
        authorities.append(auth)
        eval_cfg_paths.append(cfg_path)
        early = lab.observe("journal-" + svc_name[-1])
        assert early["lanes"][svc_name[-1]]["journal"] == {
            "authority": auth, "epoch": 0, "target": [svc_name, lab.service_file]}
    lab.observe("journal-a", ok=False)
    assert authorities[0] != authorities[1]
    return sources, eval_ports, eval_cfg_paths, authorities


def setup_group(lab: Lab, authorities, routes, expected_cpu):
    # 2. Provision demo/a and --attach-group demo/b using config.nix's setupAConfig + setupBConfig!
    setup_a = lab.work / "setup-a.json"
    setup_a.write_text(json.dumps(lab.nix_cfg("setupAConfig", {
        "authorityA": authorities[0], "serviceFile": lab.service_file, "routes": routes,
    })))
    receipt_a = json.loads(run([lab.paths['setup'], str(setup_a)]))
    first_live = lab.observe("setup-a")
    lab.observe("journal-b", ok=False)
    receipt_a_path = lab.work / "receipt-a.json"
    receipt_a_path.write_text(json.dumps(receipt_a | {"trustDirectSuccess": True}))

    setup_b = lab.work / "setup-b.json"
    setup_b.write_text(json.dumps(lab.nix_cfg("setupBConfig", {
        "authorityB": authorities[1], "receiptA": receipt_a, "serviceFile": lab.service_file, "routes": routes,
    })))
    if lab.options.reverse in ('headroom', 'repeat'):
        assert json.loads(setup_b.read_text())['evaluationResourceLimits'] == [{'name': 'cpu', 'maximum': expected_cpu}]
        print('Fresh attached B evaluation limit:', expected_cpu, flush=True)
    if lab.options.reverse == 'legacy':
        old_attach = json.loads(setup_b.read_text())
        assert old_attach.pop('evaluationResourceLimits') == [{'name': 'cpu', 'maximum': 4}]
        setup_b.write_text(json.dumps(old_attach))
    receipt_b = json.loads(run([lab.paths['setup'], "--attach-group", str(setup_b)]))
    receipt_b_path = lab.work / "receipt-b.json"
    receipt_b_path.write_text(json.dumps(receipt_b | {"trustDirectSuccess": True}))
    return receipt_a, receipt_b, first_live


def provision(lab: Lab) -> Installation:
    sources, eval_ports, eval_cfg_paths, authorities = provision_journals(lab)
    expected_cpu = {'legacy': 1, 'headroom': 5}.get(lab.options.reverse, 8 if lab.options.budget is not None else 4)
    routes = {'evaluators': {slot: {'host': 'localhost', 'port': port}
                             for slot, port in zip('ab', eval_ports, strict=True)}}
    receipt_a, receipt_b, first_live = setup_group(lab, authorities, routes, expected_cpu)
    old_saved = None
    lab.observe("fresh", ok=False)
    boot = {"receipt_a": receipt_a, "receipt_b": receipt_b, "authorities": authorities}
    desired = dict(serviceFile=lab.service_file, routes=routes, sources=sources, bindings={"bucket": "fixture"})
    initial_state = lab.observe()
    assert initial_state == lab.observe("setup-b")
    assert first_live["managed"] == initial_state["managed"]
    assert first_live["lanes"]["a"] == initial_state["lanes"]["a"]
    assert first_live["lanes"]["b"] == {"journal": initial_state["lanes"]["b"]["journal"]}
    lab.observe("setup-a", ok=False)
    if lab.options.reverse == 'legacy':
        try:
            lab.nix_cfg('installation', dict(desired, live=initial_state, boot=boot))
        except RuntimeError as e:
            assert 'Desired configuration' in str(e), e
        else:
            raise AssertionError('unexpectedly accepted fresh one-unit B ledger')
        fingerprint = lab.nix_cfg('installationFingerprint', dict(receiptA=receipt_a, receiptB=receipt_b))
        old_saved = boot | {'sources': sources, 'safety_fingerprint': fingerprint}
        record = lab.nix_cfg('installation', dict(desired, live=initial_state, saved=old_saved, adoptLegacy=True))
        assert record == lab.nix_cfg('installation', dict(desired, live=initial_state, saved=record))
    else:
        record = lab.nix_cfg("installation", dict(desired, live=initial_state, boot=boot))
    assert record['version'] == 1
    install = Installation(lab=lab, sources=sources, eval_ports=eval_ports, eval_cfg_paths=eval_cfg_paths,
                           authorities=authorities, receipt_a=receipt_a, receipt_b=receipt_b, desired=desired,
                           initial_state=initial_state, record=record)
    check_installation(install, expected_cpu, old_saved)
    return install


def fleet_args(install: Installation, highs_port, receipt_a, receipt_b):
    lab = install.lab
    options = lab.options
    routes = install.desired['routes'] | {'planner': {'host': 'localhost', 'port': highs_port}}
    if not options.load and not options.expansion and options.profile is None:
        routes['workers'] = {name: {'host': 'localhost', 'port': free_port()} for name in ('worker-a', 'worker-b')}
    args = dict(receiptA=receipt_a, receiptB=receipt_b, sources=install.sources, routes=routes,
                serviceFile=lab.service_file, psql=lab.psql, iets=lab.paths['producer'], readinessBudgetMs=500)
    if options.shared:
        args['authorities'] = install.authorities
    return args


def configure(install: Installation) -> Fleet:
    lab = install.lab
    options = lab.options
    highs_port, gw_port = free_port(), free_port()
    args = fleet_args(install, highs_port, install.receipt_a, install.receipt_b)
    configs = lab.nix_cfg('fleetConfigs', args)
    reconciler_bin = lab.paths['reconciler']
    polling_field = 'managedSuccessorPolling' if lab.options.old_stream else 'managedSuccessorPolicy'
    for lane in 'ab':
        full = configs[f'reconcile-{lane}.json']
        assert full['managedSuccessorPolicy'] == dict(repair=True, autoSelect=True, autoSettle=False)
        if lab.options.old_stream:
            del full['managedSuccessorPolicy']
            full['managedSuccessorPolling'] = 'auto-select-group'
    cfg_files = {}
    for name, val in configs.items():
        p = lab.work / name
        p.write_text(json.dumps(val))
        cfg_files[name] = p

    # Separate an untouched fleet from both a partial and a complete roster.
    # Missing tables on B do not make it safe to reapply A's non-idempotent DDL.
    assert lab.observe("unrostered") == {"unrostered": True}
    for lane in ("a", "b"):
        full = configs[f"reconcile-{lane}.json"]
        sp = lab.work / f"succ-{lane}.json"
        sp.write_text(json.dumps({k: v for k, v in full.items() if k != polling_field}))
        run([reconciler_bin, "--install-managed-successors", str(sp)])
        lab.observe("unrostered", ok=False)
        lab.observe("roster", ok=False)
        run([reconciler_bin, "--install-managed-successor-selection", str(sp)])
        if options.migration != 'before-install':
            run([reconciler_bin, "--install-roster", str(cfg_files[f"reconcile-{lane}.json"])])
    restricted = None if options.migration == 'before-install' else install_observer(lab)
    return Fleet(install=install, configs=configs, cfg_files=cfg_files, highs_port=highs_port, gw_port=gw_port,
                 restricted=restricted, reconciler=reconciler_bin, scheduler=lab.paths['scheduler'])


def install_observer(lab: Lab):
    lab.observe("unrostered", ok=False)
    assert [row["lane"] for row in lab.observe("roster")] == ["a", "b"]
    lab.observe("setup-b", ok=False)

    # Use a separate local login over the Unix socket (no application credentials).
    # It must read the same immutable bindings, not change them or read reports.
    run([lab.psql, "-X", "-c", "CREATE ROLE hydra_observer LOGIN", "-f", lab.paths['observer_sql']])
    if not lab.options.upgrading:
        run([lab.psql, '-X', '-f', lab.paths['retirement_sql']])
        if lab.options.settlement_audit:
            run([lab.psql, '-X', '-f', lab.paths['delivery_sql']])
    restricted = lab.work / "restricted.conf"
    restricted.write_text("".join(f"[{db}]\ndbname={db}\nuser=hydra_observer\n"
                                  for db in "managed source_a source_b ledger_a ledger_b journal_a journal_b".split()))
    for args in [(), ("roster",)]:
        assert lab.observe(*args, services=str(restricted)) == lab.observe(*args)
    if lab.options.upgrading:
        lab.observe('progress', ok=False, services=str(restricted))
    else:
        assert lab.observe("progress", services=str(restricted)) == lab.observe("progress") == {
            db: [] for db in "managed source_a source_b ledger_a ledger_b journal_a journal_b".split()} | {"directory": {}}
    for sql in ("DELETE FROM hydra_resource_reserved.trigger_cursor WHERE false",
                "SELECT * FROM hydra_resource_reserved.report_rows LIMIT 0",
                "SELECT * FROM hydra_resource_reserved.report_successors LIMIT 0"):
        denied = subprocess.run([lab.psql, "-X", "-U", "hydra_observer", "-d", "ledger_a", "-c", sql],
                                text=True, capture_output=True)
        assert denied.returncode and "permission denied" in denied.stderr, denied

    return restricted


def prepare_audits(lab: Lab):
    if lab.options.entry:
        run([lab.psql, '-X', '-f', lab.paths['release_sql']])
        # Upgrade both prior delivery views and install fresh on the other
        # databases. A DBA repeat must not reset the ledger.
        run([lab.psql, '-X', '-v', 'ON_ERROR_STOP=1', '-d', 'journal_a', '-c',
             "CREATE VIEW fleet_evidence.delivery AS SELECT 0::bigint AS invalid, '[]'::jsonb AS tokens"])
        run([lab.psql, '-X', '-v', 'ON_ERROR_STOP=1', '-d', 'managed', '-c',
             "CREATE VIEW fleet_evidence.delivery AS SELECT 0::bigint AS invalid, '[]'::jsonb AS tokens, 2 AS format"])
        for _ in range(2):
            run([lab.psql, "-X", "-f", lab.paths['delivery_sql']])
    if lab.options.handover or lab.options.legacy_disposition:
        run([lab.psql, '-X', '-f', lab.paths['release_sql']])
        run([lab.psql, '-X', '-f', lab.paths['history_sql']])
