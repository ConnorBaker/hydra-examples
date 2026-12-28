"""Deploy the grouped demo to K3s, then run it on one surviving service node."""

import json
from datetime import timedelta
from pathlib import Path
from shlex import quote

from bootstrap import Storage, transfer
from runner import CURL_STATUS, DemoRun, confirmed_recovery, curl_reply

K = "k3s kubectl -n hydra-fleet"
STATE = "/run/installation"
GATEWAY = "http://gateway.hydra-fleet.svc.cluster.local:8080"
WORKERS = "hydra.io/autoscale=true"


def start_k3s(data, nodes):
    members = {name: vm for name, vm in nodes.items() if name != "infra"}
    server = members["kube1"]
    for member in members.values():
        member.start()
    for name, member in members.items():
        member.wait_for_unit("k3s.service", timeout=timedelta(seconds=240))
        if name in ("kube1", "kube2"):
            member.wait_for_unit("nix-daemon.socket", timeout=timedelta(seconds=120))
            image = data["fleetRef"]
        else:
            member.succeed("test ! -S /nix/var/nix/daemon-socket/socket")
            image = data["workerRef"]
        member.wait_until_succeeds(
            f'images=$(k3s ctr images list --quiet) && grep -Fx {quote(image)} <<< "$images" && '
            'grep -F docker.io/rancher/mirrored-pause: <<< "$images"',
            timeout=timedelta(seconds=240),
        )
        server.wait_until_succeeds(
            f"k3s kubectl wait --for=condition=Ready node/{name} --timeout=5s",
            timeout=timedelta(seconds=240),
        )

    # K3s runs CoreDNS in Pods, not against the VMs' /etc/hosts.
    dns = "k3s kubectl -n kube-system"
    server.wait_until_succeeds(f"{dns} get deployment/coredns")
    writer = data["writer"]
    ip = server.succeed(f"getent ahostsv4 {writer}").split()[0]
    hosts = "".join(f"{name}:53 {{\n  hosts {{\n    {ip} {name}\n  }}\n}}\n" for name in (writer, "infra"))
    server.succeed(
        f"config=$({dns} create configmap coredns-custom --from-literal=infra.server={quote(hosts)} "
        f'--dry-run=client -o json) && {dns} apply -f - <<< "$config"',
        f"{dns} rollout restart deployment/coredns",
        f"{dns} rollout status deployment/coredns --timeout=120s",
        "k3s kubectl create namespace hydra-fleet",
    )
    server.wait_until_succeeds(f"{K} get serviceaccount default")


def install(server, passwords, publisher, receiver):
    server.succeed(f"mkdir -m 0700 {STATE}")
    for role, password in passwords.items():
        transfer(server, f"{STATE}/db-password-{role}", password)
    for role, credentials in (("publisher", publisher), ("receiver", receiver)):
        transfer(server, f"{STATE}/{role}", credentials)

    # Interrupt after the two create-only bootstrap writers. A lost record
    # must be refused, not interpreted as permission for a new installation.
    pending = f"{STATE}/fleet-receipts.pending.json"
    receipts = f"{STATE}/fleet-receipts.json"
    server.succeed("install-probe prepare", timeout=timedelta(seconds=600))
    server.succeed(
        f"test ! -e {receipts}",
        f"jq -e '.version == 2 and .evaluationRouting == \"shared-v1\"' {pending}",
        f"mv {pending} {STATE}/saved",
    )
    writers = (
        f"{K} get pods hydra-fleet-bootstrap-a hydra-fleet-bootstrap-b -o json | "
        "jq -ce '[.items[] | select(.status.phase == \"Succeeded\") | .metadata.uid] | unique'"
    )
    original = json.loads(server.succeed(writers))
    assert len(original) == 2, original
    error = server.fail("install-probe resume 2>&1")
    assert "Unconfirmed bootstrap" in error, error
    server.succeed(f"test ! -e {pending} && test ! -e {receipts}", f"cp {STATE}/saved {pending}")
    server.succeed("install-probe resume", timeout=timedelta(seconds=1200))
    server.succeed(f"test ! -e {pending} && cmp {STATE}/saved {receipts}")
    assert json.loads(server.succeed(writers)) == original
    return json.loads(server.succeed(f"cat {STATE}/worker-deployments.json"))


def submitter(server, image, survivor):
    # Require a connection failure, not an exec, image-pull, DNS or HTTP
    # error. Then reach the same Service from the same Pod with the label.
    placement = json.dumps({"spec": {"nodeSelector": {"kubernetes.io/hostname": survivor}}})
    server.succeed(
        f"{K} run submitter --restart=Never --overrides={quote(placement)} "
        f"--image={quote(image)} --command -- /bin/sleep 3600",
        f"{K} wait --for=condition=Ready pod/submitter --timeout=120s",
    )
    address = server.succeed(f"{K} get service gateway -o jsonpath='{{.spec.clusterIP}}'").strip()
    assert address and address != "None"
    ready = f"/bin/curl -q -fsS --max-time 4 http://{address}:8080/api/v1/ready"
    denied = f"{ready} >/dev/null; case $? in 7|28) exit 0;; *) exit 1;; esac"
    server.wait_until_succeeds(
        f"{K} exec submitter -- /bin/sh -c {quote(denied)}", timeout=timedelta(seconds=60)
    )
    server.succeed(f"{K} label pod submitter hydra.io/submitter=true")
    server.wait_until_succeeds(f"{K} exec submitter -- {ready}", timeout=timedelta(seconds=60))


def evacuate(server, victim, survivor):
    # Remove actual Hydra service capacity, not the Kubernetes API or DNS.
    selector = "app.kubernetes.io/name"
    server.succeed(
        f"k3s kubectl cordon {victim}",
        f"{K} delete pods --field-selector spec.nodeName={victim} -l {selector} --wait=true",
    )
    for role in ("highs", "staging-cache", "eval-a", "eval-b", "scaler", "coordinator", "gateway"):
        server.succeed(f"{K} rollout status deployment/{role} --timeout=180s")
    # Both single evaluators and two replicas of each of the other five roles.
    server.wait_until_succeeds(
        f"{K} get pods -l {selector} -o json | jq -e '(.items | length) == 12 and "
        f'all(.items[]; .spec.nodeName == "{survivor}" and .metadata.deletionTimestamp == null and '
        'any(.status.conditions[]; .type == "Ready" and .status == "True"))\'',
        timeout=timedelta(seconds=180),
    )
    server.wait_until_succeeds(
        f"{K} exec submitter -- /bin/curl -q -fsS --max-time 5 {GATEWAY}/api/v1/ready",
        timeout=timedelta(seconds=60),
    )


def run(data, nodes, subtest, retry):
    if not __debug__:
        raise RuntimeError("NixOS deployment checks require Python assertions")
    assert set(nodes) == {"infra", "kube1", "kube2", "kube3", "kube4"}
    infra, server = nodes["infra"], nodes["kube1"]
    passwords = data["passwords"]
    with subtest("Bootstrap TLS PostgreSQL and read-only Garage access"):
        storage = Storage(
            infra=infra,
            garage_port=data["garagePort"],
            rds_host=data["writer"],
            tls_ca=data["tlsCa"],
            bootstrap_sql=Path(data["bootstrapSql"]).read_text(),
            admin_pw="admin-pass-k3s-01",
            ctrl_pw=passwords["control"],
            work_pw=passwords["worker"],
            eval_a_pw=passwords["eval-a"],
            eval_b_pw=passwords["eval-b"],
        )
        storage.start_storage()
        storage.bootstrap_local()
        publisher, receiver = storage.check_storage()
    with subtest("Start two service nodes and two tainted builder nodes"):
        start_k3s(data, nodes)
    with subtest("Interrupt and resume the grouped installation with the original evidence"):
        pins = install(server, passwords, publisher, receiver)
        assert set(pins) == {"worker-a", "worker-b"}
    with subtest("Check the non-root gateway's private credentials and ingress policy"):
        gateway_exec = f"{K} exec deployment/gateway -c gateway --"
        assert server.succeed(f"{gateway_exec} /bin/id -u").strip() == "1000"
        mode = server.succeed(f"{gateway_exec} /bin/stat -c %u:%a /run/hydra/postgres/pg_service.conf")
        assert mode.strip() == "1000:400", mode
        # Zone affinity is only a preference. Move a real evaluator even
        # when the scheduler selected the opposite node (or co-located both).
        victim = server.succeed(
            f"{K} get pods -l app.kubernetes.io/name=eval-b -o jsonpath='{{.items[*].spec.nodeName}}'"
        ).strip()
        assert victim in ("kube1", "kube2"), victim
        survivor = "kube2" if victim == "kube1" else "kube1"
        submitter(server, data["fleetRef"], survivor)
    with subtest(f"Evacuate {victim} and keep it cordoned through both new triggers"):
        evacuate(server, victim, survivor)

    def gateway(path, payload):
        data = "" if payload is None else "--json " + quote(json.dumps(payload))
        output = server.succeed(
            f"{K} exec submitter -- /bin/curl -q -sS {CURL_STATUS} --max-time 15 {data} {GATEWAY}{path}"
        )
        return curl_reply(path, output)

    def replicas(count):
        live = server.succeed(
            f"{K} get deployments -l {WORKERS} -o json | "
            "jq -ce '[.items[] | [.metadata.name, .metadata.uid, .spec.replicas]]'"
        )
        return sorted(json.loads(live)) == sorted([name, uid, count] for name, uid in pins.items())

    def drained(_last=False):
        empty = server.succeed(f"{K} get pods -l {WORKERS} -o json | jq '.items == []'")
        return empty.strip() == "true" and replicas(0)

    def active(_):
        pods = server.succeed(
            f"{K} get pods -l {WORKERS} -o json | "
            "jq -ce '[.items[] | select(.metadata.deletionTimestamp == null and "
            'any(.status.conditions[]?; .type == "Ready" and .status == "True")) | '
            '[.metadata.labels["hydra.io/worker"], .spec.nodeName]]\''
        )
        return sorted(json.loads(pods)) == [["worker-a", "kube3"], ["worker-b", "kube4"]] and replicas(1)

    with subtest("Real gateway demand wakes both pinned workers from zero"):
        assert drained()
        runs = [DemoRun(gateway, lane, f"k3s-demo-{lane}") for lane in "ab"]
        retry(active, timeout=timedelta(seconds=240))
        outputs = [run.wait(300) for run in runs]
        assert outputs[0] != outputs[1]
    with subtest("Wait for actual Pod removal, then replay both retained triggers"):
        retry(drained, timeout=timedelta(seconds=180))
        for run, output in zip(runs, outputs, strict=True):
            run.replay()
            assert run.wait(30) == output
        assert drained()

    server.succeed(f"cmp {STATE}/saved {STATE}/fleet-receipts.json")

    def recover(lane, trigger_id):
        history = server.succeed(
            f"jq -er .receipt_{lane}.managedWarmQueue.wireHistory {STATE}/fleet-receipts.json"
        ).strip()
        log = server.succeed(
            f"install-probe recover {lane} {quote(trigger_id)}", timeout=timedelta(seconds=180)
        )
        confirmed = confirmed_recovery(
            log, history=history, directory="/tmp/recovery", destination="eks-fleet-receiver"
        )
        return confirmed["path"]

    with subtest("Recover both signed outputs in new, read-only cache reader Pods"):
        infra.succeed("hydra-k3s-garage check-receiver-write")
        for run, output in zip(runs, outputs, strict=True):
            narinfo = Path(output).name[:32] + ".narinfo"
            infra.succeed(f"hydra-k3s-garage check-anonymous {quote(narinfo)}")
            run.recover(recover)
