import json
import os
from pathlib import Path

from settlement import _BUILDS, _CHILDREN

from .runtime import Lab


# Eight-slot PostgreSQL check. No Hydra writer is
# scheduling between visits. Registrations can predate reservation.
def submitted(lab: Lab):
    children = [json.loads(line) for line in lab.read_rows('managed', _CHILDREN).splitlines()]
    requests = {r[0] for r in children}
    assert len(children) == len(requests) == 10 and len({r[1] for r in children}) == 10
    reserved, grants = set(), {}
    for line in lab.read_rows('managed', _BUILDS).splitlines():
        row = json.loads(line)
        request, generation, state, winner, operation, assignment, charged, claimant = row[:8]
        assert request in requests - reserved and (generation, state) == (0, 'pending')
        reserved.add(request)
        assert row[8:12] == [None] * 4, 'unexpected execution in cold placement fixture'
        assert winner == operation, 'grant missing or not current'
        if operation is None:
            assert assignment is charged is claimant is None
        else:
            assert assignment == 0 and charged is True and claimant is not None
            grants[request] = (generation, assignment, str(claimant), str(operation))
    assert len(grants) == len({r[2] for r in grants.values()}) == len({r[3] for r in grants.values()})
    print('Registered/reserved/charged:', len(children), len(reserved), len(grants), flush=True)
    return children, reserved, grants


def save_placements(lab: Lab, samples):
    # No reassignment or settlement is allowed here. Compare actual request
    # bindings, not just occupancy or the unordered set of active operations.
    assert len(samples) == 5 and not samples[0][2]
    for (old, reserved, held), (after, retained, current) in zip(samples, samples[1:]):
        assert old == after and reserved <= retained and held.items() <= current.items()
    partial = next(g for _, _, g in samples if 0 < len(g) < 8)
    assert len(samples[-1][2]) == 8 and samples[-1] == samples[-2] == submitted(lab)

    def project(grants):
        return dict(waiting=10 - len(grants), held=sorted(v[2:] for v in grants.values()),
                    assignments=sorted([str(key), *value] for key, value in grants.items()))

    # No descriptors, serialized evidence, launch details or service files.
    Path(os.environ['out']).write_text(json.dumps(dict(queued=project({}), partial=project(partial),
                                                       placed=project(samples[-1][2]))))
