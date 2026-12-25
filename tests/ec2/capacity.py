"""Homogeneous capacity policy, shared by the lifecycle model and local actuator."""
from host_identity import require


def targets(bounds, charged, waiting, available):
    """Floors include configured warm capacity. Never budget a charge twice."""
    available = tuple(available)
    require(len(set(available)) == len(available) and set(available) <= bounds.keys(),
            'unknown or repeated pool')
    require(charged.keys() == bounds.keys() and type(waiting) is int and waiting >= 0, 'invalid demand')
    for pool, (low, high) in bounds.items():
        require(0 <= low <= high and 0 <= charged[pool] <= high, 'invalid capacity')
    wanted = {pool: max(low, charged[pool]) for pool, (low, _) in bounds.items()}
    # A floor on an unavailable pool cannot serve new work elsewhere.
    free = sum(wanted[pool] - charged[pool] for pool in available)
    need = max(0, waiting - free)
    for pool in available:  # operator preference, e.g. Spot then On-Demand
        extra = min(need, bounds[pool][1] - wanted[pool])
        wanted[pool] += extra
        need -= extra
    return wanted
