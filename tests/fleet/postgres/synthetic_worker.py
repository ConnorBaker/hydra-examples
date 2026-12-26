import json

from .fleet import Fleet
from .runtime import free_port, run


# Real grant/claim/resolve/join/release, but simulated successful outputs.
def finish_builds(fleet: Fleet, worker, snapshot, selected):
    install = fleet.install
    lab = fleet.lab
    invocations = {r[0]: r[1] for r in snapshot['children']}
    pending = [r for r in snapshot['builds'] if r[2] == 'pending']
    assert len(pending) == len(selected) and {invocations[r[0]] for r in pending} == selected.keys()
    for row in pending:
        assert row[3] == row[4] and row[5] == 0 and row[6] is True
        rid, claimant = row[0], str(row[7])
        cfg = lab.nix_cfg('workerConfig', dict(receiptA=install.receipt_a, claimant=claimant, cacheBucket='fixture',
                       region='us-east-2', signingKeyPath=str(lab.work / 'no-signing'), serviceFile=lab.service_file,
                       host='127.0.0.1', port=free_port(), directory=str(lab.work / f'worker-{claimant}')))
        spec = lab.work / f'worker-{claimant}.json'
        spec.write_text(json.dumps(cfg))
        descriptor = lab.read_rows('managed', f"SELECT convert_from(descriptor,'UTF8') FROM hydra_resource_reserved.recoverable_grants WHERE request_id={rid} AND operation={row[4]}").strip()
        drv = selected[invocations[rid]]
        run([*worker, lab.psql, str(spec), str(rid), str(row[4]), descriptor, drv, drv.removesuffix('.drv')])
