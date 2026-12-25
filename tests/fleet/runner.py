"""Platform-independent acceptance checks for the two demo jobsets.

request(path, payload) returns decoded gateway JSON (GET if payload is None).
An accepted remote trigger has an ID but no epoch. Resolve it exactly once;
never sample .latest, even when reading an output after successful polling.
"""
import json
import re
import time


SELECTION = {"name": ["ci", "job"], "output": "out"}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def unique_fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON field")
    return obj


def store_output(path):
    return isinstance(path, str) and re.fullmatch(r"/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[^/\s]+", path)


class DemoRun:
    def __init__(self, request, lane, trigger_id, force=False, *, expect_replay=False):
        self.request = request
        self.lane = lane
        self.trigger_id = trigger_id
        self.payload = {"triggerId": trigger_id, "force": force}
        self.base = f"/api/v1/jobsets/demo/{lane}"
        self.run_id = self._submit(expect_replay)
        self.epoch = self._epoch()
        self.output = None

    def _submit(self, replay):
        reply = self.request(self.base + "/trigger", self.payload.copy())
        rid = reply.get("runId")
        require(reply.get("accepted") is True and reply.get("durable") is True
                and reply.get("replayed") is replay and type(rid) is int and rid > 0,
                f"{self.trigger_id}: unexpected receipt: {reply}")
        return rid

    def _check_lane(self, body):
        require(body.get("project") == "demo" and body.get("name") == self.lane,
                f"{self.trigger_id}: wrong project or jobset")

    def _epoch(self):
        history = self.request(self.base + "/runs", None)
        self._check_lane(history)
        matches = [r["epoch"] for r in history["runs"]
                   if type(r["id"]) is int and r["id"] == self.run_id]
        require(len(matches) == 1 and isinstance(matches[0], str) and re.fullmatch(r"[0-9]+", matches[0]),
                f"{self.trigger_id}: missing or ambiguous epoch for run {self.run_id}")
        return matches[0]

    def replay(self):
        require(self._submit(True) == self.run_id and self._epoch() == self.epoch,
                f"{self.trigger_id}: replay changed run identity")

    def read(self):
        record = self.request(f"{self.base}/runs/{self.epoch}/{self.run_id}", None)
        self._check_lane(record)
        run = record["run"]
        require(record["epoch"] == self.epoch and type(run["id"]) is int and run["id"] == self.run_id,
                f"{self.trigger_id}: response for a different epoch or run")
        require(record["selections"] == [SELECTION],
                f"{self.trigger_id}: unexpected selection")
        return run

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            run = self.read()
            builds = run["builds"]
            evaluation = run["evaluation"]
            statuses = [run["status"], evaluation["status"], *(b["status"] for b in builds)]
            require(not any(s in ("failed", "cancelled") for s in statuses),
                    f"{self.trigger_id}: failed: {run}")
            # Successor evaluations must finish too. A selected build may
            # already have succeeded while the evaluation is still pending.
            ready = run["status"] == evaluation["status"] == "succeeded"
            if ready and len(builds) == 1 and builds[0]["status"] == "succeeded":
                require(builds[0].get("selection") == SELECTION, f"{self.trigger_id}: wrong build selection")
                path = builds[0].get("reportedPath") or ""
                require(store_output(path),
                        f"{self.trigger_id}: invalid output path")
                self.output = path
                return path
            require(time.monotonic() < deadline, f"{self.trigger_id}: timed out: {run}")
            time.sleep(2)

    def recover(self, receiver):
        require(self.output is not None, "no successful build to recover")
        result = receiver(self.lane, self.trigger_id)
        require(self.output == result, f"{self.trigger_id}: recovered {result} instead of {self.output}")


def confirmed_recovery(log):
    """kubectl can mix attach diagnostics with the issuer's one-line JSON."""
    objects = [json.loads(line, object_pairs_hook=unique_fields)
               for line in log.splitlines() if line.lstrip().startswith("{")]
    require(len(objects) == 1, f"expected exactly one recovery receipt, got {len(objects)}")
    receipt = objects[0]
    size = receipt.get("narSize")
    require(receipt.get("status") == "confirmed" and store_output(receipt.get("path"))
            and type(size) is int and size > 0 and isinstance(receipt.get("narHash"), str)
            and re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", receipt["narHash"])
            and isinstance(receipt.get("closureSha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", receipt["closureSha256"])
            and isinstance(receipt.get("reference"), str), "unconfirmed recovery or missing artifact evidence")
    # The retention handle is itself serialized JSON. Never let a second
    # key override the first before the caller compares the receiver binding.
    reference = json.loads(receipt["reference"], object_pairs_hook=unique_fields)
    require(isinstance(reference, dict) and isinstance(reference.get("identity"), str)
            and re.fullmatch(r"[a-f0-9]{64}", reference["identity"]), "invalid retention reference")
    return receipt
