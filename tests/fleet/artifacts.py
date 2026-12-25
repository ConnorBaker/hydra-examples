"""Read-only cross-check of the VM demos' native results and receiver receipts.

The gateway, the winning reservation and the cold receiver must agree. A
successful path lookup, or even an internally valid closure, isn't sufficient.
This is for the pinned V2 worker and grouped issuer, not a compatibility reader.
"""
import hashlib as _hashlib
from json import loads as _native_json
import re as _re


# Keep the original bytes. Parsing JSON on the server and emitting it again
# need not preserve the SHA256 already observed by the settlement snapshot.
_WINNERS = """
SELECT json_build_array(request_id,generation,operation,claimant,assignment,
  convert_from(descriptor,'UTF8'),convert_from(success_reference,'UTF8'))
FROM hydra_resource_reserved.recoverable_requests r
JOIN hydra_resource_reserved.recoverable_grants g USING(request_id,generation)
WHERE r.state='succeeded' AND operation=winning_operation ORDER BY request_id
"""


def _hex_digest(value):
    return isinstance(value, str) and _re.fullmatch('[0-9a-f]{64}', value) is not None


def _check_routing(evidence, selected, outputs):
    # exact_evaluations has already bound this citation to the selected
    # producer's report. For these VM demos, out is an input-addressed path
    # known before launch. Neither a replan nor a no-show changes the work.
    expected = {}
    for key, rid, *_, citation in evidence['children']:
        job = _native_json(citation)['headlessReport']
        assert job['outputs'] == [['out', outputs[rid]]], (rid, 'different reported output')
        expected[key] = dict(derivationPath=selected[rid], profile='builder', outputName='out',
                             outputPath=outputs[rid], originStore='local', targetStore='local', storeDir='/nix/store')
    for row in evidence['builds']:
        if row[5] is not None:
            prefix = 'hydra-realization:1:'
            work = row[12]
            assert work.startswith(prefix) and _native_json(work[len(prefix):]) == expected[row[0]], \
                (row[0], row[5], 'different routed launch')


class RecoveryBook:
    def __init__(self, history, destination):
        assert history and destination
        self.history = history
        self.destination = destination
        self.confirmations = {}
        self.emitted = {}

    def record(self, lane, trigger, receipt, *, directory):
        assert receipt['status'] == 'confirmed'
        handle = _native_json(receipt['reference'])
        assert handle.get('directory') == directory and directory.startswith('/'), 'wrong receiving registry'
        assert handle['destination'] == self.destination and _hex_digest(handle['identity'])
        assert type(receipt['narSize']) is int and receipt['narSize'] > 0
        assert _hex_digest(receipt['closureSha256']) and isinstance(receipt['narHash'], str) and receipt['narHash']
        # A clean receiving disk gets a new local identity. It must still
        # retain the same assignment, root and exact transitive closure.
        confirmation = (handle['key'], receipt['path'], receipt['narHash'], receipt['narSize'], receipt['closureSha256'])
        assert self.confirmations.setdefault((lane, trigger), confirmation) == confirmation
        return receipt['path']

    def recovered_run(self, run, physical):
        """VM log after check(): allowlist identities, not whole descriptors or provider evidence."""
        label = (run.lane, run.trigger_id)
        if label not in self.confirmations:
            return None
        _, path, nar_hash, size, digest = self.confirmations[label]
        original = physical[run.run_id, 0]
        attempts = [dict(assignment=index, operation=grant.operation, claimant=grant.claimant, actor=grant.actor)
                    for (rid, index), grant in sorted(physical.items()) if rid == run.run_id]
        row = dict(lane=run.lane, trigger=run.trigger_id, epoch=run.epoch, run=run.run_id,
                   request=str(original.request), assignments=attempts, path=path,
                   narHash=nar_hash, narSize=size, closureSha256=digest)
        if label in self.emitted:
            assert self.emitted[label] == row, 'changed recovered run'
            return None
        self.emitted[label] = row
        return row

    def check(self, winners, evidence, expected, selected, outputs, *, pending=()):
        children = {row[0]: row[1] for row in evidence['children']}
        grants = {row[0]: row for row in evidence['builds'] if row[3] == row[4]}
        missing = set(pending)
        assert missing <= expected.keys() and selected.keys() == expected.keys() == outputs.keys()
        _check_routing(evidence, selected, outputs)
        assert len(winners) == len(grants) == len(children) == len(expected)
        assert set(self.confirmations) == {label for rid, label in expected.items() if rid not in missing}
        for child, generation, operation, claimant, assignment, descriptor, wire in winners:
            assert child in grants
            grant = grants.pop(child)
            rid = children[child]
            assert (generation, operation, claimant, assignment) == (grant[1], grant[4], grant[7], grant[5])
            assert _hashlib.sha256(wire.encode()).hexdigest() == grant[11]
            assert _native_json(descriptor)['work'] == grant[12]
            native = _native_json(wire)
            assert native['version'] == 2 and _hex_digest(native['closureSha256'])
            # The Lean codec writes UInt64 as strings and Assignment as Nat.
            binding = native['binding']
            assert type(binding['assignment']) is int and binding == dict(
                request=str(child), generation=str(generation), operation=str(operation), claimant=str(claimant),
                assignment=assignment, descriptor=descriptor), (rid, 'native grant mismatch')
            result = native['result']
            assert result['derivationPath'] == selected[rid] and result['outputName'] == 'out'
            assert (result['targetStore'], result['storeDir']) == ('local', '/nix/store')
            assert result['path'] == outputs[rid] and outputs[rid]
            assert isinstance(result['narHash'], str) and result['narHash']
            assert type(result['narSize']) is int and result['narSize'] > 0
            if rid not in missing:
                key = f'published-{self.history}-{child}-{generation}-{assignment}'
                assert self.confirmations[expected[rid]] == (
                    key, outputs[rid], result['narHash'], result['narSize'], native['closureSha256']
                ), (rid, 'receiver differs from durable result')
        assert not grants
