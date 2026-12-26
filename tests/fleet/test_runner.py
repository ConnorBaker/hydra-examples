"""Check each acceptance invariant with a deliberately inconsistent gateway."""
import json
import unittest

from runner import DemoRun, confirmed_recovery
from smoke import burst, recovered, recovery_inputs


class Gateway:
    def __init__(self):
        self.triggers = {}
        self.submissions = []
        self.histories = {"a": [{"id": 1, "epoch": "2"}], "b": [{"id": 1001, "epoch": "3"}]}
        self.override = {}

    def __call__(self, path, payload):
        base, lane, tail = path.split("/")[4:7]
        assert base == "demo"
        first = self.histories[lane][0]
        if tail == "trigger":
            self.submissions.append(lane)
            replay = lane in self.triggers
            assert self.triggers.setdefault(lane, payload) == payload
            return {"durable": True, "accepted": True, "replayed": replay,
                    "runId": first["id"]} | self.override.get("receipt", {})
        assert tail == "runs" and payload is None
        meta = {"project": "demo", "name": lane}
        if path.endswith("/runs"):
            return meta | {"runs": self.histories[lane] + [{"id": 42, "epoch": "10"}]}
        assert path.endswith(f"/{first['epoch']}/{first['id']}")
        build = {"selection": {"name": ["ci", "job"], "output": "out"},
                 "status": "succeeded", "reportedPath": f"/nix/store/{'0' * 32}-{lane}"}
        run = {"id": first["id"], "status": "succeeded", "evaluation": {"status": "succeeded"},
               "builds": [build | self.override.get("build", {})]} | self.override.get("run", {})
        return meta | {"run": run, "epoch": first["epoch"],
                       "selections": [{"name": ["ci", "job"], "output": "out"}]} | self.override.get("record", {})


class ContractTests(unittest.TestCase):
    def test_exact_history(self):
        api = Gateway()
        results = burst(api)
        self.assertCountEqual(api.submissions, ["a", "a", "b", "b"])
        self.assertNotEqual(api.triggers["a"]["triggerId"], api.triggers["b"]["triggerId"])
        self.assertEqual(results, [
            {"lane": lane, "triggerId": api.triggers[lane]["triggerId"], "epoch": epoch,
             "runId": rid, "path": f"/nix/store/{'0' * 32}-{lane}"}
            for lane, rid, epoch in [("a", 1, "2"), ("b", 1001, "3")]
        ])

    def test_wrong_run_or_result(self):
        for section, diff in [
            ("receipt", {"durable": False}), ("receipt", {"accepted": False}),
            ("receipt", {"replayed": True}),
            ("record", {"project": "other"}), ("record", {"name": "b"}),
            ("record", {"epoch": "10"}), ("record", {"epoch": 2}), ("record", {"selections": []}),
            ("run", {"id": 42}), ("run", {"id": True}), ("run", {"id": 1.0}),
            ("run", {"status": "failed"}), ("run", {"builds": []}),
            ("run", {"evaluation": {"status": "failed"}}), ("build", {"status": "failed"}),
            ("run", {"evaluation": {"status": "pending"}}), ("run", {"status": "cancelled"}),
            ("build", {"selection": {"name": ["ci", "job"], "output": "dev"}}),
            ("build", {"reportedPath": "not-an-output"}),
        ]:
            with self.subTest(section=section, diff=diff), self.assertRaises(AssertionError):
                api = Gateway()
                api.override[section] = diff
                DemoRun(api, "a", "burst-a").wait(0)

    def test_malformed_run_handles(self):
        for rid in [None, 0, -1, True, 1.0, "1"]:
            api = Gateway()
            api.override["receipt"] = {"runId": rid}
            with self.subTest(receipt=rid), self.assertRaisesRegex(AssertionError, "unexpected receipt"):
                DemoRun(api, "a", "burst-a")

        # Keep the receipt valid while corrupting only the history response.
        for rid, epoch in [(True, "2"), (1.0, "2"), ("1", "2"), (2, "2"),
                           (1, 2), (1, ""), (1, "-2"), (1, "2/1"), (1, "\u0662")]:
            api = Gateway()
            api.override["receipt"] = {"runId": 1}
            api.histories["a"] = [{"id": rid, "epoch": epoch}]
            with self.subTest(run=rid, epoch=epoch), self.assertRaisesRegex(AssertionError, "epoch for run"):
                DemoRun(api, "a", "burst-a")

    def test_ambiguous_history(self):
        api = Gateway()
        api.histories["a"].append({"id": 1, "epoch": "3"})
        with self.assertRaisesRegex(AssertionError, "ambiguous"):
            DemoRun(api, "a", "burst-a")

    def test_lost_response(self):
        api = Gateway()
        # Discard the initial reply. An exact retry after a known commit
        # must be a replay, not a second successful-looking acceptance.
        api("/api/v1/jobsets/demo/a/trigger", {"triggerId": "lost", "force": True})
        retry = DemoRun(api, "a", "lost", force=True, expect_replay=True)
        self.assertEqual((retry.run_id, retry.epoch), (1, "2"))
        with self.assertRaisesRegex(AssertionError, "unexpected receipt"):
            DemoRun(Gateway(), "a", "lost", force=True, expect_replay=True)
        api.override["receipt"] = {"durable": False}
        with self.assertRaisesRegex(AssertionError, "unexpected receipt"):
            DemoRun(api, "a", "lost", force=True, expect_replay=True)

    def test_replay(self):
        for diff in [{"runId": 2}, {"replayed": False}, {"durable": False}]:
            api = Gateway()
            run = DemoRun(api, "a", "original")
            api.override["receipt"] = diff
            with self.subTest(diff=diff), self.assertRaises(AssertionError):
                run.replay()
        api.override.clear()
        api.histories["a"][0]["epoch"] = "4"
        with self.assertRaisesRegex(AssertionError, "replay changed"):
            run.replay()

    def test_rescue_requires_terminal_success(self):
        api = Gateway()
        api.override["run"] = {"status": "pending", "evaluation": {"status": "pending"}}
        run = DemoRun(api, "a", "rescue", force=True)
        with self.assertRaisesRegex(AssertionError, "timed out"):
            run.wait(0)
        self.assertIsNone(run.output)
        api.override.clear()
        self.assertEqual(run.wait(0), f"/nix/store/{'0' * 32}-a")

    def test_cold_recovery(self):
        run = DemoRun(Gateway(), "a", "original")
        path = run.wait(0)
        history = "f" * 64
        request = f"published-{history}-9223372036854775809"
        key = request + "-0-1"
        handle = dict(key=key, directory="/tmp/recovery", identity="b" * 64, destination="eks-fleet-receiver")
        report = dict(status="confirmed", closureSha256="a" * 64, path=path, narSize=120,
                      narHash="sha256-knb9U7Sdy/YWj4gjrvFIevLuTiMEt+5kEtunmYK5CoY=", reference=json.dumps(handle))
        line = json.dumps(report) + "\n"
        log = "warning: attaching\n" + line + "pod deleted\n"
        parsed = recovered(log, history, path)
        self.assertEqual(parsed, report)
        self.assertEqual(recovered(log, history), report)
        run.recover(lambda lane, trigger: parsed["path"] if (lane, trigger) == ("a", "original") else None)
        with self.assertRaisesRegex(AssertionError, "instead of"):
            run.recover(lambda *_: path + "-other")
        with self.assertRaisesRegex(AssertionError, "differs"):
            recovered(log, history, path + "-other")
        with self.assertRaisesRegex(AssertionError, "history"):
            recovered(log, "0" * 64)
        for bad in ["", line * 2, '{"status":"failed",' + line[1:],
                    json.dumps(report | {"reference": '{"key":"other",' + report["reference"][1:]})]:
            with self.subTest(reply=bad), self.assertRaises(AssertionError):
                confirmed_recovery(bad)
        for suffix in ["name@bad", "a" * 212, ".", ".."]:
            with self.subTest(suffix=suffix), self.assertRaisesRegex(AssertionError, "store name"):
                recovered(json.dumps(report | dict(path=path[:-1] + suffix)), history)
        for suffix in ["name?test", "_a-.+=", "x" * 211]:
            valid = report | dict(path=path[:-1] + suffix)
            self.assertEqual(recovered(json.dumps(valid), history), valid)
        for field in report:
            with self.subTest(missing=field), self.assertRaises(AssertionError):
                confirmed_recovery(json.dumps({k: v for k, v in report.items() if k != field}))
        for change in [dict(status="failed"), dict(status="skipped"), dict(path="other"), dict(path=True),
                       dict(closureSha256=""), dict(closureSha256="not-a-digest"), dict(narSize=0),
                       dict(narSize=True), dict(narSize=1.0), dict(narSize="1"), dict(narHash="sha256-wrong"),
                       dict(reference="[]"), dict(reference=handle)]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                confirmed_recovery(json.dumps(report | change))
        with self.assertRaises(json.JSONDecodeError):
            confirmed_recovery(json.dumps(report | dict(reference=report["reference"][:-1])))
        for field in handle:
            partial = {k: v for k, v in handle.items() if k != field}
            with self.subTest(missing_handle=field), self.assertRaises(AssertionError):
                recovered(json.dumps(report | dict(reference=json.dumps(partial))), history)
        for rid in [2**63, 2**64 - 1]:
            boundary = handle | dict(key=f"published-{history}-{rid}-0-1")
            valid = report | dict(reference=json.dumps(boundary))
            self.assertEqual(recovered(json.dumps(valid), history), valid)
        for change in [dict(key=key + "-1"), dict(key=key[:-1] + "x"), dict(directory="/other"),
                       dict(key=None), dict(key=request + "-00-1"), dict(key=request + "-0-01"),
                       dict(key=request + "-0-" + "1" * 64),
                       dict(key=f"published-{history}-09223372036854775809-0-1"),
                       dict(key=f"published-{history}-{2**63 - 1}-0-1"),
                       dict(key=f"published-{history}-{2**64}-0-1"),
                       dict(identity="bad"), dict(destination="another-receiver")]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                recovered(json.dumps(report | dict(reference=json.dumps(handle | change))), history)

    def test_recovery_history(self):
        def record(lane, history="a" * 64):
            def binding(reg, ledger, ident):
                return dict(registry=dict(service=reg, serviceFile="/pg"),
                            ledger=dict(service=ledger, serviceFile="/pg"), ledgerHistory=ident,
                            evaluationOrigin="1" * 64, realizationOrigin="2" * 64, pool="fixture",
                            resourceLimits=[dict(name="cpu", maximum=1)])
            owner = "lane-" + lane
            queue = dict(wireHistory=history, scope="b" * 64, destination=binding("managed", "managed", "c" * 32),
                         evaluator=binding("source_" + lane, "ledger_" + lane, lane * 32)
                         | dict(invocationRange=dict(owner=owner)), rule=dict(profile=owner, placements=[{}]),
                         evaluationPlacement=dict(worker="eval"))
            return dict(project="demo", jobset=lane, groupedManaged=True, managedWarmQueue=queue)
        saved = dict(receipt_a=record("a"), receipt_b=record("b"))
        self.assertEqual(recovery_inputs(json.dumps(saved)), {"a": record("a"), "b": record("b")})
        for other in [record("a"), record("b", "1" * 64), record("b", ""),
                      record("b") | dict(project="other"), record("b") | dict(groupedManaged=1)]:
            with self.subTest(other=other), self.assertRaises(AssertionError):
                recovery_inputs(json.dumps(saved | dict(receipt_b=other)))
        with self.assertRaisesRegex(AssertionError, "duplicate JSON field"):
            recovery_inputs('{"receipt_a":null,' + json.dumps(saved)[1:])
        for key in record("b")["managedWarmQueue"]:
            bad = record("b")
            del bad["managedWarmQueue"][key]
            with self.subTest(missing=key), self.assertRaises(AssertionError):
                recovery_inputs(json.dumps(saved | dict(receipt_b=bad)))
        for key in ("registry", "ledger"):
            bad = record("b")
            bad["managedWarmQueue"]["evaluator"][key]["service"] = "source_a"
            with self.subTest(misrouted=key), self.assertRaises(AssertionError):
                recovery_inputs(json.dumps(saved | dict(receipt_b=bad)))
