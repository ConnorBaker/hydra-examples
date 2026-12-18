"""Regression checks for the scaler, storage, and queue bindings."""

import json
import unittest

from configuration import PLANNER, PLANNER_HOST, PLANNER_PORT, activation, builders, configuration, coordinator, foundation, planner
from runtime import EVALUATOR_NAMES, WORKER_NAMES, source_arguments


class FleetConfigurationTest(unittest.TestCase):
    def setUp(self):
        self.image = "example.com/hydra@sha256:" + "0" * 64
        self.pins = {"history": "a" * 32, "scope": "b" * 64}
        self.authorities = ["hydra-journal-v1:" + digit * 64 for digit in "ab"]
        self.endpoints = dict(zip(("queue", *WORKER_NAMES),
                                  (f"10.0.0.{i}" for i in range(1, 4)), strict=True))

    def test_queue_matches_realization_and_evaluation_routes(self):
        data = configuration(self.endpoints, self.authorities, source_arguments("/nix/store/source"))
        queue, gateway = data["queue.json"], data["gateway.json"]
        named = gateway["remote"]["namedQueue"]
        self.assertEqual(queue["remotePlanner"], {
            "host": PLANNER_HOST, "port": PLANNER_PORT, "timeoutMs": 10000,
        })
        self.assertEqual(queue["resourceLimits"], named["resourceLimits"])
        self.assertEqual(queue["realizationWorkers"], named["resultWorkers"])
        self.assertEqual({r["authority"] for r in queue["evaluators"]}, set(self.authorities))
        self.assertEqual([r["host"] for r in queue["evaluators"]],
                         [f"{name}.hydra-fleet.svc.cluster.local" for name in EVALUATOR_NAMES])
        self.assertTrue(all(job["evaluationArgs"][-2:] == ["--eval-store", "daemon"] for job in gateway["jobsets"]))
        realizations = queue["materialization"]["selections"]
        self.assertEqual(len(realizations), 4)
        for rule in realizations:
            self.assertEqual({p["claimant"] for p in rule["placements"]}, {"19", "20"})
        coord = coordinator(self.image, data)
        self.assertEqual(len(coord), 2)
        probe = coord[1]["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]
        self.assertEqual(probe, {"httpGet": {"path": "/api/v1/ready", "port": 8080}})

    def test_scaler_ownership_and_storage(self):
        objects = foundation(self.image, ["zone-a", "zone-b"], "test-cluster")
        claims = [obj for obj in objects if obj["kind"] == "PersistentVolumeClaim"]
        self.assertEqual(len(claims), 3)
        self.assertTrue(all(obj["spec"]["accessModes"] == ["ReadWriteOncePod"] for obj in claims))
        deployed = builders(self.image, self.pins, self.endpoints["queue"], "bucket", "us-east-2")
        workers = [obj for obj in deployed if obj["kind"] == "Deployment"]
        self.assertEqual([d["spec"]["replicas"] for d in workers], [1, 0])
        for worker in workers:
            template = worker["spec"]["template"]
            self.assertEqual(template["metadata"]["annotations"]["cluster-autoscaler.kubernetes.io/safe-to-evict"], "false")
            self.assertEqual(worker["metadata"]["annotations"]["hydra.io/scope"], self.pins["scope"])
            entry = template["spec"]["containers"][0]["env"][0]
            self.assertEqual(entry["valueFrom"]["fieldRef"]["fieldPath"], "metadata.uid")
        pool = json.loads(activation(self.pins, ["one", "two"])["data"]["pool.json"])
        self.assertEqual([x["uid"] for x in pool["workers"]], ["one", "two"])
        self.assertEqual([x["baseline"] for x in pool["workers"]], [True, False])

    def test_all_builders_can_start_cold(self):
        configured = builders(self.image, self.pins, "10.0.0.1", "test", "us-east-2", warm_workers=())
        deployments = [obj for obj in configured if obj["kind"] == "Deployment"]
        self.assertEqual([obj["spec"]["replicas"] for obj in deployments], [0, 0])
        pool = json.loads(activation(self.pins, ["uid-a", "uid-b"], warm_workers=())["data"]["pool.json"])
        self.assertEqual([item["baseline"] for item in pool["workers"]], [False, False])

    def test_planner_has_an_independent_stateless_rollout(self):
        foundation_objects = foundation(self.image, ["zone-a", "zone-b"], "test-cluster")
        endpoint = next(obj for obj in foundation_objects if obj["kind"] == "Service" and
                        obj["metadata"]["name"] == PLANNER)
        deployment, disruption = planner(self.image)
        pod = deployment["spec"]["template"]
        self.assertEqual(endpoint["spec"]["selector"], pod["metadata"]["labels"])
        self.assertEqual(endpoint["spec"]["ports"][0]["targetPort"], PLANNER_PORT)
        self.assertEqual(deployment["spec"]["replicas"], 2)
        self.assertEqual(disruption["spec"]["minAvailable"], 1)
        self.assertEqual(pod["spec"]["volumes"], [{"name": "tmp", "emptyDir": {}}])
        self.assertEqual(pod["spec"]["containers"][0]["readinessProbe"], {"grpc": {"port": PLANNER_PORT}})


if __name__ == "__main__":
    unittest.main()
