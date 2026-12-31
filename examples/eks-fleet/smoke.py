"""Operator adapter for the EKS burst, replay and cold recovery checks."""
import hashlib
import json
import re
import secrets
import sys
from functools import partial
from pathlib import Path
from urllib.request import build_opener

import runner
from runner import (
    DemoRun, RejectRedirects, check_job, check_workload,
    confirmed_recovery, http_request, require, unique_fields,
)


def gateway(base_url):
    return partial(http_request, build_opener(RejectRedirects()), base_url, timeout=15)


def burst(request):
    runs = []
    for lane in ("a", "b"):
        tid = secrets.token_hex(16)
        print(f"{runner.PROJECT}/{lane} trigger={tid}", file=sys.stderr, flush=True)
        runs.append(DemoRun(request, lane, tid))
    for run in runs:
        run.wait(900)
        run.replay()
    require(runs[0].output != runs[1].output, f"expected distinct {runner.PROJECT} outputs")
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
    require("site" not in record and "workload" not in record, "misplaced installation workload")
    check_workload(record.get("bindings", {}))
    receipts = {}
    group = None
    service_file = None
    for lane in ("a", "b"):
        receipt = record["receipt_" + lane]
        q = receipt["managedWarmQueue"]
        require(receipt["project"] == runner.PROJECT and receipt["jobset"] == lane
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
        if runner.WORKLOAD is not None:
            check_job(lane, q)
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
    require("site" not in settings and "workload" not in settings, "unexpected workload in deployment settings")
    receipts = checked_receipts(record)
    if runner.WORKLOAD is None:
        for lane, receipt in receipts.items():
            check_job(lane, receipt["managedWarmQueue"])
    else:
        sources = record.get("sources")
        require(isinstance(sources, dict) and sources.keys() == receipts.keys()
                and all(isinstance(src, dict) and src.get("source") == f"{runner.WORKLOAD['directory']}/{lane}.nix"
                        for lane, src in sources.items()), "different workload sources")
    version = record.get("version")
    require(type(version) is int and version == 2, "expected a version 2 installation record")
    pending = state / "fleet-receipts.pending.json"
    require(not pending.exists() and not pending.is_symlink(), "conflicting pending installation")
    expected = {k: settings[k] for k in ("cluster", "endpoint", "region", "writer", "cache_bucket")}
    expected["cacheKey"] = public_key
    bindings = record.get("bindings")
    require(isinstance(bindings, dict) and bindings.get("nativeCache") == settings.get("cache"),
            "installation and native cache identities differ")
    require(isinstance(bindings, dict) and all(isinstance(v, str) and v and bindings.get(k) == v
                                               for k, v in expected.items()),
            "installation or signing key does not match the saved deployment")
    started, done = (state / ("fleet-roster." + part) for part in ("started", "complete"))
    require(all(p.is_file() and not p.is_symlink() for p in (started, done)), "missing completed roster witnesses")
    intent = started.read_text().removesuffix("\n")
    uid = state / "fleet-roster.uid"
    require(uid.is_file() and not uid.is_symlink(), "missing original roster Pod UID")
    writer = uid.read_text().removesuffix("\n")
    require(re.fullmatch("[a-zA-Z0-9-]+", writer), "invalid roster Pod UID")
    prefix = hashlib.sha256(raw).hexdigest() + ":" + intent + ":" + writer + ":"
    require(re.fullmatch("[0-9a-f]{64}", intent)
            and re.fullmatch(prefix + "[0-9a-f]{64}", done.read_text().removesuffix("\n")),
            "mismatched roster witnesses")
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
        require(record.get("successors") == {"a": "b", "b": "b"},
                "expected both jobsets to use the installed recovery journal")
        receipts["authorities"] = record["authorities"]
    else:
        authorities = [receipts[k]["managedWarmQueue"]["rule"]["authority"] for k in "ab"]
        require(record.get("successors") == {"a": "b", "b": "a"} and record.get("authorities") == authorities
                and len(set(authorities)) == 2
                and all(re.fullmatch("hydra-journal-v1:[0-9a-f]{64}", a) for a in authorities),
                "wrong paired journal bindings")
    return receipts | {"fingerprint": fingerprint}


def recovered(log, history, expected=None, *, lane=None):
    # The issuer checks the trigger, winning grant and signatures. Check the
    # response binding without making recovery depend on a live coordinator.
    receipt = confirmed_recovery(log, history=history, directory="/tmp/recovery", destination="eks-fleet-receiver")
    if runner.WORKLOAD is not None:
        require(lane in ("a", "b") and runner.store_name(receipt["path"]) == runner.output_name(lane),
                "recovered output belongs to a different workload lane")
    if expected is not None:
        require(receipt["path"] == expected, "recovered output differs from the selected build")
    return receipt


if __name__ == "__main__":
    if sys.argv[1] == "burst":
        print(json.dumps(burst(gateway(sys.argv[2]))))
    elif sys.argv[1] == "submission-inputs" and len(sys.argv) == 4:
        settings = json.load(sys.stdin, object_pairs_hook=unique_fields)
        print(json.dumps(submission_inputs(Path(sys.argv[2]), settings, sys.argv[3])))
    elif sys.argv[1] == "recovery-inputs":
        print(json.dumps(recovery_inputs(sys.stdin.read())))
    elif sys.argv[1] == "recover" and len(sys.argv) in (4, 5) and sys.argv[2] in ("a", "b"):
        print(json.dumps(recovered(sys.stdin.read(), *sys.argv[3:], lane=sys.argv[2])))
    else:
        raise SystemExit("expected burst URL, submission-inputs STATE PUBLIC_KEY, recovery-inputs or recover LANE HISTORY [EXPECTED_PATH]")
