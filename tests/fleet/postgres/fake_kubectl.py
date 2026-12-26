"""Atomic local Kubernetes API stand-in for the elected PostgreSQL scaler."""

import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile


def main(args):
    state = Path(args[2]).parent / "k8s"
    op, target = args[6:8]
    if op == "get" and target in ("pods", "replicasets"):
        kind = "PodList" if target == "pods" else "ReplicaSetList"
        print(json.dumps({"apiVersion": "v1", "kind": kind, "items": []}))
        return
    assert target.startswith("deployment/"), args
    name = target.split("/", 1)[1]
    path = state / f"{name}.json"
    dep = json.loads(path.read_text())
    if op == "patch":
        patch = json.loads(args[10])
        actual, update = dep["metadata"], patch["metadata"]
        for key in ("uid", "resourceVersion"):
            assert update[key] == actual[key], (update, actual)
        if "spec" in patch:
            if "replicas" in patch["spec"]:
                dep["spec"]["replicas"] = patch["spec"]["replicas"]
            if "template" in patch["spec"]:
                dep["spec"]["template"]["metadata"]["labels"].update(
                    patch["spec"]["template"]["metadata"].get("labels", {})
                )
            actual["generation"] += 1
        actual["resourceVersion"] += "x"
        actual["labels"].update(update.get("labels", {}))
        # The activation observer may read mid-patch. Publish a complete
        # object in one rename rather than truncating the object it reads.
        with NamedTemporaryFile(mode="w", dir=state, delete=False) as tmp:
            json.dump(dep, tmp)
        Path(tmp.name).replace(path)
    print(json.dumps(dep))


if __name__ == '__main__':
    main(sys.argv)
