"""Check each acceptance invariant with a deliberately inconsistent gateway."""
import io
import json
import unittest
from http.client import HTTPMessage, IncompleteRead
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from runner import DemoRun, confirmed_recovery, receipt_handle
from smoke import burst, gateway, recovered, recovery_inputs


class Gateway:
    def __init__(self):
        self.triggers = {}
        self.submissions = []
        self.lookups = []
        self.handles = {"a": {"runId": 1, "epoch": "21"}, "b": {"runId": 1001, "epoch": "23"}}
        self.override = {}

    def __call__(self, path, payload):
        prefix = "/api/v1/jobsets/demo/"
        assert path.startswith(prefix)
        lane, tail = path.removeprefix(prefix).split("/", 1)
        handle = self.handles[lane]
        if tail in ("trigger", "trigger/lookup"):
            assert set(payload) == {"triggerId", "force"} and type(payload["force"]) is bool
            if tail == "trigger":
                self.submissions.append(lane)
                replay = lane in self.triggers
                self.triggers.setdefault(lane, payload.copy())
                section = "receipt"
            else:
                self.lookups.append(lane)
                replay = True
                section = "lookup"
            assert payload == self.triggers[lane]
            return {"durable": True, "accepted": True, "replayed": replay} | handle | self.override.get(section, {})
        # Even the first observation must already name a complete handle.
        assert payload is None and tail == f"runs/{handle['epoch']}/{handle['runId']}"
        build = {"selection": {"name": ["ci", "job"], "output": "out"},
                 "status": "succeeded", "reportedPath": f"/nix/store/{'0' * 32}-{lane}"}
        run = {"id": handle["runId"], "status": "succeeded", "evaluation": {"status": "succeeded"},
               "builds": [build | self.override.get("build", {})]} | self.override.get("run", {})
        return {"project": "demo", "name": lane, "run": run, "epoch": handle["epoch"],
                "selections": [{"name": ["ci", "job"], "output": "out"}]} | self.override.get("record", {})


class ContractTests(unittest.TestCase):
    def test_exact_history(self):
        api = Gateway()
        results = burst(api)
        self.assertEqual(api.submissions, ["a", "b", "a", "b"])
        self.assertEqual(api.lookups, api.submissions)
        self.assertNotEqual(api.triggers["a"]["triggerId"], api.triggers["b"]["triggerId"])
        self.assertEqual(results, [
            {"lane": lane, "triggerId": api.triggers[lane]["triggerId"], "epoch": epoch,
             "runId": rid, "path": f"/nix/store/{'0' * 32}-{lane}"}
            for lane, rid, epoch in [("a", 1, "21"), ("b", 1001, "23")]
        ])

    def test_demo_handle_limits(self):
        api = Gateway()
        api.handles = {"a": {"epoch": "20", "runId": 1000},
                       "b": {"epoch": "2" + str(2**128 - 1), "runId": 2000}}
        self.assertEqual([r["runId"] for r in burst(api)], [1000, 2000])
        # Even a fully consistent gateway cannot swap the demo allocations.
        for a, b in [(1001, 1), (1, 1000), (1, 2001)]:
            api = Gateway()
            api.handles["a"]["runId"], api.handles["b"]["runId"] = a, b
            with self.subTest(a=a, b=b), self.assertRaisesRegex(AssertionError, "allocation"):
                burst(api)
            self.assertEqual(api.lookups, [] if a == 1001 else ["a"])

    def test_invalid_intent_never_submitted(self):
        api = Mock()
        for lane, token, force in [("c", "id", True), ("a/trigger", "id", False), ("b", "  ", True),
                                   ("a", None, True), ("a", 7, True), ("a", "id", "false"), ("a", "id", 1)]:
            with self.subTest(lane=lane, token=token, force=force), self.assertRaises(AssertionError):
                DemoRun(api, lane, token, force=force)
        api.assert_not_called()

    def test_wrong_run_or_result(self):
        for section, diff in [
            ("receipt", {"durable": False}), ("receipt", {"accepted": False}),
            ("receipt", {"replayed": True}),
            ("record", {"project": "other"}), ("record", {"name": "b"}), ("record", {"run": None}),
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
        valid = dict(accepted=True, durable=True, runId=1, replayed=True, epoch="21")
        for bad in [None, [], {}, *[{k: v for k, v in valid.items() if k != missing} for missing in valid]]:
            with self.subTest(receipt=bad), self.assertRaisesRegex(AssertionError, "unexpected receipt"):
                receipt_handle(bad, replay=None)
        bad_epochs = [None, 21, "", "-2", "2", "11", "2/1", "2\u0662", "200", "201", "2" + str(2**128), "2" * 41]
        for section in ("receipt", "lookup"):
            for diff in [{"accepted": 1}, {"durable": 1}, {"replayed": 1}, {"extra": 0},
                         *[{"runId": v} for v in [None, 0, -1, True, 1.0, "1", 2**64]],
                         *[{"epoch": v} for v in bad_epochs]]:
                api = Gateway()
                api.override[section] = diff
                with self.subTest(section=section, diff=diff), self.assertRaisesRegex(AssertionError, "unexpected receipt"):
                    DemoRun(api, "a", "burst-a")

    def test_lookup_must_confirm_submission(self):
        for diff in [{"epoch": "22"}, {"runId": 2}, {"replayed": False}, {"durable": False}, {"accepted": False}]:
            api = Gateway()
            api.override["lookup"] = diff
            with self.subTest(diff=diff), self.assertRaises(AssertionError):
                DemoRun(api, "a", "burst-a")
            self.assertEqual(api.submissions, ["a"])
            self.assertEqual(api.lookups, ["a"])

    def test_lost_response(self):
        api = Gateway()
        # Discard the initial reply. An exact retry after a known commit
        # must be a replay, not a second successful-looking acceptance.
        api("/api/v1/jobsets/demo/a/trigger", {"triggerId": "lost", "force": True})
        retry = DemoRun(api, "a", "lost", force=True, expect_replay=True)
        self.assertEqual((retry.run_id, retry.epoch), (1, "21"))
        with self.assertRaisesRegex(AssertionError, "unexpected receipt"):
            DemoRun(Gateway(), "a", "lost", force=True, expect_replay=True)
        api.override["receipt"] = {"durable": False}
        with self.assertRaisesRegex(AssertionError, "unexpected receipt"):
            DemoRun(api, "a", "lost", force=True, expect_replay=True)

    def test_payload_is_not_shared_with_retries(self):
        api = Gateway()
        run = DemoRun(api, "a", "original", force=True)
        envelope = run.payload
        envelope.update(lane="b", triggerId="changed", force=False)
        run.replay()
        self.assertEqual(run.payload, {"triggerId": "original", "force": True})

    def test_replay(self):
        for diff in [{"runId": 2}, {"replayed": False}, {"durable": False}]:
            api = Gateway()
            run = DemoRun(api, "a", "original")
            api.override["receipt"] = diff
            with self.subTest(diff=diff), self.assertRaises(AssertionError):
                run.replay()
        api.override = {"lookup": {"epoch": "24"}}
        with self.assertRaisesRegex(AssertionError, "lookup changed"):
            run.replay()
        api.override.clear()
        api.handles["a"]["epoch"] = "24"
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
        reference = json.dumps(handle)
        report = dict(status="confirmed", closureSha256="a" * 64, path=path, narSize=120,
                      narHash="sha256-knb9U7Sdy/YWj4gjrvFIevLuTiMEt+5kEtunmYK5CoY=", reference=reference)
        line = json.dumps(report) + "\n"
        log = "warning: attaching\n" + line + "pod deleted\n"
        parsed = recovered(log, history, path)
        self.assertEqual(parsed, report)
        self.assertEqual(recovered(log, history), report)
        attach = ("warning: couldn't attach to pod/hydra-cache-recover, falling back to streaming logs: "
                  "unable to upgrade connection\n")
        deleted = 'pod "hydra-cache-recover" deleted from hydra-fleet namespace\n'
        prompt = ("All commands and output from this session will be recorded in container logs, "
                  "including credentials and sensitive information passed through the command line.\n"
                  "If you don't see a command prompt, try pressing enter.\n")
        for notice in [attach, prompt]:
            self.assertEqual(recovered(notice + line + deleted, history), report)
        for other in ["skipped", "failed", "confirmed", "error: failed", '"skipped"', "[]"]:
            for mixed in (other + "\n" + line, line + other + "\n"):
                with self.subTest(mixed=mixed), self.assertRaisesRegex(AssertionError, "exactly one"):
                    recovered(mixed, history)
        run.recover(lambda lane, trigger: parsed["path"] if (lane, trigger) == ("a", "original") else None)
        with self.assertRaisesRegex(AssertionError, "instead of"):
            run.recover(lambda *_: path + "-other")
        with self.assertRaisesRegex(AssertionError, "differs"):
            recovered(log, history, path + "-other")
        with self.assertRaisesRegex(AssertionError, "history"):
            recovered(log, "0" * 64)
        for bad in ["", line * 2, '{"status":"failed",' + line[1:],
                    json.dumps(report | {"reference": '{"key":"other",' + reference[1:]})]:
            with self.subTest(reply=bad), self.assertRaises(AssertionError):
                confirmed_recovery(bad)
        # The gateway and recovery must agree on an exact Nix store root.
        def observed(output):
            api = Gateway()
            api.override["build"] = {"reportedPath": output}
            return DemoRun(api, "a", "output-name").wait(0)

        for suffix in ["", "name@bad", "a" * 212, ".", "..", ".-jobs", "..-jobs",
                       "x/y", "x#job", "x^out", "☃", "a\0b"]:
            bad_path = path[:-1] + suffix
            with self.subTest(suffix=suffix), self.assertRaisesRegex(AssertionError, "output path"):
                observed(bad_path)
            with self.subTest(suffix=suffix), self.assertRaisesRegex(AssertionError, "store name"):
                recovered(json.dumps(report | dict(path=bad_path)), history)
        for suffix in ["name?test", "_a-.+=", "...-ok", "x" * 211]:
            valid = report | dict(path=path[:-1] + suffix)
            self.assertEqual(observed(valid["path"]), valid["path"])
            self.assertEqual(recovered(json.dumps(valid), history), valid)
        for field in report:
            with self.subTest(missing=field), self.assertRaises(AssertionError):
                confirmed_recovery(json.dumps({k: v for k, v in report.items() if k != field}))
        for extra in [{"error": "failed"}, {"extra": None}]:
            for bad in [report | extra, report | {"reference": json.dumps(handle | extra)}]:
                with self.subTest(unexpected=bad), self.assertRaises(AssertionError):
                    recovered(json.dumps(bad), history)
        for change in [dict(status="failed"), dict(status="skipped"), dict(path="other"), dict(path=True),
                       dict(closureSha256=""), dict(closureSha256="not-a-digest"), dict(narSize=0),
                       dict(narSize=True), dict(narSize=1.0), dict(narSize="1"), dict(narHash="sha256-wrong"),
                       dict(reference="[]"), dict(reference=handle)]:
            with self.subTest(change=change), self.assertRaises(AssertionError):
                confirmed_recovery(json.dumps(report | change))
        with self.assertRaises(json.JSONDecodeError):
            confirmed_recovery(json.dumps(report | dict(reference=reference[:-1])))
        for field in handle:
            partial = {k: v for k, v in handle.items() if k != field}
            with self.subTest(missing_handle=field), self.assertRaises(AssertionError):
                recovered(json.dumps(report | dict(reference=json.dumps(partial))), history)
        for rid, generation, assignment in [(2**63, 0, 0), (2**64 - 1, 2**64 - 1, 1), (2**63, 1, 2**64)]:
            boundary = handle | {"key": f"published-{history}-{rid}-{generation}-{assignment}"}
            valid = report | {"reference": json.dumps(boundary)}
            self.assertEqual(recovered(json.dumps(valid), history), valid)
        for change in [dict(key=key + "-1"), dict(key=key[:-1] + "x"), dict(directory="/other"),
                       dict(key=None), dict(key=request + "-00-1"), dict(key=request + "-0-01"),
                       dict(key=f"{request}-{2**64}-1"), dict(key=request + "-0-" + "1" * 64),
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


class Response(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self.status = status


class SmokeTransportTests(unittest.TestCase):
    timeout = 15

    def setUp(self):
        opener = self.enterContext(patch("smoke.build_opener"))
        self.send = opener.return_value.open
        self.base = "https://gateway.invalid"
        self.request = gateway(self.base)
        self.assertIsNone(opener.call_args.args[0].redirect_request(None, None, 302, "", {}, "/elsewhere"))

    def test_exact_requests(self):
        api = Gateway()
        paths = []

        def send(req, *, timeout):
            path = req.full_url.removeprefix(self.base)
            paths.append(path)
            self.assertEqual(timeout, self.timeout)
            self.assertEqual(req.get_header("Content-type"), "application/json")
            if "/runs/" in path:
                self.assertEqual(req.get_method(), "GET")
                self.assertIsNone(req.data)
                body = None
            else:
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(req.data, b'{"triggerId": "lost/opaque-id", "force": true}')
                body = json.loads(req.data)
            return Response(202 if path.endswith("/trigger") else 200, json.dumps(api(path, body)).encode())

        self.send.side_effect = send
        run = DemoRun(self.request, "a", "lost/opaque-id", force=True)
        run.wait(0)
        run.replay()
        self.assertEqual(paths, ["/api/v1/jobsets/demo/a/" + p for p in
                                 ("trigger", "trigger/lookup", "runs/21/1", "trigger", "trigger/lookup")])

    def test_only_endpoint_specific_status(self):
        for path, statuses in [("trigger", (200, 201, 204)), ("trigger/lookup", (202, 204, 302)), ("runs/21/1", (202,))]:
            for status in statuses:
                self.send.return_value = Response(status, b"{}")
                with self.subTest(path=path, status=status), self.assertRaisesRegex(AssertionError, "unexpected status"):
                    self.request("/api/v1/jobsets/demo/a/" + path, None if path.startswith("runs") else {})

    def test_ambiguous_receipt(self):
        self.send.return_value = Response(200, b'{"runId":2,"runId":1}')
        with self.assertRaisesRegex(AssertionError, "duplicate JSON field"):
            self.request("/api/v1/jobsets/demo/a/trigger/lookup", {"triggerId": "lost", "force": False})

    def test_lookup_failure_is_final(self):
        receipt = b'{"accepted":true,"durable":true,"runId":1,"epoch":"21","replayed":false}'
        lookup = receipt.replace(b"false", b"true")

        class LateFailure(Response):
            def __exit__(self, exc_type, exc_val, exc_tb):
                super().__exit__(exc_type, exc_val, exc_tb)
                raise IncompleteRead(lookup)

        for failure, error in [
            (HTTPError(self.base, 404, "unknown_trigger", HTTPMessage(), None), HTTPError),
            (HTTPError(self.base, 409, "trigger_conflict", HTTPMessage(), None), HTTPError),
            (TimeoutError(), TimeoutError), (LateFailure(200, lookup), IncompleteRead),
            (Response(200, b'{"epoch":"24",' + lookup[1:]), AssertionError),
            (Response(200, lookup.replace(b'"runId":1', b'"runId":2')), AssertionError),
            (Response(200, lookup + b'{}'), ValueError),
        ]:
            self.send.reset_mock()
            self.send.side_effect = [Response(202, receipt), failure]
            with self.subTest(failure=failure), self.assertRaises(error):
                DemoRun(self.request, "a", "original")
            self.assertEqual(self.send.call_count, 2)
            submit, retained = [call.args[0] for call in self.send.call_args_list]
            self.assertEqual(retained.full_url, submit.full_url + "/lookup")
            self.assertEqual(retained.data, submit.data)
            self.assertEqual(json.loads(retained.data), {"triggerId": "original", "force": False})
