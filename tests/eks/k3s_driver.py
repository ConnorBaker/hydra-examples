"""Common setup and dispatch for the K3s fleet scenarios."""

from contextlib import ExitStack
from datetime import timedelta
import json
from pathlib import Path
import shlex
import subprocess

from bootstrap import Storage
from fixture import Inputs, Machines
from rescue import rescue_source

import k3s_burst
from k3s_cluster import Cluster, RECEIPTS
import k3s_controls
import k3s_load
import k3s_pools
from k3s_services import deploy


RDS_HOST = "rds.hydra.internal"
ADMIN_PW = "admin-pass-k3s-01"
CTRL_PW = "ctrl-pass\\with'chars-k3s"
WORK_PW = "work-pass\\with'chars-k3s"
EVAL_A_PW = "evala-pass\\with'chars-k3s"
EVAL_B_PW = "evalb-pass\\with'chars-k3s"


def start_storage(cluster: Cluster, bootstrap_sql):
    infra = cluster.infra
    storage = Storage(
        infra=infra, garage_port=cluster.garage_port, rds_host=RDS_HOST, tls_ca=cluster.tls_ca,
        bootstrap_sql=Path(bootstrap_sql).read_text(), admin_pw=ADMIN_PW, ctrl_pw=CTRL_PW,
        work_pw=WORK_PW, eval_a_pw=EVAL_A_PW, eval_b_pw=EVAL_B_PW)
    with cluster.subtest("Start infra (PostgreSQL 18 TLS + Garage S3) and bootstrap RDS SQL over verify-full"):
        storage.start_storage()
        storage.bootstrap_local()
        pub_creds, recv_creds = storage.check_storage()
    if cluster.external_staging:
        with cluster.subtest("Serve the external signed cache over verified HTTPS before starting K3s"):
            infra.wait_for_unit("hydra-test-inputs.service")
            infra.wait_for_unit("nginx.service")
            info = infra.succeed(f"curl --noproxy '*' --resolve infra:8443:127.0.0.1 --cacert {cluster.tls_ca} -fsS "
                                 "https://infra:8443/nix-cache-info")
            assert "StoreDir: /nix/store" in info, info
    return pub_creds, recv_creds


def start_k3s(cluster: Cluster):
    kube1, kube2, builders = cluster.kube1, cluster.kube2, cluster.builders
    with cluster.subtest("Start K3s with two service nodes and any isolated builder pools"):
        members = {"kube1": kube1, "kube2": kube2, **builders}
        for m in members.values():
            m.start()
        for name, m in members.items():
            m.wait_for_unit("k3s.service", timeout=timedelta(seconds=240))
            if name in builders:
                m.succeed("test ! -S /nix/var/nix/daemon-socket/socket")
                cluster.wait_images(name, m, [cluster.worker_ref])
            else:
                m.wait_for_unit("nix-daemon.socket", timeout=timedelta(seconds=120))
                cluster.wait_images(name, m, [cluster.fleet_ref])
        for name in members:
            kube1.wait_until_succeeds(
                f"k3s kubectl wait --for=condition=Ready node/{name} --timeout=5s",
                timeout=timedelta(seconds=240),
            )
        kube1.wait_until_succeeds("k3s kubectl -n kube-system get deploy/coredns", timeout=timedelta(seconds=180))
        infra_ip = kube1.succeed("getent ahostsv4 rds.hydra.internal | awk '{print $1; exit}'").strip()
        assert infra_ip, "Failed to resolve infra IP on kube1"
        server_cfg = (
            f"{RDS_HOST}:53 {{\n  hosts {{\n    {infra_ip} {RDS_HOST}\n  }}\n}}\n"
            f"infra:53 {{\n  hosts {{\n    {infra_ip} infra\n  }}\n}}\n"
        )
        coredns_custom = json.dumps({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "coredns-custom", "namespace": "kube-system"},
            "data": {"infra.server": server_cfg},
        })
        kube1.succeed(f"cat <<'EOF_DNS' | k3s kubectl apply -f -\n{coredns_custom}\nEOF_DNS")
        kube1.succeed("k3s kubectl -n kube-system rollout restart deploy/coredns")
        kube1.succeed("k3s kubectl -n kube-system rollout status deploy/coredns --timeout=60s")
    return infra_ip


def create_secrets(cluster: Cluster, infra_ip, pub_creds, recv_creds):
    infra, kube1, k = cluster.infra, cluster.kube1, cluster.k
    with cluster.subtest("Create immutable secrets for the operator fixture"):
        kube1.succeed(f"k3s kubectl create namespace {cluster.namespace}")
        kube1.wait_until_succeeds(f"{k} get serviceaccount default", timeout=timedelta(seconds=60))

        for sec_name, pg_user, pw, dbs in [
            ("hydra-postgres-control", "hydra_control", CTRL_PW, '["source_a" "ledger_a" "source_b" "ledger_b" "managed"]'),
            ("hydra-postgres-worker", "hydra_worker", WORK_PW, '["managed"]'),
            ("hydra-postgres-eval-a", "hydra_eval_a", EVAL_A_PW, '["journal_a"]'),
            ("hydra-postgres-eval-b", "hydra_eval_b", EVAL_B_PW, '["journal_b"]'),
        ]:
            conf = kube1.succeed(
                f"HYDRA_PW={shlex.quote(pw)} render-eks-fleet-raw "
                f"'f.pgServiceConf {{ writer = \"{RDS_HOST}\"; user = \"{pg_user}\"; password = builtins.getEnv \"HYDRA_PW\"; databases = {dbs}; }}'"
            )
            kube1.succeed(f"cat <<'EOF_PG' > /tmp/{sec_name}.conf\n{conf}\nEOF_PG")
            kube1.succeed(
                f"{k} create secret generic {sec_name} "
                f"--from-file=pg_service.conf=/tmp/{sec_name}.conf --from-file=ca.pem={cluster.tls_ca} "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
        kube1.succeed("cat /tmp/hydra-postgres-control.conf /tmp/hydra-postgres-eval-a.conf /tmp/hydra-postgres-eval-b.conf > /tmp/hydra-postgres-bootstrap.conf")
        kube1.succeed(
            f"{k} create secret generic hydra-postgres-bootstrap "
            f"--from-file=pg_service.conf=/tmp/hydra-postgres-bootstrap.conf --from-file=ca.pem={cluster.tls_ca}"
        )

        kube1.succeed("nix --extra-experimental-features nix-command key generate-secret --key-name k3s-cache-1 > /tmp/cache-key")
        cache_pub = kube1.succeed("nix --extra-experimental-features nix-command key convert-secret-to-public < /tmp/cache-key").strip()
        kube1.succeed(
            f"{k} create secret generic hydra-cache-key --from-file=signing-key=/tmp/cache-key "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )

        if cluster.external_staging:
            staging_pub = infra.succeed("cat /var/lib/hydra-test-inputs/key.pub").strip()
            assert staging_pub.startswith("external-staging-1:")
            # The endpoint serves a private test CA. Prove it cannot work
            # through the caller's default trust bundle or a plaintext cache.
            url = f"--resolve infra:8443:{infra_ip} https://infra:8443/nix-cache-info"
            rc, _ = kube1.execute(f"curl --noproxy '*' -fsS {url}")
            assert rc == 60, rc
            info = kube1.succeed(f"curl --noproxy '*' -fsS --cacert {cluster.tls_ca} {url}")
            assert "StoreDir: /nix/store" in info, info
            kube1.succeed(
                f"{k} create secret generic hydra-input-cache-ca --from-file=ca.crt={cluster.tls_ca} "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
            input_options = 'advertisedDerivationCaches = { builder = "https://infra:8443"; }; inputCacheCaSecret = "hydra-input-cache-ca";'
        else:
            kube1.succeed("nix --extra-experimental-features nix-command key generate-secret --key-name k3s-staging-1 > /tmp/staging-key")
            staging_pub = kube1.succeed("nix --extra-experimental-features nix-command key convert-secret-to-public < /tmp/staging-key").strip()
            kube1.succeed(
                f"{k} create secret generic hydra-staging-key --from-file=signing-key=/tmp/staging-key "
                f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
            )
            input_options = "advertisedDerivationCaches = { builder = f.stagingUrl; };"

        kube1.succeed(f"cat <<'EOF_PUB' > /tmp/pub-creds\n{pub_creds}\nEOF_PUB")
        kube1.succeed(
            f"{k} create secret generic hydra-cache-credentials --from-file=credentials=/tmp/pub-creds "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )
        kube1.succeed(f"cat <<'EOF_RECV' > /tmp/recv-creds\n{recv_creds}\nEOF_RECV")
        kube1.succeed(
            f"{k} create secret generic hydra-cache-reader-credentials --from-file=credentials=/tmp/recv-creds "
            f"--dry-run=client -o json | jq '.immutable = true' | {k} create -f -"
        )
    return staging_pub, input_options, cache_pub


def check_metrics(cluster: Cluster, staging_pub):
    kube1 = cluster.kube1
    with cluster.subtest("Check external staging and CPU metrics before bootstrap"):
        # One test host serves both ports. Use the FQDN in the certificate,
        # not a service name that could resolve to the built-in cache.
        endpoint = f"https://{RDS_HOST}:8443"
        cache_settings = f"HYDRA_STAGING_PUB={shlex.quote(staging_pub)} "
        kube1.succeed(cache_settings + f"HYDRA_STAGING_URL={endpoint} k3s-controls check-staging",
                      f"curl --noproxy '*' -fsS --cacert {cluster.tls_ca} {endpoint}/nix-cache-info | grep -F 'StoreDir: /nix/store'")
        rejected = kube1.fail(cache_settings + "HYDRA_STAGING_URL=https://staging-cache.hydra-fleet.svc.cluster.local k3s-controls check-staging 2>&1")
        assert 'requires an independent HTTPS staging endpoint' in rejected, rejected
        input_options = 'advertisedDerivationCaches = { builder = "' + endpoint + '"; }; inputCacheCaSecret = "hydra-input-cache-ca";'
        kube1.wait_until_succeeds(
            "k3s kubectl get --raw /apis/metrics.k8s.io/v1beta1/nodes | jq -e "
            "'select(.kind == \"NodeMetricsList\") | [.items[] | select(.usage.cpu != null) | .metadata.name] | sort == [\"kube1\",\"kube2\"]'",
            timeout=timedelta(seconds=240))
    return input_options


def bootstrap(cluster: Cluster, inputs: Inputs):
    kube1, k = cluster.kube1, cluster.k
    with cluster.subtest("Bootstrap PostgreSQL fleet & install successor rosters via eks-fleet-image"):
        manifest = cluster.run_helper("hydra-fleet-sources", ["sources-v2"])
        sources_obj = json.loads(subprocess.check_output([
            inputs.paths["python"], inputs.paths["sources"],
            json.dumps(inputs.data["evaluationArgs"])
        ], input=manifest, text=True, timeout=10))
        orig_a = sources_obj["a"]["source"]
        # Shared drills use the unmodified demo jobs, not the paired
        # evaluator rescue fixture or the load test's generated job names.
        if not cluster.shared_evaluation:
            a_test_nix = rescue_source(orig_a)
            for m in (kube1, cluster.kube2):
                m.succeed(f"cat <<'EOF_ATEST' > /var/lib/hydra-nix/a-test.nix\n{a_test_nix}\nEOF_ATEST")
            sources_obj["a"]["source"] = "/var/lib/hydra-nix/a-test.nix"
        if cluster.external_staging and not cluster.shared_evaluation:
            for lane in ('a', 'b'):
                sources_obj[lane]['source'] = f'/var/lib/hydra-nix/load-{lane}.nix'
        sources_json = json.dumps(sources_obj)
        kube1.succeed(f"cat <<'EOF_SRC' > /tmp/sources.json\n{sources_json}\nEOF_SRC")
        pending = "/tmp/installation/fleet-receipts.pending.json"
        if cluster.shared_evaluation:
            # Null is not omission. The fresh-database check in the next
            # invocation also proves neither journal was provisioned.
            refusal = kube1.fail("install-probe invalid-routing 2>&1")
            assert "Invalid evaluation routing" in refusal, refusal
        kube1.succeed("install-probe interrupt")
        kube1.succeed(f"test ! -e {RECEIPTS}", f"jq -e '.version == 2' {pending}", f"cp {pending} /tmp/boot.json")
        # A lost operator record must not trigger either setup again. Verify
        # this through the same installer, not just the helper APIs.
        writers = [f"hydra-fleet-bootstrap-{lane}" for lane in "ab"]
        pods = f"{k} get pod {' '.join(writers)} -o json"
        uids = pods + " | jq -ce '[.items[] | select(.status.phase == \"Succeeded\") | .metadata.uid] | sort'"
        original = kube1.succeed(uids).strip()
        assert len(set(json.loads(original))) == 2, original
        kube1.succeed(f"mv {pending} /tmp/saved-pending")
        kube1.fail("install-probe resume")
        kube1.succeed(f"test ! -e {pending} && mv /tmp/saved-pending {pending}")
        if not cluster.external_staging:
            # Old independent fixtures can upgrade. A staged pending
            # record, however, was v2 at creation and cannot be downgraded.
            kube1.succeed("install-probe historical-pending", f"jq -c '.version = 1' /tmp/boot.json > {pending}")
            refusal = kube1.fail("install-probe resume 2>&1")
            assert "Unconfirmed bootstrap" in refusal, refusal
            kube1.succeed(f"cp /tmp/boot.json {pending}")
        started = "/tmp/installation/fleet-roster.started"
        done = "/tmp/installation/fleet-roster.complete"
        status, msg = kube1.execute("install-probe lose-response")
        assert status == 75, (status, msg)
        kube1.succeed(f"test -s {started} && test ! -e {done} && test ! -e {RECEIPTS} && cmp /tmp/boot.json {pending}")
        writer = "hydra-fleet-roster"
        pod = f"{k} get pod {writer} -o json"
        uid = kube1.succeed(pod + " | jq -er 'select(.status.phase == \"Succeeded\") | .metadata.uid'").strip()
        if not cluster.external_staging:
            status, msg = kube1.execute("install-probe conflict 2>&1")
            assert status and "AlreadyExists" in msg, (status, msg)
        # A stale pending backup does not authorize replay, even with the
        # installer helper still visible and no live Deployments yet.
        kube1.succeed(f"mv {started} /tmp/saved-intent")
        status, msg = kube1.execute("install-probe resume 2>&1")
        assert status and "Outstanding roster helper" in msg, (status, msg)
        assert kube1.succeed(pod + " | jq -er .metadata.uid").strip() == uid
        kube1.succeed(f"test ! -e {started} && test ! -e {done} && test ! -e {RECEIPTS}", f"mv /tmp/saved-intent {started}")
        # Reconcile the lost receipt and stop before workload activation.
        kube1.succeed("install-probe stage", "install-probe stage")
        kube1.succeed(f"test ! -e {pending} && test -s {done} && cmp /tmp/boot.json {RECEIPTS}")
        assert not kube1.succeed(f"{k} get pod {writer} --ignore-not-found -o name").strip()
        if not cluster.external_staging:
            kube1.succeed(f"mv {started} /tmp/saved-intent", f"mv {done} /tmp/saved-witness")
            status, msg = kube1.execute("install-probe resume 2>&1")
            assert status and "Missing required roster witnesses" in msg, (status, msg)
            # Both files missing must never be sufficient to downgrade v2.
            kube1.succeed(f"cmp /tmp/boot.json {RECEIPTS}", f"jq -c '.version = 1' /tmp/boot.json > {RECEIPTS}")
            refusal = kube1.fail("install-probe resume 2>&1")
            assert "Unconfirmed bootstrap" in refusal, refusal
            kube1.succeed("install-probe historical-complete", f"jq -e '.version == 1' {RECEIPTS}",
                          f"test ! -e {started} && test ! -e {done}")
            kube1.succeed(f"cp /tmp/boot.json {RECEIPTS}", f"mv /tmp/saved-intent {started}", f"mv /tmp/saved-witness {done}")
            print("Roster: v1 pending upgraded, create-only conflict and lost v2 sidecars refused; v1 completed reinstall preserved")
        assert kube1.succeed(uids).strip() == original
        print("Roster: recovered completed helper", uid, "from matching independent scopes; stale intent refused")
        kube1.succeed(f"{k} delete secret hydra-postgres-bootstrap")
    return orig_a.rsplit('/', 1)[0]


def scenario(inputs: Inputs, cleanup: ExitStack, machines: Machines):
    # The NixOS driver owns the machines' lifetime, including on assertion failure.
    data = inputs.data
    cluster = Cluster(
        infra=machines.nodes["infra"], kube1=machines.nodes["kube1"], kube2=machines.nodes["kube2"],
        builders={name: machines.nodes[name] for name in data["builderNames"]},
        retry=machines.retry, subtest=machines.subtest,
        namespace=data["namespace"], fleet_ref=data["fleetRef"], worker_ref=data["workerRef"],
        garage_bucket=data["garageBucket"], garage_region=data["garageRegion"], garage_port=data["garagePort"],
        tls_ca=inputs.paths["tlsCa"], external_staging=inputs.flags["externalStaging"],
        elastic=inputs.flags["elastic"], shared_evaluation=inputs.flags["sharedEvaluation"],
    )
    pub_creds, recv_creds = start_storage(cluster, inputs.paths["bootstrapSql"])
    infra_ip = start_k3s(cluster)
    staging_pub, input_options, cache_pub = create_secrets(cluster, infra_ip, pub_creds, recv_creds)
    if cluster.elastic:
        input_options = check_metrics(cluster, staging_pub)
    job_dir = bootstrap(cluster, inputs)
    if cluster.elastic:
        k3s_controls.run(cluster, staging_pub, input_options)
    else:
        fleet = deploy(cluster, inputs, staging_pub, input_options, cache_pub)
        if cluster.external_staging:
            k3s_load.run(fleet, job_dir, data["slots"])
        elif inputs.flags["pooled"]:
            k3s_pools.run(fleet, data["slots"], data["poolFor"])
        else:
            k3s_burst.run(fleet)
