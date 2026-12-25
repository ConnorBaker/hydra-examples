# Real grant/claim/resolve/join/release, but simulated successful outputs.
def finish_builds(worker, snapshot, selected):
    invocations = {r[0]: r[1] for r in snapshot['children']}
    pending = [r for r in snapshot['builds'] if r[2] == 'pending']
    assert len(pending) == len(selected) and {invocations[r[0]] for r in pending} == selected.keys()
    for row in pending:
        assert row[3] == row[4] and row[5] == 0 and row[6] is True
        rid, claimant = row[0], str(row[7])
        cfg = nix_cfg('workerConfig', dict(receiptA=receipt_a, claimant=claimant, cacheBucket='fixture',
                       region='us-east-2', signingKeyPath=str(work / 'no-signing'), serviceFile=service_file,
                       host='127.0.0.1', port=free_port(), directory=str(work / f'worker-{claimant}')))
        spec = work / f'worker-{claimant}.json'
        spec.write_text(json.dumps(cfg))
        descriptor = read_rows('managed', f"SELECT convert_from(descriptor,'UTF8') FROM hydra_resource_reserved.recoverable_grants WHERE request_id={rid} AND operation={row[4]}").strip()
        drv = selected[invocations[rid]]
        run([*worker, psql, str(spec), str(rid), str(row[4]), descriptor, drv, drv.removesuffix('.drv')])
