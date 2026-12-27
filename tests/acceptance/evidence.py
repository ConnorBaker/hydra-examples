"""Check log contents. The caller verifies command status and output identity separately."""

import json
import math
import re
from itertools import zip_longest
from pathlib import Path

# Minimum available memory (GiB) before scheduling a guest.
INVENTORY_GUESTS: dict[str, int] = {
    "grouped-patroni": 28,
    "systemd-fleet": 44,
    "systemd-fleet-peer-loss": 52,
    "systemd-fleet-patroni": 52,
    "systemd-fleet-patroni-shared": 52,
    "systemd-fleet-patroni-boundaries": 52,
    "systemd-fleet-capacity": 54,
    "eks-fleet-k3s": 50,
    "eks-fleet-k3s-shared": 50,
    "eks-fleet-k3s-controls": 58,
    "eks-fleet-k3s-load": 76,
}
PRIVATE_GUESTS: dict[str, int] = {
    "loss-controller": 44,
    "loss-producer": 44,
    "loss-worker": 44,
    "loss-writer": 52,
    "loss-supervisor": 54,
    "surge": 28,
    "ha-roster": 68,
    "eks-roster": 60,
}


def check_events(name, actual, expected):
    """Match the complete ordered evidence, never just a subsequence or totals."""
    for line, want in zip_longest(actual, expected):
        if line == want or (isinstance(want, re.Pattern) and line is not None and want.fullmatch(line)):
            continue
        raise ValueError(f'{name}: expected {want!r}, got {line!r}')


def _subtest(name: str) -> str:
    return f"(finished: subtest: {name}"


_RECOVERY = (
    _subtest("Recover signed outputs on a separate read-only machine without either original worker"),
    _subtest("Settle only the delivered successor and retire the predecessor on independent evidence"),
)
# Both capacity scenarios print the same confirmations. Require the distinct fault first.
_CAPACITY = (
    "Same standby service invocation: observed, admitted, drained and returned to zero",
    "Survivor-only: old and new work, exact replay, fresh admissions and final settlement",
    "Six exact registrations, winning assignments and cold signed confirmations on three fresh receiver disks",
    _subtest("Both powered-off workers left two independently recoverable signed outputs"),
)
# The paired and shared bursts lose the same worker before their paths diverge.
_K3S_BURST = (
    _subtest("Terminate the exact fenced Pod while its original build is still running"),
    _subtest("Recover the original request only after the late Pod demonstrably terminates"),
    _subtest("Verify Garage S3 access controls and cold recover-cache with read-only receiver credentials"),
)


def _loss(fault):
    return (
        _subtest(f"Lose only {fault} after accepting the first handle"),
        _subtest(f"New request and independent recovery while {fault} remains absent"),
    )


_SHARED_WRITER = "writer promoted during build; both lanes on journal_a, exact replay and cold signed recovery"
_MARKERS = {
    "grouped-patroni": (
        _subtest("Crash the writer, preserve the commit and accept a new write through the same proxies"),
        _subtest("Former writer rejoins in recovery and replays the later commit"),
        _subtest("A vanished controller cannot strand the next writer client behind its transaction"),
    ),
    "systemd-fleet": (
        *_RECOVERY,
        _subtest("Restore all six application roles and the operator from independent backups"),
        _subtest("Stop two restored reconcilers during the same cursor write with only one client disconnected"),
    ),
    "systemd-fleet-peer-loss": (
        _subtest("Retire an unused grant, return the delayed manager first and execute only the replacement"),
        *_RECOVERY,
        _subtest("Reject the wrong artifact key both before first import and after local retention"),
    ),
    "systemd-fleet-patroni": (
        _subtest("Crash the named writer during both builds and prove their exact grants survive"),
        *_RECOVERY,
    ),
    "systemd-fleet-patroni-boundaries": (
        _subtest("Lose the writer after both placements but before either launch claim"),
        _subtest("Lose the writer with both cache publications refused and both grants charged"),
        *_RECOVERY,
        _subtest("Rejoin the last writer only after successor completion and fourth cold recovery"),
    ),
    "systemd-fleet-capacity": (
        _subtest("Keep a controller and one listener per journal down, with accepted and new work"),
        *_CAPACITY,
    ),
    "eks-fleet-k3s": (
        *_K3S_BURST,
        _subtest(
            "Verify killed eval-a -> eval-b automatic assignment-1 rescue, cold worker realization, and S3 recover-cache"
        ),
        _subtest("Recover a fenced build after whole-action join without claiming worker loss"),
    ),
    "eks-fleet-k3s-controls": (
        _subtest("Allow the real downscale window to elapse without touching the scale subresource"),
        _subtest("Both jobsets evaluate on the shared primary after node loss; recovery stays unused"),
    ),
    "eks-fleet-k3s-load": (
        _subtest("Reschedule all ten services and roll coordinators without an in-cluster staging cache"),
        _subtest("Retire an unclaimed grant, let its exact delayed Pod arrive and run only the replacement"),
    ),
    "loss-controller": _loss("controller"),
    "loss-producer": _loss("producer"),
    "loss-worker": _loss("worker"),
    "loss-writer": (
        *_loss("writer"),
        "Paired Patroni: registration survived promotion; replay and cold signed recovery",
    ),
    "systemd-fleet-patroni-shared": (
        *_loss("writer"),
        "Shared Patroni: " + _SHARED_WRITER,
    ),
    "eks-fleet-k3s-shared": (
        *_K3S_BURST,
        "Shared K3s: claimed worker lost and replaced; both lanes on journal_a, exact replay and cold signed recovery",
    ),
    "ha-roster": (
        _subtest("Route both journal pools through all three controllers before writer loss"),
        *_loss("writer"),
        _subtest("Verify nine application roles and both journal pools on the promoted writer"),
        "Shared Patroni (full roster): " + _SHARED_WRITER,
    ),
    "eks-roster": (
        _subtest("Four pinned cold slots and a claimed demo A build"),
        _subtest("Evacuate kube2 and replace both coordinators on kube1 before B"),
        _subtest("Run fresh demo B on the other builder pool while kube2 stays cordoned"),
        _subtest("Drain all four slots, recover both signed outputs and replay on kube1"),
    ),
    "loss-supervisor": (
        _subtest("Lose only the elected supervisor before a fresh trigger"),
        *_CAPACITY,
    ),
    "surge": (
        "Managed 101: one exact child after Pod exit, operation 3 released, historical read and replay unchanged",
        "2 -> 3 -> 2 again: stale UID and instance rejected, seven sealed attempts, stable exact replay",
        "systemd: busy removal refused, exact pidfd exit, stale invocation and receipt refused, no relaunch",
        "HAProxy 2 -> 3: both baseline services and identified surge produced open reports",
        "HAProxy: three routes withdrawn after partial replies and proxy loss; no premature drain",
        "HAProxy 3 -> 2: withdrawal paused for lost peer, busy capture survived, exit confirmed, replay exact",
    ),
}

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Live builds have a Nix derivation prefix; retained logs do not.
_PREFIX = re.compile(r"^(?:\S+>\s+)?(?:\[[0-9.]+s\]\s+)?")
_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_TIMED = re.compile(rf"(\(finished: .+), in {_NUMBER} seconds\)")
_START = "run the VM test script"
_FINISH = f"(finished: {_START}"
_DURATION = "test script finished in"
_CLEANUP = "(finished: cleanup"
_EVENTS = {_START, _FINISH, _DURATION, _CLEANUP}.union(*_MARKERS.values())


def guest_seconds(name: str, log: str) -> float:
    """Require exactly one complete run of this guest; return the driver's elapsed seconds."""
    if name not in _MARKERS:
        raise ValueError(f"unknown guest: {name}")
    if 'BLOCKER' in log:
        raise ValueError(f"{name}: BLOCKER in guest log")
    events = []
    seconds = 0.0
    for raw in _ANSI.sub("", log).splitlines():
        line = _PREFIX.sub("", raw.strip())
        if line.startswith("(finished: "):
            timed = _TIMED.fullmatch(line)
            if not timed:
                if line.startswith((_FINISH, _CLEANUP, "(finished: subtest:")):
                    raise ValueError(f"{name}: malformed completion marker: {line!r}")
                continue
            line = timed[1]
        elif line.startswith(_DURATION):
            duration = re.fullmatch(rf"{_DURATION} ({_NUMBER})s", line)
            if not duration:
                raise ValueError(f"{name}: malformed duration: {line!r}")
            seconds = float(duration[1])
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError(f"{name}: expected positive finite duration, got {duration[1]}")
            line = _DURATION
        elif line.startswith("HAProxy 2 -> 3:"):
            line = re.sub(r"; surge run [0-9]+$", "", line)
        # The paired writer and shared drills emit some of the same events.
        # A corrupt routing summary must not turn a shared run into a paired pass.
        if line.startswith(("Shared Patroni", "Shared K3s", "Paired Patroni")) and line not in _EVENTS:
            raise ValueError(f"{name}: unexpected guest summary: {line!r}")
        if line in _EVENTS:
            events.append(line)
    check_events(name, events, (_START, *_MARKERS[name], _FINISH, _DURATION, _CLEANUP))
    return seconds


# Published plan coverage floors, independent of OpenTofu's selected files.
ROOTS = {'examples/nixos-ha': 23, 'examples/managed-ec2': 15, 'examples/eks-fleet': 25,
         'examples/eks-fleet/dns': 17, 'modules/terraform/nixos-ec2': 16}


def check_plans(log: str, work: Path) -> None:
    """Use OpenTofu's discovery rather than parsing HCL or its human output."""
    _, *parts = re.split(r"^=== (.+) ===$", log, flags=re.MULTILINE)
    if parts[::2] != [*ROOTS, "tflint"]:
        raise ValueError("missing, repeated or reordered plan root or lint phase")
    for name, section in zip(ROOTS, parts[1:-1:2], strict=True):
        lines = section.splitlines()
        discovered, *runs, result = [json.loads(s) for s in lines if s.startswith('{"test_')]
        suites = discovered.get('test_abstract', {})
        root = work / name
        files = {str(p.relative_to(root)) for d in (root, root / 'tests') for p in d.glob('*')
                 if p.name.endswith(('.tftest.hcl', '.tftest.json', '.tofutest.hcl', '.tofutest.json'))}
        if suites.keys() != files or not all(isinstance(v, list) for v in suites.values()):
            raise ValueError(f'incomplete OpenTofu discovery on {name}')
        cases = {(path, test) for path, tests in suites.items() for test in tests if isinstance(test, str) and test}
        count = len(cases)
        if (count < ROOTS[name] or count != sum(map(len, suites.values())) or count != len(runs)
                or {(r['path'], r['run']) for row in runs if (r := row.get('test_run')) and r['status'] == 'pass'} != cases):
            raise ValueError(f'incomplete OpenTofu runs on {name}')
        expected = dict(status='pass', passed=count, failed=0, errored=0, skipped=0)
        if result != {'test_summary': expected} or lines.count(f'Validated: {name}') != 1:
            raise ValueError(f'incomplete OpenTofu results on {name}')
        if name in ('examples/nixos-ha', 'examples/managed-ec2'):
            guard = f"{root.name}: grouped inventory, trust guards and layout refusals passed"
            if lines.count(guard) != 1:
                raise ValueError(f'missing or duplicate installer checks on {name}')
