"""Small synthetic controls for the acceptance log readers."""

import unittest

from evidence import PRIVATE_GUESTS, PUBLIC_GUESTS, check_plans, guest_seconds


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


CACHE = guest(
    subtest("The wrapper withholds success when the local publisher is unavailable"),
    subtest("The existing closure can be published again after recovery"),
)
PLANS = """=== examples/nixos-ha ===
Success! The configuration is valid.
Success! 9 passed, 0 failed.
nixos-ha: both grouped inventories, negative binding checks and fixed installer guard passed
=== examples/managed-ec2 ===
Success! The configuration is valid.
Success! 10 passed, 0 failed.
managed-ec2: both grouped inventories, negative binding checks and fixed installer guard passed
=== examples/eks-fleet ===
Success! The configuration is valid.
Success! 19 passed, 0 failed.
=== modules/terraform/nixos-ec2 ===
Success! The configuration is valid.
\x1b[32mSuccess!\x1b[0m 13 passed, 0 failed.
=== tflint ==="""


class GuestEvidence(unittest.TestCase):
    def test_driver_seconds_with_live_or_retained_prefix(self):
        for prefix in ("", "nixos-test-run-builder-cache> "):
            log = "\n".join(f"{prefix}[1.00s] \x1b[32m{line}\x1b[0m" for line in ["noise", *CACHE])
            self.assertEqual(guest_seconds("builder-cache", log), 12.69)

    def test_missing_repeated_or_reordered_events(self):
        for i, marker in enumerate(CACHE):
            for replacement in ([], [marker, marker]):
                with self.subTest(index=i, count=len(replacement)), self.assertRaises(ValueError):
                    guest_seconds("builder-cache", "\n".join(CACHE[:i] + replacement + CACHE[i + 1 :]))
        for bad in (CACHE * 2, [CACHE[0], CACHE[2], CACHE[1], *CACHE[3:]]):
            with self.assertRaises(ValueError):
                guest_seconds("builder-cache", "\n".join(bad))

    def test_truncation_and_invalid_duration(self):
        log = "\n".join(CACHE)
        with self.assertRaisesRegex(ValueError, "cleanup"):
            guest_seconds("builder-cache", log[:-1])
        for value in ("0s", "-1s", "infs", "1.2.3s", "12.69", "9" * 400 + "s"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "duration"):
                guest_seconds("builder-cache", log.replace("12.69s", value))

    def test_wrong_guest_and_mixed_faults(self):
        worker = guest(
            subtest("Lose only worker after accepting the first handle"),
            subtest("New request and independent recovery while worker remains absent"),
        )
        log = "\n".join(worker)
        self.assertEqual(guest_seconds("loss-worker", log), 12.69)
        for other in (PUBLIC_GUESTS.keys() | PRIVATE_GUESTS.keys() | {"unknown"}) - {"loss-worker"}:
            with self.subTest(other=other), self.assertRaises(ValueError):
                guest_seconds(other, log)
        with self.assertRaises(ValueError):
            guest_seconds("loss-worker", log.replace(worker[1], CACHE[1] + "\n" + worker[1]))

    def test_supervisor_does_not_count_as_public_capacity(self):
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
    def test_complete(self):
        self.assertIsNone(check_plans(PLANS))

    def test_missing_repeated_failed_or_substituted(self):
        for line in PLANS.splitlines():
            for count in (0, 2):
                with self.subTest(line=line, count=count), self.assertRaises(ValueError):
                    check_plans(PLANS.replace(line, "\n".join([line] * count), 1))
        for bad in ("19 passed, 1 failed.", "13 passed, 0 failed."):
            with self.assertRaises(ValueError):
                check_plans(PLANS.replace("19 passed, 0 failed.", bad))
