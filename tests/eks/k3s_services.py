"""Install fixed services, measure placement, and recover via the isolated reader."""

from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path
import shlex

from artifacts import RecoveryBook
from fixture import Inputs
from runner import confirmed_recovery

from k3s_cluster import Cluster, PINNED_UIDS
from service_budget import check_clients, check_survivor, service_snapshot, submission_budget


@dataclass(frozen=True, kw_only=True)
class FixedFleet:
    cluster: Cluster
    uids: dict
    initial_clients: dict
    service_limits: tuple
    recoveries: RecoveryBook
    cache_pub: str

    def lose_service_node(self, clients):
        cluster = self.cluster
        kube1, k = cluster.kube1, cluster.k
        # Simulate loss of service capacity, not failure of the Kubernetes API or DNS.
        check_clients(cluster, clients)
        active_services, _ = service_snapshot(cluster)
        assert self.service_limits[0] <= {p['uid'] for p in active_services if p['node'] == 'kube2'}
        kube1.succeed("k3s kubectl cordon kube2")
        kube1.succeed(f"{k} delete pods --field-selector spec.nodeName=kube2 -l app.kubernetes.io/name --wait=true")
        services = ["highs", "eval-a", "eval-b", "scaler", "coordinator", "gateway"]
        if not cluster.external_staging:
            services.append("staging-cache")
        for dep in services:
            cluster.rollout(dep)
        kube1.succeed(f"{k} rollout restart deployment/coordinator")
        cluster.rollout("coordinator")
        check_survivor(cluster, *self.service_limits)
        # Keep kube2 cordoned: the following fresh trigger must still make progress.
        return check_clients(cluster)

    def recover(self, lane, tid):
        cluster = self.cluster
        rec_profile = cluster.kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_PUB={shlex.quote(self.cache_pub)} render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" in f.recoveryConfig {{"
            f" receipt = b.receipt_{lane};"
            f" cacheBucket = \"{cluster.garage_bucket}\";"
            f" region = \"{cluster.garage_region}\";"
            f" cacheEndpoint = \"http://infra:{cluster.garage_port}\";"
            f" compression = \"none\";"
            f" trustedPublicKey = builtins.getEnv \"HYDRA_PUB\";"
            f" directory = \"/tmp/recovery\";"
            f"}}'"
        )
        rec_out = cluster.run_helper(
            f"hydra-recover-{lane}",
            ["recover-cache", tid],
            stdin_data=rec_profile,
            sa="hydra-cache-reader",
            root=True,
            extra_vols=[{
                "name": "s3-reader",
                "secret": {
                    "secretName": "hydra-cache-reader-credentials",
                    "defaultMode": 256,
                    "items": [{"key": "credentials", "path": "credentials"}],
                },
            }],
            extra_mounts=[{"name": "s3-reader", "mountPath": "/run/hydra/s3-reader", "readOnly": True}],
            extra_env=[
                {"name": "AWS_SHARED_CREDENTIALS_FILE", "value": "/run/hydra/s3-reader/credentials"},
                {"name": "AWS_CONFIG_FILE", "value": "/dev/null"},
                {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
            ],
        )
        return self.recoveries.record(lane, tid, confirmed_recovery(rec_out), directory="/tmp/recovery")


def deploy(cluster: Cluster, inputs: Inputs, staging_pub, input_options, cache_pub):
    kube1, k = cluster.kube1, cluster.k
    with cluster.subtest("Apply mkFoundation, verify HiGHS and check staging placement"):
        kube1.succeed(f"k3s kubectl apply -f {inputs.paths['foundation']}")
        cluster.rollout("highs", 120)
        if cluster.external_staging:
            for resource in ("secret/hydra-staging-key", "deployment/staging-cache", "service/staging-cache"):
                assert not kube1.succeed(f"{k} get {resource} --ignore-not-found -o name").strip()
        else:
            cluster.rollout("staging-cache", 60)

    with cluster.subtest("Apply mkEvaluators, mkBuilders (cold 0 replicas), and mkControlPlane"):
        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            f" in f.mkEvaluators {{ image = \"{cluster.fleet_ref}\"; authorities = b.authorities; sources = s; zones = [\"az-a\" \"az-b\"]; }}"
            f"' | k3s kubectl apply -f -"
        )
        cluster.rollout("eval-a", 120)
        cluster.rollout("eval-b", 120)
        eval_a_node = kube1.succeed(f"{k} get pod -l app.kubernetes.io/name=eval-a -o jsonpath='{{.items[0].spec.nodeName}}'").strip()
        eval_b_node = kube1.succeed(f"{k} get pod -l app.kubernetes.io/name=eval-b -o jsonpath='{{.items[0].spec.nodeName}}'").strip()
        assert eval_a_node == "kube1" and eval_b_node == "kube2", (eval_a_node, eval_b_node)

        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_STAGING_PUB={shlex.quote(staging_pub)} render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" in f.mkBuilders {{"
            f" workerImage = \"{cluster.worker_ref}\";"
            f" receiptA = b.receipt_a;"
            f" cacheBucket = \"{cluster.garage_bucket}\";"
            f" region = \"{cluster.garage_region}\";"
            f" cacheEndpoint = \"http://infra:{cluster.garage_port}\";"
            f" compression = \"none\";"
            f" cacheCredentialsSecret = \"hydra-cache-credentials\";"
            f" warmWorkers = [];"
            f" {input_options}"
            f" trustedPublicKeys = [ (builtins.getEnv \"HYDRA_STAGING_PUB\") ];"
            f"}}' > /tmp/builders.json"
        )
        # Interrupt before installing the scaler. The second pass must use
        # the recorded create responses rather than trusting the live names.
        kube1.succeed("install-probe create-workers")
        kube1.succeed(f"mv {PINNED_UIDS} /tmp/uid-backup")
        refusal = kube1.fail("install-probe create-workers 2>&1")
        assert "without the UID record" in refusal, refusal
        kube1.succeed(f"mv /tmp/uid-backup {PINNED_UIDS}", "install-probe create-workers")
        uids = json.loads(kube1.succeed(f"cat {PINNED_UIDS}"))
        assert sorted(uids) == sorted(inputs.data["workerNames"]), uids
        deps = json.loads(kube1.succeed(f"{k} get deploy -l hydra.io/autoscale=true -o json"))
        assert {d["metadata"]["name"]: (d["metadata"]["uid"], d["spec"]["replicas"]) for d in deps["items"]} == {
            name: (uid, 0) for name, uid in uids.items()
        }

        kube1.succeed(
            f"HYDRA_BOOT=/tmp/boot.json HYDRA_SOURCES=/tmp/sources.json render-eks-fleet-manifest '"
            f"let b = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_BOOT\"));"
            f" s = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_SOURCES\"));"
            f" in f.mkControlPlane {{"
            f" image = \"{cluster.fleet_ref}\";"
            f" receiptA = b.receipt_a; receiptB = b.receipt_b; sources = s;"
            f" deploymentUids = builtins.fromJSON (builtins.readFile \"{PINNED_UIDS}\");"
            f" warmWorkers = [];"
            f"}}' | k3s kubectl apply -f -"
        )
        for dep in ["scaler", "coordinator", "gateway"]:
            cluster.rollout(dep, 120)

    initial_clients = check_clients(cluster)
    with cluster.subtest("Only the non-root database clients can read the private tmpfs copies"):
        for dep, clients in {"gateway": ["gateway"], "scaler": ["scaler"],
                             "coordinator": ["scheduler", "observer", "reconciler-a", "reconciler-b"]}.items():
            items = json.loads(kube1.succeed(f"{k} get pods -l app.kubernetes.io/name={dep} -o json"))["items"]
            assert len(items) == 2
            for pod in items:
                if dep == "gateway":
                    assert pod["metadata"]["annotations"]["hydra.io/registration"] == "registration-v2"
                assert any(v["name"] == "pg-private" and v["emptyDir"]["medium"] == "Memory"
                           for v in pod["spec"]["volumes"])
                for c in pod["spec"]["containers"]:
                    mounts = {v["name"]: v for v in c.get("volumeMounts", [])}
                    assert "postgres" not in mounts
                    if c["name"] not in clients:
                        assert "pg-private" not in mounts
                        continue
                    assert mounts["pg-private"]["readOnly"]
                    command = f"{k} exec {pod['metadata']['name']} -c {c['name']} --"
                    assert kube1.succeed(f"{command} /bin/id -u").strip() == "1000"
                    mode = kube1.succeed(f"{command} /bin/stat -c %u:%a /run/hydra/postgres/pg_service.conf")
                    assert mode.strip() == "1000:400", mode
                assert {c["name"] for c in pod["spec"]["containers"]} >= set(clients)

    with cluster.subtest("Verify NetworkPolicy enforcement and gateway /api/v1/ready"):
        # Unlabeled pod must be blocked from gateway:8080 by NetworkPolicy.
        blocked = kube1.execute(
            f"{k} run netpol-denied --rm --attach --quiet --restart=Never --image={shlex.quote(cluster.fleet_ref)} "
            f"--command -- /bin/curl -fsS --max-time 4 http://gateway.{cluster.namespace}.svc.cluster.local:8080/api/v1/ready < /dev/null",
            timeout=timedelta(seconds=60),
        )[0]
        assert blocked != 0, "NetworkPolicy should block unlabeled pod from gateway:8080"

        # Keep the submitter on the surviving service node for the capacity drill.
        *service_limits, padding = submission_budget(cluster, inputs.data["serviceCapacity"])
        submitter_node = {"spec": {
            "nodeSelector": {"kubernetes.io/hostname": "kube1"},
            "containers": [{"name": "submitter", "image": cluster.fleet_ref, "command": ["/bin/sleep", "3600"],
                            "resources": {"requests": padding}}],
        }}
        kube1.succeed(
            f"{k} run submitter --restart=Never --labels=hydra.io/submitter=true "
            f"--overrides={shlex.quote(json.dumps(submitter_node))} "
            f"--image={shlex.quote(cluster.fleet_ref)} --command -- /bin/sleep 3600"
        )
        kube1.succeed(f"{k} wait --for=condition=Ready pod/submitter --timeout=120s")
        kube1.wait_until_succeeds(
            f"{k} exec submitter -- /bin/curl -fsS --max-time 5 http://gateway.{cluster.namespace}.svc.cluster.local:8080/api/v1/ready",
            timeout=timedelta(seconds=60),
        )

    history = kube1.succeed("jq -er .receipt_a.managedWarmQueue.wireHistory /tmp/boot.json").strip()
    recoveries = RecoveryBook(history, "eks-fleet-receiver")

    # Same read-only SQL and transport as inspect-assignment. In particular,
    # the scheduler runs non-root and has only the control service file.
    inspection = Path(inputs.paths["inspection"]).read_text()
    kube1.succeed("cat >/tmp/inspect-assignment.sh <<'INSPECT'\n" + inspection + "INSPECT")
    return FixedFleet(cluster=cluster, uids=uids, initial_clients=initial_clients,
                      service_limits=tuple(service_limits), recoveries=recoveries, cache_pub=cache_pub)
