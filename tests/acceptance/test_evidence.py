"""Small synthetic controls for the acceptance log readers."""

import json
import tempfile
import unittest
from pathlib import Path

from evidence import INVENTORY_GUESTS, PRIVATE_GUESTS, ROOTS, check_plans, guest_seconds


def subtest(name):
    return f"(finished: subtest: {name}, in 0.17 seconds)"


def guest(*markers):
    return [
        "run the VM test script",
        *markers,
        "(finished: run the VM test script, in 12.68 seconds)",
        "test script finished in 12.69s",
        "(finished: cleanup, in 0.09 seconds)",
    ]


PATRONI = guest(
    subtest("Crash the writer, preserve the commit and accept a new write through the same proxies"),
    subtest("Former writer rejoins in recovery and replays the later commit"),
    subtest("A vanished controller cannot strand the next writer client behind its transaction"),
)
K3S_FAULTS = [
    "Terminate the exact fenced Pod while its original build is still running",
    "Recover the original request only after the late Pod demonstrably terminates",
    "Verify Garage S3 access controls and cold recover-cache with read-only receiver credentials",
]
class GuestEvidence(unittest.TestCase):
    def test_driver_seconds_with_live_or_retained_prefix(self):
        for prefix in ("", "nixos-test-run-grouped-patroni> "):
            log = "\n".join(f"{prefix}[1.00s] \x1b[32m{line}\x1b[0m" for line in ["noise", *PATRONI])
            self.assertEqual(guest_seconds("grouped-patroni", log), 12.69)

    def test_missing_repeated_or_reordered_events(self):
        for i, marker in enumerate(PATRONI):
            for replacement in ([], [marker, marker]):
                with self.subTest(index=i, count=len(replacement)), self.assertRaises(ValueError):
                    guest_seconds("grouped-patroni", "\n".join(PATRONI[:i] + replacement + PATRONI[i + 1 :]))
        for bad in (PATRONI * 2, [PATRONI[0], PATRONI[2], PATRONI[1], *PATRONI[3:]]):
            with self.assertRaises(ValueError):
                guest_seconds("grouped-patroni", "\n".join(bad))

    def test_truncation_and_invalid_duration(self):
        log = "\n".join(PATRONI)
        with self.assertRaisesRegex(ValueError, "cleanup"):
            guest_seconds("grouped-patroni", log[:-1])
        for value in ("0s", "-1s", "infs", "1.2.3s", "12.69", "9" * 400 + "s"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "duration"):
                guest_seconds("grouped-patroni", log.replace("12.69s", value))

    def test_wrong_guest_and_mixed_faults(self):
        worker = guest(
            subtest("Lose only worker after accepting the first handle"),
            subtest("New request and independent recovery while worker remains absent"),
        )
        log = "\n".join(worker)
        self.assertEqual(guest_seconds("loss-worker", log), 12.69)
        for other in (INVENTORY_GUESTS.keys() | PRIVATE_GUESTS.keys() | {"unknown"}) - {"loss-worker"}:
            with self.subTest(other=other), self.assertRaises(ValueError):
                guest_seconds(other, log)
        with self.assertRaises(ValueError):
            guest_seconds("loss-worker", log.replace(worker[1], PATRONI[1] + "\n" + worker[1]))

    def test_shared_guests_require_their_own_failure_and_recovery(self):
        for name, marker, events in (
            ("systemd-fleet-patroni", "Shared Patroni: writer promoted during build; both lanes on journal_a, exact replay and cold signed recovery", [
                "Lose only writer after accepting the first handle",
                "New request and independent recovery while writer remains absent",
            ]),
            ("eks-fleet-k3s", "Shared K3s: claimed worker lost and replaced; both lanes on journal_a, exact replay and cold signed recovery", K3S_FAULTS),
        ):
            observations = [subtest(event) for event in events]
            partial = guest(*observations)
            shared = guest(*observations, marker)
            self.assertEqual(guest_seconds(name + "-shared", "\n".join(shared)), 12.69)
            with self.assertRaises(ValueError):
                guest_seconds(name, "\n".join(shared))
            for bad in (partial, guest(marker, *observations, marker), [*partial, marker],
                        [marker, *partial], guest(*observations, "BLOCKER", marker)):
                with self.assertRaises(ValueError):
                    guest_seconds(name + "-shared", "\n".join(bad))
            with self.assertRaises(ValueError):
                guest_seconds(name + "-shared", "\n".join(guest(marker, *observations)))
            with self.assertRaises(ValueError):
                guest_seconds(name + "-shared", "\n".join(guest(marker)))

    def test_shared_summary_loss_cannot_prove_paired_writer_loss(self):
        events = [subtest("Lose only writer after accepting the first handle"),
                  subtest("New request and independent recovery while writer remains absent")]
        summary = "Shared Patroni: writer promoted during build; both lanes on journal_a, exact replay and cold signed recovery"
        for name in ("loss-writer", "systemd-fleet-patroni-shared"):
            for last in ("", summary[2:]):
                with self.subTest(name=name, last=last), self.assertRaises(ValueError):
                    guest_seconds(name, "\n".join(guest(*events, last)))

    def test_conflicting_routing_summary_is_not_noise(self):
        events = [subtest("Lose only writer after accepting the first handle"),
                  subtest("New request and independent recovery while writer remains absent")]
        summary = "Shared Patroni: writer promoted during build; both lanes on journal_a, exact replay and cold signed recovery"
        for name, markers in (("loss-writer", events), ("systemd-fleet-patroni-shared", [*events, summary])):
            for extra in (summary.replace("journal_a", "journal_b"), "Shared K3s: wrong route",
                          "Shared Patroni: 3 controllers, 4 listeners"):
                with self.subTest(case=name, extra=extra), self.assertRaisesRegex(ValueError, "unexpected guest"):
                    guest_seconds(name, "\n".join(guest(*markers, "driver> [1.00s] " + extra)))

    def test_both_k3s_modes_require_the_full_fault_sequence(self):
        faults = [subtest(name) for name in K3S_FAULTS]
        for mode, tail in (
            ("eks-fleet-k3s", [
                subtest("Verify killed eval-a -> eval-b automatic assignment-1 rescue, cold worker realization, and S3 recover-cache"),
                subtest("Recover a fenced build after whole-action join without claiming worker loss"),
            ]),
            ("eks-fleet-k3s-shared", [
                "Shared K3s: claimed worker lost and replaced; both lanes on journal_a, exact replay and cold signed recovery",
            ]),
        ):
            self.assertEqual(guest_seconds(mode, "\n".join(guest(*faults, *tail))), 12.69)
            with self.assertRaises(ValueError):
                guest_seconds(mode, "\n".join(guest(*reversed(faults), *tail)))
            with self.assertRaisesRegex(ValueError, 'malformed completion'):
                guest_seconds(mode, "\n".join(guest(faults[0][:-1], *faults, *tail)))
            for i, fault in enumerate(faults):
                for replacement in ([], [fault, fault]):
                    bad = faults[:i] + replacement + faults[i + 1:]
                    with self.subTest(mode=mode, fault=i, count=len(replacement)), self.assertRaises(ValueError):
                        guest_seconds(mode, "\n".join(guest(*bad, *tail)))

    def test_full_rosters_require_their_own_topology_loss_and_recovery(self):
        cases = {
            "ha-roster": [
                subtest("Route both journal pools through all three controllers before writer loss"),
                subtest("Lose only writer after accepting the first handle"),
                subtest("New request and independent recovery while writer remains absent"),
                subtest("Verify nine application roles and both journal pools on the promoted writer"),
                "Shared Patroni (full roster): writer promoted during build; both lanes on journal_a, exact replay and cold signed recovery",
            ],
            "eks-roster": [
                subtest("Four pinned cold slots and a claimed demo A build"),
                subtest("Evacuate kube2 and replace both coordinators on kube1 before B"),
                subtest("Run fresh demo B on the other builder pool while kube2 stays cordoned"),
                subtest("Drain all four slots, recover both signed outputs and replay on kube1"),
            ],
        }
        # Dropping both roster-only subtests must not convert the HA log
        # to the reduced shared-routing case, even with a matching digest.
        ha = cases["ha-roster"]
        with self.assertRaises(ValueError):
            guest_seconds("systemd-fleet-patroni-shared", "\n".join(guest(ha[1], ha[2], ha[4])))
        for name, markers in cases.items():
            log = "\n".join(guest(*markers))
            self.assertEqual(guest_seconds(name, log), 12.69)
            for other in (INVENTORY_GUESTS.keys() | PRIVATE_GUESTS.keys()) - {name}:
                with self.subTest(case=name, other=other), self.assertRaises(ValueError):
                    guest_seconds(other, log)
            for i, event in enumerate(markers):
                for replacement in ([], [event, event], [subtest(K3S_FAULTS[0])]):
                    bad = markers[:i] + replacement + markers[i + 1:]
                    with self.subTest(case=name, index=i), self.assertRaises(ValueError):
                        guest_seconds(name, "\n".join(guest(*bad)))
            with self.assertRaises(ValueError):
                guest_seconds(name, "\n".join(guest(*reversed(markers))))

    def test_supervisor_does_not_count_as_fleet_capacity(self):
        log = "\n".join(
            guest(
                subtest("Lose only the elected supervisor before a fresh trigger"),
                "Same standby service invocation: observed, admitted, drained and returned to zero",
                "Survivor-only: old and new work, exact replay, fresh admissions and final settlement",
                "Six exact registrations, winning assignments and cold signed confirmations on three fresh receiver disks",
                subtest("Both powered-off workers left two independently recoverable signed outputs"),
            )
        )
        self.assertEqual(guest_seconds("loss-supervisor", log), 12.69)
        with self.assertRaises(ValueError):
            guest_seconds("systemd-fleet-capacity", log)


class PlanEvidence(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lines = []
        for root, count in ROOTS.items():
            directory = self.work / root
            directory.mkdir(parents=True)
            path = 'plan.tftest.hcl'
            (directory / path).touch()
            tests = [f'test_{i}' for i in range(count)]
            self.lines.extend([f'=== {root} ===', f'Validated: {root}', json.dumps({'test_abstract': {path: tests}})])
            self.lines.extend(json.dumps({'test_run': dict(path=path, run=t, status='pass')}) for t in tests)
            self.lines.append(json.dumps({'test_summary': dict(status='pass', passed=count, failed=0, errored=0, skipped=0)}))
            if directory.name in ('managed-ec2', 'nixos-ha'):
                self.lines.append(f'{directory.name}: grouped inventory, trust guards and layout refusals passed')
        self.lines.append('=== tflint ===')
        self.log = '\n'.join(self.lines)

    def test_installer_confirmation_matches_the_producer(self):
        command = Path(__file__).resolve().parents[2] / 'scripts/test-terraform.sh'
        for profile in ('nixos-ha', 'managed-ec2'):
            line, = (s for s in self.lines if s.startswith(profile + ':'))
            self.assertIn('echo "' + line + '"', command.read_text().replace('$profile:', profile + ':'))

    def test_subset_cannot_pass_even_with_zero_failures(self):
        for path in ('extra.tftest.hcl', 'tests/extra.tofutest.json'):
            extra = self.work / 'examples/eks-fleet/dns' / path
            extra.parent.mkdir(exist_ok=True)
            extra.touch()
            with self.assertRaisesRegex(ValueError, 'incomplete OpenTofu discovery on examples/eks-fleet/dns'):
                check_plans(self.log, self.work)
            extra.unlink()

    def test_complete(self):
        self.assertIsNone(check_plans(self.log, self.work))

    def test_missing_repeated_failed_or_substituted(self):
        for i, line in enumerate(self.lines):
            for count in (0, 2):
                with self.subTest(line=line, count=count), self.assertRaises(ValueError):
                    check_plans('\n'.join(self.lines[:i] + [line] * count + self.lines[i+1:]), self.work)
        for field, bad in [('passed', 0), ('passed', 3), ('failed', 1), ('skipped', 1), ('errored', 1), ('status', 'fail')]:
            result = json.loads(self.lines[3 + ROOTS['examples/nixos-ha']])
            old = json.dumps(result)
            result['test_summary'][field] = bad
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                check_plans(self.log.replace(old, json.dumps(result), 1), self.work)

    def test_shortened_discovery_and_matching_results(self):
        n = ROOTS['examples/nixos-ha']
        rows = self.lines.copy()
        rows[2] = rows[2].replace(f', "test_{n-1}"', '')
        rows[n+3] = rows[n+3].replace(f'"passed": {n}', f'"passed": {n-1}')
        del rows[n+2]
        with self.assertRaisesRegex(ValueError, 'incomplete OpenTofu runs on examples/nixos-ha'):
            check_plans('\n'.join(rows), self.work)
