# Embedded by the PostgreSQL driver. The packaged elected scaler talks to
# the existing local fake kubectl. No Pods or instances actually start.
def wake_workers(wanted=None):
    (work / "kubeconfig").write_text("apiVersion: v1\nkind: Config\n")
    k8s_dir = work / "k8s"
    k8s_dir.mkdir(exist_ok=True)
    claims = {r["id"]: r["claimant"] for r in qa["rule"]["placements"]}
    if wanted is None:
        wanted = set(claims.values())
    assert wanted and wanted <= set(claims.values())
    uids = {r["id"]: "uid-" + r["id"] for r in qa["rule"]["placements"]}
    for placement in qa["rule"]["placements"]:
        name, claimant = placement["id"], placement["claimant"]
        uid = uids[name]
        labels = {"hydra.io/worker": name, "hydra.io/claimant": claimant, "hydra.io/autoscale": "true"}
        (k8s_dir / f"{name}.json").write_text(json.dumps({
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {
                "name": name, "namespace": "hydra-fleet", "uid": uid, "resourceVersion": "1",
                "generation": 1, "labels": dict(labels),
                "annotations": {"hydra.io/history": qa["wireHistory"], "hydra.io/scope": qa["scope"]},
            },
            "spec": {"strategy": {"type": "Recreate"}, "replicas": 0, "template": {"metadata": {"labels": dict(labels)}}},
            "status": {"observedGeneration": 1},
        }))

    scaler_path = work / "scaler.json"
    scaler_path.write_text(json.dumps(nix_cfg("scalerConfig", {
        "receiptA": receipt_a, "deploymentUids": uids, "warmWorkers": [],
        "serviceFile": service_file, "kubectl": str(fake_kubectl), "kubeconfig": str(work / "kubeconfig"),
        "intervalMs": 50, "graceMs": 500, "electionQuietMs": 200,
    })))
    started = time.monotonic()
    scaler_proc = subprocess.Popen([scaler_bin, str(scaler_path)])
    def awake():
        if scaler_proc.poll() is not None:
            raise RuntimeError(f"scaler exited early ({scaler_proc.returncode})")
        return all(json.loads((k8s_dir / f"{n}.json").read_text())["spec"]["replicas"] == int(claims[n] in wanted) for n in uids)

    try:
        wait_for(
            awake,
            f"elected scaler did not wake exactly {len(wanted)} cold workers from zero",
            seconds=20 if len(uids) <= 8 else 60,
        )
    finally:
        scaler_proc.terminate()
        scaler_proc.wait(timeout=10)

    ms = round((time.monotonic() - started) * 1000, 3)
    print(f"Woke {len(wanted)} of {len(uids)} workers in {ms / 1000:.1f}s", flush=True)
    return ms
