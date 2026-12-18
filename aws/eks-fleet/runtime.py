"""Package entry points for the EKS fleet, also used by the deployment client."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

STATE = Path("/var/lib/hydra")
ROOTS = Path("/var/lib/hydra-nix")
CONFIG = Path("/etc/hydra")
ACTIVATION = Path("/etc/hydra-pool/pool.json")
STORE = "daemon?real=/host/nix/store"
BIND = "0.0.0.0"
PROFILES = ("a", "b")
CLAIMANTS = ("19", "20")
EVAL_CLAIMANTS = ("7", "8")
WORKER_NAMES = ("worker-a", "worker-b")
EVALUATOR_NAMES = ("eval-a", "eval-b")
AUTHORITY_PORTS = (50075, 50076)


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def source_arguments(directory):
    return {
        lane: {
            "source": str(Path(directory) / f"{lane}.nix"),
            # Iets accepts the bare local daemon socket here. The realization
            # client separately uses STORE to see the physical host store.
            "evaluationArgs": ["--impure", "--workers", "1", "--force-recurse", "--eval-store", "daemon"],
        }
        for lane in PROFILES
    }


def run(*arguments, capture=False):
    return subprocess.run(
        arguments, check=True, text=True, stdout=subprocess.PIPE if capture else None
    ).stdout


def replace(*arguments):
    os.execvp(arguments[0], arguments)


def prepare_store():
    socket = Path("/nix/var/nix/daemon-socket/socket")
    deadline = time.monotonic() + 600
    while not socket.is_socket():
        if time.monotonic() >= deadline:
            raise RuntimeError("Host Nix daemon socket did not appear. Check EC2 cloud-init.")
        time.sleep(2)
    inputs = [os.environ["HYDRA_INPUTS_BASH"], os.environ["HYDRA_INPUTS_COREUTILS"]]
    if run("nix-store", "--store", STORE, "--check-validity", "--print-invalid", *inputs, capture=True).strip():
        run("nix", "copy", "--from", "https://cache.nixos.org", "--to", STORE, *inputs)
    for lane, profile in source_arguments(os.environ["HYDRA_JOB_SOURCES"]).items():
        run("nix-instantiate", "--store", STORE, "--impure", "--add-root", str(ROOTS / f"hydra-{lane}.drv"),
            profile["source"], "-A", "ci.job")


def evaluator():
    config = {
        "journal": str(STATE / "reports.sqlite"),
        "iets": "/bin/iets",
        "sqlite": "/bin/sqlite3",
        "profiles": [
            profile | {"key": lane}
            for lane, profile in source_arguments(os.environ["HYDRA_JOB_SOURCES"]).items()
        ],
    }
    settings = Path("/tmp/evaluator.json")
    identity = STATE / "authority.json"
    if not identity.exists():
        if Path(config["journal"]).exists():
            raise RuntimeError("Existing evaluator journal has no saved authority. Restore its authority.")
        write_json(settings, config)
        authority = run("hydra-evaluator-worker", "--provision-journal", str(settings), capture=True).strip()
        if not re.fullmatch(r"hydra-journal-v1:[0-9a-f]{64}", authority):
            raise RuntimeError("Evaluator did not return a 32-byte authority.")
        write_json(identity, authority)
    elif not Path(config["journal"]).exists():
        raise RuntimeError("Evaluator authority exists but its original journal is missing.")
    write_json(settings, config | {"prelaunchAuthority": read_json(identity)})
    replace("hydra-evaluator-worker", str(settings), f"{BIND}:20060")


def provision_queue():
    configuration = CONFIG / "queue.json"
    pins_file = STATE / "pins.json"
    queue = read_json(configuration)
    local_ledger = Path(queue["ledger"])
    registry = Path(queue["registrations"])
    if pins_file.exists() or ACTIVATION.exists():
        if not local_ledger.exists() or not registry.exists():
            raise RuntimeError("The original queue ledger or registration database is missing.")
    elif not local_ledger.exists() or not registry.exists():
        if local_ledger.exists() != registry.exists():
            raise RuntimeError("Incomplete queue history. Restore both databases.")
        # A new queue has no work or offers. The first pass creates both databases.
        bootstrap = Path("/tmp/bootstrap-queue.json")
        write_json(bootstrap, {k: v for k, v in queue.items() if k != "remotePlanner"})
        run("hydra-scheduler", "reconcile", str(bootstrap), "--once")
    pins = json.loads(run("hydra-scheduler", "named-pins", str(configuration), capture=True))
    if ACTIVATION.exists():
        active = read_json(ACTIVATION)
        if any(active[k] != pins[k] for k in ("history", "scope")):
            raise RuntimeError("Observed ledger pins differ from the activated fleet.")
    if pins_file.exists() and read_json(pins_file) != pins:
        raise RuntimeError("Observed queue pins differ from the original history.")
    # Bind only the safety-critical history, limits, authorities and selections;
    # transport timeouts and planner DNS can roll without migrating the queue.
    gateway = read_json(CONFIG / "gateway.json")
    safety_contract = {
        "pool": queue["pool"],
        "resourceLimits": queue["resourceLimits"],
        "evaluationScopes": queue["evaluationScopes"],
        "evaluatorAuthorities": [e["authority"] for e in queue["evaluators"]],
        "materialization": queue["materialization"],
        "jobsets": [{"project": j["project"], "name": j["name"], "selections": j["selections"]}
                    for j in gateway["jobsets"]],
        "profiles": gateway["remote"]["profiles"],
    }
    fingerprint = hashlib.sha256(json.dumps(safety_contract, sort_keys=True).encode()).hexdigest()
    contract = STATE / "fleet-contract.json"
    if contract.exists() and read_json(contract) != fingerprint:
        raise RuntimeError("Changed queue configuration requires an operator-managed migration.")
    write_json(contract, fingerprint)
    write_json(pins_file, pins)


def kubeconfig():
    volume = "/var/run/hydra-kubernetes"
    write_json("/tmp/kubeconfig.json", {
        "apiVersion": "v1", "kind": "Config", "current-context": "hydra",
        "clusters": [{"name": "local", "cluster": {
            "server": "https://kubernetes.default.svc",
            "certificate-authority": f"{volume}/ca.crt",
        }}],
        "contexts": [{"name": "hydra", "context": {
            "cluster": "local", "user": "hydra", "namespace": "hydra-fleet",
        }}],
        "users": [{"name": "hydra", "user": {"tokenFile": f"{volume}/token"}}],
    })


def supervise(commands):
    children = []

    def terminate(_number, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        for command in commands:
            children.append(subprocess.Popen(command))
        while True:
            for child in children:
                if child.poll() is not None:
                    raise RuntimeError(f"{child.args[0:2]} exited with {child.returncode}")
            time.sleep(1)
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=5)
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def control():
    provision_queue()
    while not ACTIVATION.exists():
        time.sleep(2)
    provision_queue()
    kubeconfig()
    pins = read_json(STATE / "pins.json")
    queue = read_json(CONFIG / "queue.json")
    authorities = []
    for claimant, port in zip(CLAIMANTS, AUTHORITY_PORTS, strict=True):
        path = f"/tmp/authority-{claimant}.json"
        write_json(path, pins | {"warmPool": True, "ledger": {
            "backend": "named-sqlite", "database": queue["ledger"], "executable": "/bin/sqlite3",
            "pool": queue["pool"], "resourceLimits": queue["resourceLimits"],
            "claimant": claimant, "durableLaunches": True,
        }})
        authorities.append(["hydra-realization-worker", "--serve-named-authority", path, f"{BIND}:{port}"])
    supervise([
        *authorities,
        ["hydra-scheduler", "warm-pool", str(ACTIVATION)],
        ["hydra-scheduler", "reconcile", str(CONFIG / "queue.json")],
        ["hydra-scheduler", "execute-evaluations", str(CONFIG / "queue.json")],
        ["hydra-scheduler", "execute-realizations", str(CONFIG / "queue.json")],
        ["hydra-web-gateway", str(CONFIG / "gateway.json"), "8089"],
        ["socat", "TCP-LISTEN:8080,bind=0.0.0.0,reuseaddr,fork", "TCP:127.0.0.1:8089"],
    ])


def worker():
    replace("hydra-realization-worker", str(CONFIG / "worker.json"), f"{BIND}:20070")


if __name__ == "__main__":
    {
        "prepare-store": prepare_store,
        "evaluator": evaluator,
        "control": control,
        "worker": worker,
        "sources": lambda: print(json.dumps(source_arguments(os.environ["HYDRA_JOB_SOURCES"]))),
    }[sys.argv[1]]()
