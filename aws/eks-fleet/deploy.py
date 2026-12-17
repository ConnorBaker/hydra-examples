#!/usr/bin/env python3
"""Install or verify the pinned EKS fleet against a specific Terraform cluster."""

import argparse
import hashlib
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.error import URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from configuration import (
    EVALUATOR_NAMES, NAMESPACE, PLANNER, QUEUE, WORKER_NAMES, activation, builders,
    configuration, coordinator, foundation, planner,
)

REPO = Path(__file__).resolve().parents[2]
CHART = "https://github.com/kubernetes/autoscaler/releases/download/cluster-autoscaler-chart-9.61.0/cluster-autoscaler-9.61.0.tgz"
CHART_DIGEST = "53a7e45c346626b9d0ff026f3aca9835b67f5abf95afbb9ef1318027ed528779"


def run(*args, input_text=None):
    return subprocess.run(args, cwd=REPO, input=input_text, capture_output=True, text=True, check=True).stdout


def check(*args):
    subprocess.run(args, cwd=REPO, check=True)


def wait_for(predicate, message, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = predicate()
        if result:
            return result
        time.sleep(3)
    raise RuntimeError(message)


class Cluster:
    def __init__(self, context):
        if run("tofu", "-chdir=aws", "workspace", "show").strip() != "eks-fleet":
            raise RuntimeError("Select the eks-fleet Terraform workspace first.")
        self.settings = json.loads(run("tofu", "-chdir=aws", "output", "-json", "eks_fleet"))
        self.worker_capacity = self.settings.get("worker_capacity")
        if not self.worker_capacity or set(self.worker_capacity) != set(WORKER_NAMES):
            raise RuntimeError("Apply the fleet Terraform configuration to publish the worker capacity settings.")
        self.context = context
        self.kubectl = ("kubectl", "--context", context, "-n", NAMESPACE)
        config = json.loads(run(*self.kubectl, "config", "view", "--minify", "-o", "json"))
        if config["clusters"][0]["cluster"]["server"] != self.settings["endpoint"]:
            raise RuntimeError("The Kubernetes context must point to the Terraform cluster.")

    def get(self, kind, name=None, *flags):
        args = [kind, *([name] if name else []), *flags]
        raw = run(*self.kubectl, "get", *args, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw else None

    def exec_json(self, pod, *command):
        return json.loads(run(*self.kubectl, "exec", pod, "--", *command))

    def create_once(self, objects):
        for obj in objects:
            meta = obj["metadata"]
            serialized = json.dumps(obj, sort_keys=True)
            expected = hashlib.sha256(serialized.encode()).hexdigest()
            annotations = meta.setdefault("annotations", {})
            annotations["hydra.io/install-sha256"] = expected
            current = self.get(obj["kind"], meta["name"])
            if current:
                existing = current["metadata"].get("annotations", {})
                if existing.get("hydra.io/install-sha256") != expected:
                    raise RuntimeError(f"{obj['kind']}/{meta['name']} differs from this installation.")
                continue
            print(run(*self.kubectl, "create", "-f", "-", input_text=json.dumps(obj)).strip())

    def rollout(self, kind, name, seconds=900):
        check(*self.kubectl, "rollout", "status", f"{kind}/{name}", f"--timeout={seconds}s")

    def install_autoscaler(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "cluster-autoscaler.tgz"
            check("curl", "-fsSL", CHART, "-o", str(archive))
            if hashlib.sha256(archive.read_bytes()).hexdigest() != CHART_DIGEST:
                raise RuntimeError("Cluster Autoscaler chart checksum differs from the pinned release.")
            check("helm", "--kube-context", self.context, "-n", "kube-system", "upgrade", "--install",
                  "hydra-node-autoscaler", str(archive),
                  "--set-string", f"autoDiscovery.clusterName={self.settings['cluster']}",
                  "--set-string", f"awsRegion={self.settings['region']}",
                  "--set-string", "rbac.serviceAccount.name=hydra-node-autoscaler",
                  "--set-string", "cloudProvider=aws",
                  "--set-string", "autoDiscovery.tags[0]=k8s.io/cluster-autoscaler/enabled",
                  "--set-string", f"autoDiscovery.tags[1]=k8s.io/cluster-autoscaler/{self.settings['cluster']}",
                  "--set-string", "autoDiscovery.tags[2]=HydraBuilderGroup",
                  "--set-string", "extraArgs.scale-down-unneeded-time=2m", "--wait", "--timeout=5m")

    def install(self, image, signing_key):
        repository = self.settings["repository"]
        if not re.fullmatch(re.escape(repository) + r"@sha256:[0-9a-f]{64}", image):
            raise RuntimeError("Use an immutable digest from this stack's ECR repository.")
        self.create_once(foundation(image, self.settings["zones"], self.settings["cluster"]) + planner(image))
        secret = json.loads(run(*self.kubectl, "create", "secret", "generic", "hydra-cache-key",
                                f"--from-file=signing-key={signing_key}", "--dry-run=client", "-o", "json"))
        secret["immutable"] = True
        self.create_once([secret])
        self.install_autoscaler()
        self.rollout("deployment", PLANNER)
        for evaluator in EVALUATOR_NAMES:
            self.rollout("statefulset", evaluator)
        authorities = [
            self.exec_json(f"{name}-0", "cat", "/var/lib/hydra/authority.json") for name in EVALUATOR_NAMES
        ]
        if len(set(authorities)) != len(EVALUATOR_NAMES):
            raise RuntimeError("Evaluator journals must have distinct authorities.")
        sources = [
            self.exec_json(f"{name}-0", "/bin/hydra-fleet", "sources") for name in EVALUATOR_NAMES
        ]
        if sources[0] != sources[1]:
            raise RuntimeError("The evaluator Pods carry different job sources.")
        endpoints = {
            name: str(IPv4Address(self.get("service", name)["spec"]["clusterIP"]))
            for name in (QUEUE, PLANNER, *WORKER_NAMES, *EVALUATOR_NAMES)
        }
        self.create_once(coordinator(image, configuration(endpoints, authorities, sources[0])))

        def pins_ready():
            try:
                return self.exec_json("queue-0", "cat", "/var/lib/hydra/pins.json")
            except subprocess.CalledProcessError:
                return None

        pins = wait_for(pins_ready, "Queue did not provision its original pins.", 300)
        if set(pins) != {"scope", "history"} or not all(re.fullmatch(r"[0-9a-f]+", pin) for pin in pins.values()):
            raise RuntimeError("Invalid pins returned by the installed scheduler.")
        warm_workers = tuple(name for name in WORKER_NAMES if self.worker_capacity[name]["min_size"])
        self.create_once(builders(image, pins, endpoints[QUEUE], self.settings["cache_bucket"], self.settings["region"],
                                  warm_workers=warm_workers))
        uids = [self.get("deployment", name)["metadata"]["uid"] for name in WORKER_NAMES]
        self.create_once([activation(pins, uids, warm_workers=warm_workers)])
        self.rollout("statefulset", QUEUE)
        for name in warm_workers:
            self.rollout("deployment", name)

    def smoke(self, signing_key, port):
        def nodes(name):
            found = self.get("nodes", None, "-l", f"hydra.io/builder={name}")["items"]
            expected = self.worker_capacity[name]["capacity_type"]
            for node in found:
                if node["metadata"]["labels"].get("eks.amazonaws.com/capacityType") != expected:
                    raise RuntimeError(f"Node for {name} does not report the expected capacity type {expected}.")
            return found

        def replicas(name):
            return self.get("deployment", name)["spec"]["replicas"]

        cold_workers = [name for name in WORKER_NAMES if not self.worker_capacity[name]["min_size"]]
        if any(replicas(name) or nodes(name) for name in cold_workers):
            raise RuntimeError("Start the smoke test with all elastic Pods and their nodes at zero.")
        tunnel = subprocess.Popen((*self.kubectl, "port-forward", f"service/{QUEUE}", f"{port}:8080"))
        base = f"http://127.0.0.1:{port}/api/v1/jobsets"

        def json_request(path="", data=None):
            request = Request(f"{base}{path}", data, headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=10) as response:
                return json.load(response)

        def api_ready():
            if tunnel.poll() is not None:
                raise RuntimeError("kubectl port-forward exited.")
            try:
                return json_request()
            except URLError:
                return None

        try:
            wait_for(api_ready, "The private jobset API did not become reachable.", 45)
            jobs = ("a", "b")
            receipts = {}
            for name in jobs:
                intent = json.dumps({"triggerId": str(uuid4()), "force": False}).encode()
                receipts[name] = (intent, json_request(f"/demo/{name}/trigger", intent)["runId"])
            scaled = set()

            def observe_scale_out():
                for name in cold_workers:
                    if name not in scaled and replicas(name) and nodes(name):
                        scaled.add(name)
                        print(f"Observed {name} scaling out onto {self.worker_capacity[name]['capacity_type']}.")
                return len(scaled) == len(cold_workers)

            wait_for(observe_scale_out, "Hydra and Cluster Autoscaler did not wake all elastic workers.", 600)

            def done():
                builds = []
                for name, (_, run_id) in receipts.items():
                    latest = json_request(f"/demo/{name}")["jobset"]["latest"]
                    if latest["id"] != run_id:
                        raise RuntimeError("The smoke jobset received another trigger during the test.")
                    if latest["status"] == "failed":
                        raise RuntimeError(f"Build {name} failed: {latest}")
                    if latest["status"] != "succeeded":
                        return None
                    builds.extend(latest["builds"])
                return builds

            builds = wait_for(done, "The two builds did not succeed.", 900)
            outputs = [build["reportedPath"] for build in builds]
            public = run("nix", "key", "convert-secret-to-public", input_text=signing_key.read_text()).strip()
            check("nix", "store", "verify", "--store",
                  f"s3://{self.settings['cache_bucket']}?region={self.settings['region']}",
                  "--option", "trusted-public-keys", public, "--sigs-needed", "1", *outputs)
            for name, (intent, run_id) in receipts.items():
                replay = json_request(f"/demo/{name}/trigger", intent)
                if replay["runId"] != run_id or replay["replayed"] is not True:
                    raise RuntimeError("A completed registration did not replay exactly.")
            wait_for(lambda: all(not replicas(name) for name in cold_workers),
                     "The elastic workers did not drain to zero.", 300)
            wait_for(lambda: all(not nodes(name) for name in cold_workers),
                     "The idle elastic EC2 nodes did not scale to zero.", 720)
            print("Two builds completed, signed S3 outputs verified, and all elastic Pods and nodes returned to zero.")
        finally:
            tunnel.terminate()
            tunnel.wait(timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="Explicit kubeconfig context for the Terraform EKS cluster.")
    commands = parser.add_subparsers(dest="operation", required=True)
    install = commands.add_parser("install")
    install.add_argument("--image", required=True)
    install.add_argument("--signing-key", required=True, type=Path)
    smoke = commands.add_parser("smoke")
    smoke.add_argument("--signing-key", required=True, type=Path)
    smoke.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()
    args.signing_key = args.signing_key.resolve(strict=True)
    cluster = Cluster(args.context)
    if args.operation == "install":
        cluster.install(args.image, args.signing_key)
    else:
        cluster.smoke(args.signing_key, args.port)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        # Omit command arguments, which may include a local signing-key path.
        raise SystemExit((exc.stderr or "CLI command failed.").strip()) from None
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
