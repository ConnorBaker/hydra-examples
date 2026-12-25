"""Operator adapter for the EKS burst, replay and cold recovery checks."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
from urllib.request import Request, urlopen

from runner import DemoRun, confirmed_recovery, require, unique_fields


def gateway(base_url):
    def request(path, payload):
        body = json.dumps(payload).encode() if payload is not None else None
        req = Request(base_url + path, data=body, headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=15) as response:
            require(response.status == (202 if body else 200), f"unexpected status {response.status}")
            return json.load(response, object_pairs_hook=unique_fields)
    return request


def burst(request):
    runs = []
    for lane in ("a", "b"):
        tid = secrets.token_hex(16)
        print(f"demo/{lane} trigger={tid}", file=sys.stderr, flush=True)
        runs.append(DemoRun(request, lane, tid))
    for run in runs:
        run.wait(900)
        run.replay()
    require(runs[0].output != runs[1].output, "expected distinct demo outputs")
    return [{"lane": r.lane, "triggerId": r.trigger_id, "epoch": r.epoch,
             "runId": r.run_id, "path": r.output} for r in runs]


def recovery_inputs(raw):
    """Reject incomplete or cross-group saved profiles before a burst or helper.

    This checks the local inputs, not the live installation or ownership of
    the winning result. Leave that lookup and signature check to the issuer.
    """
    record = json.loads(raw, object_pairs_hook=unique_fields)
    return checked_receipts(record)


def checked_receipts(record):
    receipts = {}
    group = None
    service_file = None
    for lane in ("a", "b"):
        receipt = record["receipt_" + lane]
        q = receipt["managedWarmQueue"]
        require(receipt["project"] == "demo" and receipt["jobset"] == lane
                and all(isinstance(q.get(k), str) and re.fullmatch(r"[a-f0-9]{64}", q[k])
                        for k in ("wireHistory", "scope")), "wrong lane or execution history in fleet receipts")
        for key in ("destination", "evaluator", "rule", "evaluationPlacement"):
            require(isinstance(q.get(key), dict) and q[key], f"incomplete recovery profile: {lane}/{key}")
        for key, registry, ledger in [("destination", "managed", "managed"),
                                      ("evaluator", "source_" + lane, "ledger_" + lane)]:
            binding = q[key]
            require(all(binding.get(k) for k in ("ledgerHistory", "evaluationOrigin", "realizationOrigin",
                                                 "pool", "resourceLimits"))
                    and isinstance(binding["resourceLimits"], list), f"incomplete recovery profile: {lane}/{key}")
            for role, service in [("registry", registry), ("ledger", ledger)]:
                target = binding.get(role, {})
                config = target.get("serviceFile")
                require(target.get("service") == service and isinstance(config, str) and config
                        and service_file in (None, config), f"misrouted recovery profile: {lane}/{key}/{role}")
                service_file = config
        require(receipt.get("groupedManaged") is True
                and q["evaluator"]["ledgerHistory"] != q["destination"]["ledgerHistory"]
                and q["evaluator"].get("invocationRange", {}).get("owner") == "lane-" + lane
                and q["rule"].get("profile") == "lane-" + lane and q["rule"].get("placements"),
                f"wrong recovery placement: {lane}")
        current = json.dumps([q[k] for k in ("wireHistory", "scope", "destination")], sort_keys=True)
        require(group in (None, current), "different execution group in fleet receipts")
        group = current
        receipts[lane] = receipt
    return receipts


def submission_inputs(state, settings, public_key):
    """Check the saved deployment before *new* work, not historical reads.

    This assumes an independently trusted backup and no concurrent installer.
    The roster checksum binds the exact file, not a reserialized JSON object.
    """
    raw = (state / "fleet-receipts.json").read_bytes()
    record = json.loads(raw, object_pairs_hook=unique_fields)
    receipts = checked_receipts(record)
    version = record.get("version")
    require(type(version) is int and version in (1, 2), "expected a versioned installation record")
    pending = state / "fleet-receipts.pending.json"
    require(not pending.exists() and not pending.is_symlink(), "conflicting pending installation")
    expected = {k: settings[k] for k in ("cluster", "endpoint", "region", "writer", "cache_bucket")}
    expected["cacheKey"] = public_key
    bindings = record.get("bindings")
    require(isinstance(bindings, dict) and all(isinstance(v, str) and v and bindings.get(k) == v
                                               for k, v in expected.items()),
            "installation or signing key does not match the saved deployment")
    started, done = (state / ("fleet-roster." + part) for part in ("started", "complete"))
    if version == 2 or any(p.exists() or p.is_symlink() for p in (started, done)):
        require(started.is_file() and done.is_file(), "missing completed roster witnesses")
        intent = started.read_text().removesuffix("\n")
        prefix = hashlib.sha256(raw).hexdigest() + ":" + intent + ":"
        require(re.fullmatch("[0-9a-f]{64}", intent)
                and re.fullmatch(prefix + "[0-9a-f]{64}", done.read_text().removesuffix("\n")),
                "mismatched roster witnesses")
    pins = json.loads((state / "worker-deployments.json").read_bytes(), object_pairs_hook=unique_fields)
    require(isinstance(pins, dict) and pins and all(isinstance(uid, str) and uid for uid in pins.values())
            and len(set(pins.values())) == len(pins), "missing or duplicate worker identities")
    fingerprint = record.get("safety_fingerprint")
    require(isinstance(fingerprint, str) and re.fullmatch("[0-9a-f]{64}", fingerprint),
            "missing installation fingerprint")
    # Historical recovery uses the original receipt. A new submission must
    # also authenticate the independent fallback missing from both rules.
    shared = settings.get("shared_evaluation", False)
    require(type(shared) is bool and
            (record.get("evaluationRouting") == "shared-v1" if shared else "evaluationRouting" not in record),
            "different evaluator routing; restore the original installation")
    if shared:
        require(version == 2 and record.get("successors") == {"a": "b", "b": "b"},
                "expected both jobsets to use the installed recovery journal")
        receipts["authorities"] = record["authorities"]
    return receipts | {"pins": pins, "fingerprint": fingerprint}


def recovered(log, history, expected=None):
    receipt = confirmed_recovery(log)
    name = receipt["path"].rsplit("/", 1)[1][33:]
    require(name not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9+._?=-]{1,211}", name),
            "invalid recovered store name")
    if expected is not None:
        require(receipt["path"] == expected, "recovered output differs from the selected build")
    # The issuer checks the trigger, winning grant and signatures. Check the
    # response envelope without making recovery depend on a live coordinator.
    handle = json.loads(receipt["reference"])
    key = handle.get("key")
    # Grouped realizations occupy the upper half of the UInt64 request
    # space. Keep the canonical decimal representation through comparison.
    match = isinstance(key, str) and len(key) <= 128 and re.fullmatch(
        r"published-" + re.escape(history) + r"-([1-9][0-9]*)-(0|[1-9][0-9]*)-(0|[1-9][0-9]*)", key)
    require(handle.get("directory") == "/tmp/recovery" and handle.get("destination") == "eks-fleet-receiver"
            and match and 2**63 <= int(match[1]) < 2**64, "wrong recovery registry or history")
    return receipt


if __name__ == "__main__":
    if sys.argv[1] == "burst":
        print(json.dumps(burst(gateway(sys.argv[2]))))
    elif sys.argv[1] == "submission-inputs" and len(sys.argv) == 4:
        settings = json.load(sys.stdin, object_pairs_hook=unique_fields)
        print(json.dumps(submission_inputs(Path(sys.argv[2]), settings, sys.argv[3])))
    elif sys.argv[1] == "recovery-inputs":
        print(json.dumps(recovery_inputs(sys.stdin.read())))
    elif sys.argv[1] == "recover" and len(sys.argv) in (3, 4):
        print(json.dumps(recovered(sys.stdin.read(), *sys.argv[2:])))
    else:
        raise SystemExit("expected burst URL, submission-inputs STATE PUBLIC_KEY, recovery-inputs or recover HISTORY [EXPECTED_PATH]")
