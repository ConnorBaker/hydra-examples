"""Platform-independent acceptance checks for the two installed jobsets.

request(path, payload) checks gateway_status and returns decoded JSON (GET
if payload is None). Confirm the registration against the retained trigger,
never a run listing or .latest, even after successful polling.
"""
import json
import re
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request

# Fixed by the public exampleSpec, not by a range supplied in a saved profile.
DEMO_RANGES = {"a": {"authority": "lane-a", "first": 1, "last": 1000},
               "b": {"authority": "lane-b", "first": 1001, "last": 2000}}


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def unique_fields(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON field")
    return obj


def decode(raw):
    """External input is UTF-8 JSON; reject duplicate keys before routing."""
    if not isinstance(raw, (str, bytes, bytearray)):
        raise ValueError("expected JSON text")
    try:
        return json.loads(raw if isinstance(raw, str) else raw.decode(), object_pairs_hook=unique_fields)
    except AssertionError as error:
        raise ValueError("duplicate JSON field") from error


def check_wire(wire):
    if not isinstance(wire, str) or not re.fullmatch("[0-9a-f]{64}", wire):
        raise ValueError("invalid installation")


def check_trigger(message, wire):
    """The lane belongs to the HTTP route or queue envelope, never the trigger."""
    check_wire(wire)
    if not (isinstance(message, dict) and set(message) == {"triggerId", "force"}
            and type(message["force"]) is bool and isinstance(message["triggerId"], str)
            and re.fullmatch(f"v2-{wire}-[A-Za-z0-9_-]{{1,32}}", message["triggerId"])):
        raise ValueError("invalid trigger or wrong history")


def _valid_name(name):
    return (isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9+._?=-]{1,211}", name)
            and name.partition("-")[0] not in (".", ".."))


def store_name(path):
    """Return the name of an exact Nix store root, not a selector or subpath."""
    if not isinstance(path, str):
        return None
    root = re.fullmatch(r"/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-(.{1,211})", path)
    if not root or not _valid_name(root[1]):
        return None
    return root[1]


def _workload():
    # The Nix package, not an environment variable, selects the installation.
    # runner.py itself may be a linkFarm symlink. A broken policy is not stock.
    path = Path(__file__).with_name("workload.json")
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    w = decode(path.read_bytes())

    def identifier(value):
        return isinstance(value, str) and re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]*", value)

    require(isinstance(w, dict) and set(w) == {"version", "project", "selection", "jobs", "inputs", "directory"}
            and type(w["version"]) is int and w["version"] == 1 and identifier(w["project"])
            and store_name(w["directory"]) == "hydra-fleet-jobs", "invalid packaged workload")
    selection = w["selection"]
    require(isinstance(selection, dict) and set(selection) == {"name", "output"} and selection["output"] == "out"
            and isinstance(selection["name"], list) and selection["name"] and all(map(identifier, selection["name"])),
            "invalid workload selection")
    jobs, inputs = w["jobs"], w["inputs"]
    require(all(isinstance(data, dict) and data.keys() == DEMO_RANGES.keys() for data in (jobs, inputs)),
            "expected both workload lanes")
    for lane, job in jobs.items():
        source = store_name(inputs[lane])
        require(isinstance(job, dict) and set(job) == {"label", "name", "cpu"} and identifier(job["label"])
                and type(job["cpu"]) is int and 0 < job["cpu"] < 2**63
                and _valid_name(job["name"]) and not job["name"].endswith(".drv")
                and source and not source.endswith(".drv") and inputs[lane] != w["directory"],
                f"invalid workload lane {lane}")
    require(all(jobs["a"][key] != jobs["b"][key] for key in ("label", "name")) and inputs["a"] != inputs["b"],
            "expected distinct workload jobs and inputs")
    return w


WORKLOAD = _workload()
PROJECT = WORKLOAD["project"] if WORKLOAD else "demo"
SELECTION = WORKLOAD["selection"] if WORKLOAD else {"name": ["ci", "job"], "output": "out"}


def output_name(lane):
    return WORKLOAD["jobs"][lane]["name"] if WORKLOAD else "hydra-fleet-" + lane


def same(left, right):
    # JSON booleans, floats and integer IDs must not compare interchangeably.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def check_workload(bindings):
    require(isinstance(bindings, dict) and "site" not in bindings
            and ("workload" not in bindings if WORKLOAD is None else same(bindings.get("workload"), WORKLOAD)),
            "different installation workload")


def check_job(lane, queue):
    rule = queue.get("rule")
    cpu = WORKLOAD["jobs"][lane]["cpu"] if WORKLOAD else 4
    require(isinstance(rule, dict) and rule.get("profile") == "lane-" + lane
            and all(rule.get(k) == v for k, v in SELECTION.items())
            and same(queue["evaluator"].get("resourceLimits"), [{"name": "cpu", "maximum": cpu}]),
            f"{lane}: different workload selection, profile or CPU limit")


def gateway_status(path):
    """Only submission returns Accepted. The exact lookup is a read-only POST."""
    return 202 if path.endswith("/trigger") else 200


class UnexpectedStatus(AssertionError):
    def __init__(self, path, status, body):
        super().__init__(f"{path}: unexpected status {status}")
        self.status, self.body = status, body


def gateway_reply(path, status, body):
    if status != gateway_status(path):
        raise UnexpectedStatus(path, status, body)
    return json.loads(body, object_pairs_hook=unique_fields)


# Only parse stdout after curl (and its enclosing transport) succeeded.
CURL_STATUS = r"--write-out '\n%{http_code}'"


def curl_reply(path, output):
    body, sep, status = output.rstrip("\r\n").rpartition("\n")
    require(sep and re.fullmatch("[0-9]{3}", status), "missing curl HTTP status")
    return gateway_reply(path, int(status), body)


class RejectRedirects(HTTPRedirectHandler):
    # A redirect can turn a lookup POST into an unrelated successful GET.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_request(opener, base_url, path, payload, *, timeout):
    data = None if payload is None else json.dumps(payload).encode()
    req = Request(base_url + path, data=data, headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=timeout) as response:
        status, body = response.status, response.read()
    return gateway_reply(path, status, body)


def durable_epoch(value):
    # Hydra's freshEpoch true prefixes the decimal value of 16 random bytes.
    return (isinstance(value, str) and re.fullmatch(r"2(0|[1-9][0-9]{0,38})", value)
            and int(value[1:]) < 2**128)


def demo_run_id(lane, value):
    bounds = DEMO_RANGES[lane]
    return type(value) is int and bounds["first"] <= value <= bounds["last"]


def canary_triggers(intent, handles, complete=None):
    """Validate the VM canary's write-once evidence in publication order."""
    require(isinstance(intent, dict) and set(intent) == {"wireHistory", "nonce"}
            and isinstance(intent["wireHistory"], str) and re.fullmatch("[0-9a-f]{64}", intent["wireHistory"])
            and isinstance(intent["nonce"], str) and re.fullmatch("[0-9a-f]{20}", intent["nonce"]),
            "invalid canary intent")
    wire = intent["wireHistory"]
    triggers = {lane: f"v2-{wire}-canary-{lane}-{intent['nonce']}" for lane in "ab"}
    require(handles.keys() in (set(), {"a"}, triggers.keys()), "missing earlier canary witness")
    if complete is not None:
        require(isinstance(complete, dict) and set(complete) == {"wireHistory", "runs"}
                and complete["wireHistory"] == wire and isinstance(complete["runs"], dict)
                and complete["runs"].keys() == handles.keys() == triggers.keys(),
                "expected the completed pair from this canary")
    for lane, handle in handles.items():
        error = f"{lane}: different trigger, historical handle or {PROJECT} output"
        require(isinstance(handle, dict) and set(handle) == {"triggerId", "epoch", "runId", "force"}
                and handle["triggerId"] == triggers[lane] and handle["force"] is True
                and durable_epoch(handle["epoch"]) and demo_run_id(lane, handle["runId"]), error)
        if complete is not None:
            run = complete["runs"][lane]
            require(isinstance(run, dict) and store_name(run.get("path")) == output_name(lane)
                    and demo_run_id(lane, run.get("runId")) and run.get("force") is True
                    and run == dict(handle, path=run["path"]), error)
    return triggers


def receipt_handle(reply, *, replay):
    """Both POST routes return a durable handle; queue deliveries can be fresh or replayed."""
    require(isinstance(reply, dict) and set(reply) == {"accepted", "durable", "replayed", "runId", "epoch"}
            and reply["accepted"] is True and reply["durable"] is True
            and type(reply["replayed"]) is bool and (replay is None or reply["replayed"] is replay)
            and type(reply["runId"]) is int and 0 < reply["runId"] < 2**64
            and durable_epoch(reply["epoch"]),
            "unexpected receipt")
    return reply["epoch"], reply["runId"]


class DemoRun:
    def __init__(self, request, lane, trigger_id, force=False, *, expect_replay=False, lookup_only=False):
        require(isinstance(lane, str) and lane in DEMO_RANGES and isinstance(trigger_id, str) and trigger_id.strip()
                and type(force) is bool and type(expect_replay) is bool and type(lookup_only) is bool,
                f"invalid {PROJECT} trigger")
        self.request = request
        self.lane = lane
        self.trigger_id = trigger_id
        self._force = force
        self.base = f"/api/v1/jobsets/{PROJECT}/{lane}"
        self.epoch, self.run_id = self._lookup() if lookup_only else self._submit(expect_replay)
        require(demo_run_id(lane, self.run_id), f"{trigger_id}: run outside {PROJECT}/{lane} allocation")
        if not lookup_only:
            self.check_lookup()
        self.output = None

    @property
    def payload(self):
        # Queue envelopes and transport callbacks must not mutate a retry.
        return {"triggerId": self.trigger_id, "force": self._force}

    def _submit(self, replay):
        reply = self.request(self.base + "/trigger", self.payload)
        return receipt_handle(reply, replay=replay)

    def _lookup(self):
        return receipt_handle(self.request(self.base + "/trigger/lookup", self.payload), replay=True)

    def check_lookup(self):
        require(self._lookup() == (self.epoch, self.run_id),
                f"{self.trigger_id}: lookup changed run identity")

    def _check_lane(self, body):
        require(isinstance(body, dict) and body.get("project") == PROJECT and body.get("name") == self.lane,
                f"{self.trigger_id}: wrong project or jobset")

    def replay(self):
        require(self._submit(True) == (self.epoch, self.run_id),
                f"{self.trigger_id}: replay changed run identity")
        self.check_lookup()

    def read(self):
        record = self.request(f"{self.base}/runs/{self.epoch}/{self.run_id}", None)
        self._check_lane(record)
        run = record.get("run")
        require(record.get("epoch") == self.epoch and isinstance(run, dict)
                and type(run.get("id")) is int and run["id"] == self.run_id,
                f"{self.trigger_id}: response for a different epoch or run")
        require(record.get("selections") == [SELECTION],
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
                name = store_name(path)
                require(name, f"{self.trigger_id}: invalid output path")
                if WORKLOAD is not None:
                    require(name == output_name(self.lane), f"{self.trigger_id}: wrong workload output")
                self.output = path
                return path
            require(time.monotonic() < deadline, f"{self.trigger_id}: timed out: {run}")
            time.sleep(2)

    def recover(self, receiver):
        require(self.output is not None, "no successful build to recover")
        result = receiver(self.lane, self.trigger_id)
        require(self.output == result, f"{self.trigger_id}: recovered {result} instead of {self.output}")


# Only strip kubectl attach/cleanup messages. Another issuer result may
# be plain text (e.g. "skipped"), not necessarily a second JSON object.
_KUBECTL_NOTICE = re.compile(
    r"warning: attaching"
    r"|warning: couldn't attach to pod/[a-z0-9.-]+, falling back to streaming logs: [^{}]+"
    r"|All commands and output from this session will be recorded in container logs, "
    r"including credentials and sensitive information passed through the command line\."
    r"|If you don't see a command prompt, try pressing enter\."
    r'|pod(?: "[a-z0-9.-]+"|/[a-z0-9.-]+)? deleted(?: from [a-z0-9.-]+ namespace)?')


def confirmed_recovery(log, **binding):
    """kubectl can mix attach diagnostics with the issuer's one-line JSON."""
    lines = [line for line in map(str.strip, log.splitlines()) if line and not _KUBECTL_NOTICE.fullmatch(line)]
    require(len(lines) == 1 and lines[0].startswith("{"), "expected exactly one recovery receipt")
    receipt = json.loads(lines[0], object_pairs_hook=unique_fields)
    confirmed_reference(receipt, **binding)
    return receipt


def confirmed_reference(receipt, *, history=None, directory=None, destination=None):
    """Validate one decoded confirmation and return its retention handle."""
    require(isinstance(receipt, dict)
            and set(receipt) == {"status", "path", "narHash", "narSize", "closureSha256", "reference"},
            "unexpected issuer result or missing artifact evidence")
    size = receipt["narSize"]
    require(store_name(receipt["path"]), "invalid recovered store name")
    require(receipt["status"] == "confirmed"
            and type(size) is int and size > 0 and isinstance(receipt["narHash"], str)
            and re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", receipt["narHash"])
            and isinstance(receipt["closureSha256"], str)
            and re.fullmatch(r"[a-f0-9]{64}", receipt["closureSha256"])
            and isinstance(receipt["reference"], str), "unconfirmed recovery or missing artifact evidence")
    reference = json.loads(receipt["reference"], object_pairs_hook=unique_fields)
    require(isinstance(reference, dict) and set(reference) == {"identity", "directory", "destination", "key"}
            and all(isinstance(value, str) and value for value in reference.values())
            and reference["directory"].startswith("/") and re.fullmatch(r"[a-f0-9]{64}", reference["identity"]),
            "invalid retention reference")
    # Grouped realizations use the upper half of UInt64. Generation is
    # UInt64 too, but assignment is a Nat, bounded here only by key length.
    key = reference["key"]
    match = len(key) <= 128 and re.fullmatch(
        r"published-([a-f0-9]{64})-([1-9][0-9]{0,19})-(0|[1-9][0-9]{0,19})-(0|[1-9][0-9]*)", key)
    if not match or not 2**63 <= int(match[2]) < 2**64 or int(match[3]) >= 2**64:
        raise AssertionError("invalid published key")
    if history is not None or directory is not None or destination is not None:
        require(match[1] == history and reference["directory"] == directory and reference["destination"] == destination,
                "wrong recovery registry or history")
    return reference
