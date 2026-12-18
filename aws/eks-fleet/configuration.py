"""Kubernetes objects and Hydra inputs for the pinned managed-node fleet."""

import json

from runtime import (
    AUTHORITY_PORTS, CLAIMANTS, EVAL_CLAIMANTS, EVALUATOR_NAMES, PROFILES, STATE,
    STORE, WORKER_NAMES,
)

NAMESPACE = "hydra-fleet"
STORAGE = "hydra-fleet-gp3"
QUEUE = "queue"
PLANNER = "highs"
PLANNER_HOST = f"{PLANNER}.{NAMESPACE}.svc.cluster.local"
PLANNER_PORT = 50080


def resource(kind, name, api="v1", *, namespaced=True, **rest):
    metadata = {"name": name}
    if namespaced:
        metadata["namespace"] = NAMESPACE
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **rest}


def volume(name, **source):
    return {"name": name, **source}


def mount(name, path, *, read_only=False):
    return {"name": name, "mountPath": path, "readOnly": read_only}


def labels(name):
    return {"app.kubernetes.io/name": name}


def service(name, ports, selector=None):
    return resource("Service", name, spec={
        "selector": selector or labels(name), "ports": [
            {"name": label, "port": port, "targetPort": port}
            for label, port in ports.items()
        ],
    })


def config_map(name, data):
    return resource("ConfigMap", name, immutable=True, data={
        key: json.dumps(value, sort_keys=True) for key, value in data.items()
    })


def claim(name, size):
    return resource("PersistentVolumeClaim", name, spec={
        "accessModes": ["ReadWriteOncePod"], "storageClassName": STORAGE,
        "resources": {"requests": {"storage": size}},
    })


def container(image, name, args, volumes, cpu="250m", memory="512Mi"):
    return {
        "image": image, "name": name, "args": args, "volumeMounts": volumes,
        "resources": {"requests": {"cpu": cpu, "memory": memory}},
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
    }


def workload(kind, name, pod, *, selector=None, replicas=1, annotations=None, strategy=None):
    identity = selector or labels(name)
    meta = {"labels": identity}
    if annotations:
        meta["annotations"] = annotations
    spec = {
        "replicas": replicas, "selector": {"matchLabels": identity},
        "template": {"metadata": meta, "spec": pod},
    }
    if kind == "StatefulSet":
        spec["serviceName"] = name
        meta.setdefault("annotations", {})["cluster-autoscaler.kubernetes.io/safe-to-evict"] = "false"
    else:
        spec["strategy"] = strategy or {"type": "Recreate"}
    return resource(kind, name, "apps/v1", spec=spec)


def base_pod(containers, volumes, **settings):
    return {
        "automountServiceAccountToken": False, "terminationGracePeriodSeconds": 60,
        "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
        "containers": containers, "volumes": volumes, **settings,
    }


def nix_daemon():
    locations = {
        "nix-store": ("/nix/store", "/host/nix/store", True),
        "nix-socket": ("/nix/var/nix/daemon-socket", "/nix/var/nix/daemon-socket", True),
        "nix-roots": ("/var/lib/hydra-nix", "/var/lib/hydra-nix", False),
    }
    return (
        [volume(name, hostPath={"path": host, "type": "DirectoryOrCreate"})
         for name, (host, _, _) in locations.items()],
        [mount(name, path, read_only=read_only) for name, (_, path, read_only) in locations.items()],
    )


def deployment_key(name, claimant):
    return {"hydra.io/worker": name, "hydra.io/claimant": claimant, "hydra.io/autoscale": "true"}


def network_policy(name, target, port_rules):
    ingress = [
        {
            "from": [{"podSelector": {"matchLabels": peer}} for peer in peers],
            "ports": [{"protocol": "TCP", "port": port} for port in ports],
        } for peers, ports in port_rules
    ]
    return resource("NetworkPolicy", name, "networking.k8s.io/v1", spec={
        "podSelector": {"matchLabels": target}, "policyTypes": ["Ingress"], "ingress": ingress,
    })


def foundation(image, zones, cluster):
    objects = [
        resource("Namespace", NAMESPACE, namespaced=False),
        resource("StorageClass", STORAGE, "storage.k8s.io/v1", namespaced=False,
                 provisioner="ebs.csi.aws.com", reclaimPolicy="Retain", volumeBindingMode="WaitForFirstConsumer",
                 allowVolumeExpansion=True, parameters={"type": "gp3", "encrypted": "true",
                                                        "tagSpecification_1": f"HydraFleetState={cluster}"}),
        resource("ServiceAccount", "hydra-queue"),
        resource("ServiceAccount", "hydra-cache-writer"),
        resource("Role", "hydra-scaler", "rbac.authorization.k8s.io/v1", rules=[
            {"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": list(WORKER_NAMES),
             "verbs": ["get", "patch"]},
            {"apiGroups": ["apps"], "resources": ["replicasets"], "verbs": ["list"]},
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]},
        ]),
        resource("RoleBinding", "hydra-scaler", "rbac.authorization.k8s.io/v1",
                 subjects=[{"kind": "ServiceAccount", "name": "hydra-queue", "namespace": NAMESPACE}],
                 roleRef={"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "hydra-scaler"}),
        network_policy("default-deny", {}, []),
        network_policy(QUEUE, labels(QUEUE), [
            ([deployment_key(n, c) for n, c in zip(WORKER_NAMES, CLAIMANTS, strict=True)], AUTHORITY_PORTS),
            ([{"hydra.io/submitter": "true"}], [8080]),
        ]),
        service(QUEUE, {"api": 8080, "authority-a": AUTHORITY_PORTS[0], "authority-b": AUTHORITY_PORTS[1]}),
        claim(QUEUE, "30Gi"),
        service(PLANNER, {"grpc": PLANNER_PORT}),
        network_policy(PLANNER, labels(PLANNER), [([labels(QUEUE)], [PLANNER_PORT])]),
    ]
    daemon_volumes, daemon_mounts = nix_daemon()
    for name, zone in zip(EVALUATOR_NAMES, zones, strict=True):
        paths = daemon_mounts + [mount("state", str(STATE)), mount("tmp", "/tmp")]
        data = daemon_volumes + [volume("state", persistentVolumeClaim={"claimName": name}),
                                 volume("tmp", emptyDir={})]
        evaluator = container(image, "evaluator", ["evaluator"], paths)
        evaluator["readinessProbe"] = {"grpc": {"port": 20060}}
        pod = base_pod([evaluator], data, initContainers=[
            container(image, "prepare", ["prepare-store"], paths),
        ], nodeSelector={"topology.kubernetes.io/zone": zone})
        objects.extend([
            claim(name, "20Gi"), service(name, {"grpc": 20060}),
            network_policy(name, labels(name), [([labels(QUEUE)], [20060])]),
            workload("StatefulSet", name, pod),
        ])
    for name, claimant in zip(WORKER_NAMES, CLAIMANTS, strict=True):
        key = deployment_key(name, claimant)
        objects.extend([
            service(name, {"grpc": 20070}, key),
            network_policy(name, key, [([labels(QUEUE)], [20070])]),
        ])
    return objects


def planner(image):
    solver = container(image, "planner", [f"0.0.0.0:{PLANNER_PORT}"], [mount("tmp", "/tmp")])
    solver["command"] = ["/bin/hydra-scheduler-highs"]
    solver["readinessProbe"] = {"grpc": {"port": PLANNER_PORT}}
    solver["securityContext"].update({"runAsUser": 1000, "runAsGroup": 1000, "runAsNonRoot": True})
    pod = base_pod([solver], [volume("tmp", emptyDir={})], topologySpreadConstraints=[{
        "maxSkew": 1, "topologyKey": "topology.kubernetes.io/zone",
        "whenUnsatisfiable": "ScheduleAnyway", "labelSelector": {"matchLabels": labels(PLANNER)},
    }])
    return [
        workload("Deployment", PLANNER, pod, replicas=2, strategy={
            "type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0},
        }),
        resource("PodDisruptionBudget", PLANNER, "policy/v1", spec={
            "minAvailable": 1, "selector": {"matchLabels": labels(PLANNER)},
        }),
    ]


def configuration(endpoints, authorities, sources):
    # Match the named queue's alternative-evaluator and fixed-offer worker fixtures.
    selection = {"name": ["ci", "job"], "output": "out"}
    limits = [{"name": name, "maximum": 1} for name in (*EVALUATOR_NAMES, *WORKER_NAMES)]
    capacity = {"pool": "eks-fleet", "resourceLimits": limits}
    ledger, registry = str(STATE / "ledger.sqlite"), str(STATE / "registrations.sqlite")
    eval_routes = [
        {"host": f"{name}.{NAMESPACE}.svc.cluster.local", "port": 20060, "authority": authority}
        for name, authority in zip(EVALUATOR_NAMES, authorities, strict=True)
    ]
    eval_offers = [
        {"authority": authority, "worker": name, "claimant": claimant, "operation": str(17 + i),
         "demand": [{"name": name, "units": 1}]}
        for i, (name, claimant, authority) in enumerate(zip(EVALUATOR_NAMES, EVAL_CLAIMANTS, authorities, strict=True))
    ]
    build_routes = [
        {"host": endpoints[name], "port": 20070, "claimant": claimant, "timeoutMs": 240000}
        for name, claimant in zip(WORKER_NAMES, CLAIMANTS, strict=True)
    ]
    build_offers = [
        {"worker": name, "claimant": claimant, "operation": str(73 + i), "id": name, "profile": "builder",
         "targetStore": STORE, "demand": [{"name": name, "units": 1}]}
        for i, (name, claimant) in enumerate(zip(WORKER_NAMES, CLAIMANTS, strict=True))
    ]
    queue = capacity | {
        "sqlite": "/bin/sqlite3", "ledger": ledger, "registrations": registry,
        "remotePlanner": {"host": PLANNER_HOST, "port": PLANNER_PORT, "timeoutMs": 10000},
        "evaluationScopes": [json.dumps(["demo", lane], separators=(",", ":")) for lane in PROFILES],
        "evaluators": [
            route | {"claimant": claimant, "enablePrelaunch": True, "trustDirectSuccess": True}
            for route, claimant in zip(eval_routes, EVAL_CLAIMANTS, strict=True)
        ],
        "materialization": {"reportPage": 1, "selections": [
            selection | {"authority": route["authority"], "profile": lane,
                         "originStore": STORE, "storeDir": "/nix/store", "placements": build_offers}
            for route in eval_routes for lane in PROFILES
        ]},
        "realizationWorkers": build_routes,
    }
    gateway = {
        "jobsets": [sources[lane] | {"project": "demo", "name": lane, "selections": [selection]}
                    for lane in PROFILES],
        "remote": {
            "evaluator": eval_routes[0] | {"iets": "/bin/iets"},
            "retainedEvaluators": [route | {"iets": "/bin/iets"} for route in eval_routes[1:]],
            "profiles": [{"project": "demo", "jobset": lane, "profile": lane} for lane in PROFILES],
            "registry": {"backend": "sqlite", "database": registry, "executable": "/bin/sqlite3"},
            "namedQueue": capacity | {
                "ledger": ledger, "evaluationPlacements": eval_offers, "resultWorkers": build_routes,
                "readCapacity": True, "readRetainedObservations": True,
            },
        },
    }
    return {"queue.json": queue, "gateway.json": gateway}


def coordinator(image, application):
    data = [
        volume("config", configMap={"name": "hydra-queue"}),
        volume("activation", configMap={"name": "hydra-activation", "optional": True}),
        volume("state", persistentVolumeClaim={"claimName": QUEUE}),
        volume("tmp", emptyDir={}),
        volume("api-token", projected={"sources": [
            {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
            {"configMap": {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]}},
        ]}),
    ]
    paths = [mount("config", "/etc/hydra", read_only=True),
             mount("activation", "/etc/hydra-pool", read_only=True),
             mount("state", str(STATE)), mount("tmp", "/tmp"),
             mount("api-token", "/var/run/hydra-kubernetes", read_only=True)]
    control = container(image, "control", ["control"], paths, cpu="1000m", memory="1Gi")
    control["securityContext"]["runAsUser"] = 1000
    control["securityContext"]["runAsGroup"] = 1000
    control["securityContext"]["runAsNonRoot"] = True
    control["readinessProbe"] = {"httpGet": {"path": "/api/v1/ready", "port": 8080}}
    pod = base_pod([control], data, serviceAccountName="hydra-queue")
    pod["securityContext"]["fsGroup"] = 1000
    return [config_map("hydra-queue", application), workload("StatefulSet", QUEUE, pod)]


def builders(image, pins, endpoint, cache_bucket, region, *, warm_workers=(WORKER_NAMES[0],)):
    objects = []
    daemon_volumes, daemon_paths = nix_daemon()
    for i, name in enumerate(WORKER_NAMES):
        claimant = CLAIMANTS[i]
        settings = {
            "nix": "/bin/hydra-nix-publish", "nixStore": "/bin/nix-store",
            "namedAuthority": pins | {"host": endpoint, "port": AUTHORITY_PORTS[i], "claimant": claimant,
                                      "warmPool": True, "trustDirectSuccess": True},
            "launchScopes": [{"key": "builder", "originStore": STORE, "targetStore": STORE,
                              "storeDir": "/nix/store", "systems": ["x86_64-linux"]}],
        }
        data = daemon_volumes + [
            volume("config", configMap={"name": name}),
            volume("cache-key", secret={"secretName": "hydra-cache-key", "defaultMode": 0o400}),
            volume("tmp", emptyDir={}),
        ]
        paths = daemon_paths + [mount("tmp", "/tmp")]
        builder = container(image, "worker", ["worker"], paths + [
            mount("config", "/etc/hydra", read_only=True),
            mount("cache-key", "/run/hydra-cache", read_only=True),
        ])
        builder["readinessProbe"] = {"grpc": {"port": 20070}}
        builder["env"] = [
            {"name": "HYDRA_WORKER_INSTANCE", "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}}},
            {"name": "HYDRA_BINARY_CACHE", "value": f"s3://{cache_bucket}?region={region}"},
            {"name": "NIX_CONFIG", "value": "experimental-features = nix-command\nsubstitute = false\n"},
        ]
        pod = base_pod([builder], data, serviceAccountName="hydra-cache-writer", initContainers=[
            container(image, "prepare", ["prepare-store"], paths),
        ], nodeSelector={"hydra.io/builder": name}, tolerations=[
            {"key": "hydra.io/builder", "operator": "Equal", "value": name, "effect": "NoSchedule"},
        ])
        objects.append(config_map(name, {"worker.json": settings}))
        deployment = workload("Deployment", name, pod, selector=deployment_key(name, claimant),
                              replicas=int(name in warm_workers),
                              annotations={"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"})
        deployment["metadata"]["labels"] = deployment_key(name, claimant)
        deployment["metadata"]["annotations"] = {f"hydra.io/{key}": value for key, value in pins.items()}
        objects.append(deployment)
    return objects


def activation(pins, deployment_uids, *, warm_workers=(WORKER_NAMES[0],)):
    return config_map("hydra-activation", {"pool.json": pins | {
        "ledger": str(STATE / "ledger.sqlite"), "intervalMs": 1000, "graceMs": 30000, "parallelism": 2,
        "kubernetes": {"namespace": NAMESPACE, "kubectl": "/bin/kubectl", "kubeconfig": "/tmp/kubeconfig.json"},
        "workers": [
            {"name": name, "uid": uid, "claimant": claimant, "baseline": name in warm_workers}
            for name, uid, claimant in zip(WORKER_NAMES, deployment_uids, CLAIMANTS, strict=True)
        ],
    }})
