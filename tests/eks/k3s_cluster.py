"""The named K3s test machines and host-side Kubernetes operations for one run."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
import json
import shlex
import time
from typing import Any


RECEIPTS = "/tmp/installation/fleet-receipts.json"
PINNED_UIDS = "/tmp/installation/worker-deployments.json"


@dataclass(frozen=True, kw_only=True)
class Cluster:
    infra: Any
    kube1: Any
    kube2: Any
    builders: Mapping[str, Any]
    subtest: Callable
    retry: Callable
    namespace: str
    fleet_ref: str
    worker_ref: str
    garage_bucket: str
    garage_region: str
    garage_port: int
    tls_ca: str
    external_staging: bool
    elastic: bool
    shared_evaluation: bool

    @property
    def k(self):
        return f"k3s kubectl -n {self.namespace}"

    def rows(self, db, query):
        cmd = f'psql -XqAtw -v ON_ERROR_STOP=1 -d {db} -c {shlex.quote(query)}'
        return self.infra.succeed('su - postgres -c ' + shlex.quote(cmd))

    def rollout(self, dep, timeout=180):
        status, out = self.kube1.execute(f"{self.k} rollout status deployment/{dep} --timeout={timeout}s")
        if status != 0:
            diag = self.kube1.execute(
                f"{self.k} get pods -o wide; echo '=== DESCRIBE ==='; "
                f"{self.k} describe pods -l app.kubernetes.io/name={dep}; echo '=== LOGS ==='; "
                f"{self.k} logs -l app.kubernetes.io/name={dep} --all-containers --tail=100; echo '=== PREV LOGS ==='; "
                f"{self.k} logs -l app.kubernetes.io/name={dep} --all-containers --previous --tail=100"
            )[1]
            raise AssertionError(f"rollout {dep} failed:\n{out}\n{diag}")

    def wait_images(self, name, member, expected):
        def ready(last):
            status, out = member.execute("k3s ctr images list --quiet", timeout=timedelta(seconds=30))
            present = set(out.splitlines())
            missing = [img for img in expected if img not in present]
            if not any(img.startswith("docker.io/rancher/mirrored-pause:") for img in present):
                missing.append("docker.io/rancher/mirrored-pause")
            if last and (status or missing):
                raise AssertionError(f"{name}: status={status} missing={missing} present={sorted(present)}")
            return status == 0 and not missing
        self.retry(ready, timeout=timedelta(seconds=240))

    def run_helper(self, name, args, stdin_data="", sa="", root=False, pg_sec="hydra-postgres-control", extra_vols=None, extra_mounts=None, extra_env=None):
        sec = {"runAsUser": 0} if root else {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000}
        use_stdin = bool(stdin_data)
        container = {
            "name": name,
            "image": self.fleet_ref,
            "args": args,
            "stdin": use_stdin,
            "stdinOnce": use_stdin,
            "securityContext": {"readOnlyRootFilesystem": not root},
            "volumeMounts": [
                {"name": "tmp", "mountPath": "/tmp"},
            ] + ([{"name": "pg", "mountPath": "/run/hydra/postgres", "readOnly": True}] if root else []) + (extra_mounts or []),
        }
        if extra_env:
            container["env"] = extra_env
        spec = {
            "automountServiceAccountToken": False,
            "securityContext": sec,
            "containers": [container],
            "volumes": [
                {"name": "tmp", "emptyDir": {}},
            ] + ([{"name": "pg", "secret": {"secretName": pg_sec, "defaultMode": 256}}] if root else []) + (extra_vols or []),
        }
        if sa:
            spec["serviceAccountName"] = sa
        ov = json.dumps({"spec": spec})
        if use_stdin:
            cmd = f"{self.k} run {shlex.quote(name)} --rm -i --quiet --restart=Never --image={shlex.quote(self.fleet_ref)} --overrides={shlex.quote(ov)}"
            self.kube1.succeed(f"cat <<'EOF_HELPER_IN' > /tmp/helper-in\n{stdin_data}\nEOF_HELPER_IN")
            return self.kube1.succeed(f"{cmd} < /tmp/helper-in", timeout=timedelta(seconds=180))
        self.kube1.succeed(f"{self.k} delete pod {shlex.quote(name)} --ignore-not-found")
        self.kube1.succeed(f"{self.k} run {shlex.quote(name)} --restart=Never --image={shlex.quote(self.fleet_ref)} --overrides={shlex.quote(ov)}")
        self.kube1.wait_until_succeeds(
            f"p=$({self.k} get pod {shlex.quote(name)} -o jsonpath='{{.status.phase}}'); [ \"$p\" = Succeeded ] || [ \"$p\" = Failed ]",
            timeout=timedelta(seconds=120),
        )
        phase = self.kube1.succeed(f"{self.k} get pod {shlex.quote(name)} -o jsonpath='{{.status.phase}}'").strip()
        out = self.kube1.succeed(f"{self.k} logs {shlex.quote(name)}")
        self.kube1.succeed(f"{self.k} delete pod {shlex.quote(name)} --ignore-not-found")
        assert phase == "Succeeded", f"{name} failed ({phase}): {out}"
        return out

    def gateway(self, path, payload):
        data = "" if payload is None else "--json " + shlex.quote(json.dumps(payload))
        # Record the response body when diagnosing a failed observation. Do
        # not retry trigger submissions, invalid JSON, or assertion failures.
        for attempt in range(3):
            client = "deployment/gateway -c gateway" if self.elastic else "submitter"
            host = "127.0.0.1" if self.elastic else f"gateway.{self.namespace}.svc.cluster.local"
            out = self.kube1.succeed(
                f"{self.k} exec {client} -- /bin/curl -sS -w '%{{http_code}}' --max-time 15 {data} "
                f"http://{host}:8080{path}"
            ).rstrip()
            status, body = out[-3:], out[:-3]
            if status in ('200', '202'):
                return json.loads(body)
            print('Gateway error:', path, status, body[:1000], 'attempt', attempt + 1)
            # Collect the two Pod names and their timestamps even if a GET
            # succeeds on retry. The generic HTTP body alone cannot tell us
            # which gateway failed. Keep diagnostic collection best-effort.
            if attempt == 0:
                print(self.kube1.execute(
                    f'{self.k} --request-timeout=5s logs -l app.kubernetes.io/name=gateway '
                    '-c gateway --prefix --timestamps --tail=15')[1])
            if payload is not None or status != '500' or attempt == 2:
                raise AssertionError(f'{path}: HTTP {status}')
            time.sleep(1)

    def inspect_grants(self, request, key, operation, state='pending'):
        # Exercise the deployed scheduler and the operator's exact parser.
        reply = json.loads(self.kube1.succeed(
            f"replan-probe inspect-assignment --lane {request.lane} --trigger-id {shlex.quote(request.trigger_id)}"))
        assert reply['lane'] == request.lane and reply['trigger'] == request.trigger_id, reply
        assert reply['invocation'] == str(request.run_id) and reply['request'] == str(key), reply
        assert reply['state'] == state and reply['generation'] == '0' and reply['winning'] == str(operation), reply
        return [g for g in reply['assignments'] if g['assignment'] is not None]
