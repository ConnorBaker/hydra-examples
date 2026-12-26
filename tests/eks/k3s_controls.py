# Additional service-only drill. Same bootstrap, production images, external
# staging and roster as the load drill, but no nodes capable of running builds.
# Kubernetes supplies actual Pod CPU measurements and owns the scale writes.

from datetime import timedelta
import json
import shlex

from runner import DemoRun
from settlement import assignments, exact_evaluations, read_evidence

from k3s_cluster import Cluster, RECEIPTS


def resource(cluster: Cluster, kind, name):
    return json.loads(cluster.kube1.succeed(f'{cluster.k} get {kind}/{name} -o json'))


def ready_services(cluster: Cluster, name):
    selector = f'app.kubernetes.io/name={name}'
    rows = json.loads(cluster.kube1.succeed(
        f"{cluster.k} get pods -l {selector} -o json | jq -c '[.items[] | "
        'select(.metadata.deletionTimestamp == null and any(.status.conditions[]?; '
        '.type == "Ready" and .status == "True")) | [.metadata.name,.metadata.uid,.spec.nodeName]]' + "'"))
    return {pod: (identity, node) for pod, identity, node in rows}


def render_control(cluster: Cluster, name, expression):
    cluster.kube1.succeed('k3s-controls render ' + shlex.quote(expression) + f' > /tmp/{name}.json')


def rescaled(cluster: Cluster, name, size, *, above_target=False):
    events = json.loads(cluster.kube1.succeed(
        f'{cluster.k} get events --field-selector involvedObject.kind=HorizontalPodAutoscaler,involvedObject.name={name} -o json'))
    identity = resource(cluster, 'hpa', name)['metadata']['uid']
    return any(item['reason'] == 'SuccessfulRescale' and item['involvedObject']['uid'] == identity
               and (not above_target or 'cpu' in item['message'].lower())
               and f'size: {size}' in item['message'] for item in events['items'])


def exercise_cpu(cluster: Cluster, name, container):
    baseline = ready_services(cluster, name)
    assert len(baseline) == resource(cluster, 'deployment', name)['spec']['replicas'] == 2, baseline
    # One bounded CPU load in a real Pod, not a metric write or manual scale.
    # The load is sequential across roles and does not alter the Pod spec.
    target = next(p for p, (_, node) in baseline.items() if node == 'kube2')
    cluster.kube1.succeed(f'{cluster.k} exec {target} -c {container} -- /bin/bash -c '
                  + shlex.quote('until (( SECONDS >= 85 )); do :; done'), timeout=timedelta(seconds=130))
    cluster.kube1.wait_until_succeeds(f"{cluster.k} get hpa/{name} -o json | jq -e '.status.desiredReplicas == 3'",
                              timeout=timedelta(seconds=90))
    cluster.rollout(name)
    grown = ready_services(cluster, name)
    assert len(grown) == resource(cluster, 'deployment', name)['spec']['replicas'] == 3 and baseline.items() <= grown.items()
    assert rescaled(cluster, name, 3, above_target=True), name
    print(f'{name}: real CPU metric drove 2 -> 3; both original Pods retained', flush=True)


def replacements_ready(before, ready, floor):
    # Both pre-existing planners can already be on the survivor. A count
    # alone may be satisfied while the replacement is still starting.
    old = {uid for uid, _ in before.values()}
    current = {uid for uid, _ in ready.values()}
    return (len(current) >= floor and bool(current - old)
            and all(node == 'kube1' for _, node in ready.values()))


def wait_for_replacement(cluster: Cluster, role, before):
    floor = 3 if role in ('eval-a', 'highs') else 2

    def replaced(last):
        ready = ready_services(cluster, role)
        if last:
            print('Waiting for new ready Pod on survivor:', role, before, ready, flush=True)
        return replacements_ready(before, ready, floor)

    cluster.retry(replaced, timeout=timedelta(seconds=570))


def check_shared_evaluations(record, requests, evidence):
    primary, recovery = record['authorities']
    assert primary and recovery and primary != recovery
    assert record['evaluationRouting'] == 'shared-v1' and record['successors'] == {'a': 'b', 'b': 'b'}
    expected = {r.run_id: (r.lane, r.trigger_id) for r in requests}
    assert len(expected) == 2 and {r.lane for r in requests} == {'a', 'b'}
    # Compare registrations, journal rows, producer bindings, releases and
    # child citations using the same evidence contract as the EC2 drill.
    selected, held = exact_evaluations(evidence, expected, None, shared=True)
    assert not held
    profiles = set()
    for run in requests:
        lane = run.lane
        rule = record['receipt_' + lane]['managedWarmQueue']['rule']
        assert rule['authority'] == primary and rule['profile'] == 'lane-' + lane
        assert selected[run.run_id].endswith(f'-hydra-fleet-{lane}.drv')
        grants = assignments(evidence['lanes'][lane]['ledger'], managed=False)
        grant = grants[run.run_id, 0]
        descriptor = json.loads(json.loads(grant[-2]['descriptor'])['work'])
        assert descriptor['authority'] == primary
        profiles.add(descriptor['profileBinding'])
    assert len(profiles) == 2 and all(profiles), 'expected two distinct profile bindings'


def wait_for_delivery(cluster: Cluster, request):
    def delivered(last):
        run = request.read()
        if last:
            print('Waiting for shared evaluation and child:', run, flush=True)
        assert run['evaluation']['status'] not in ('failed', 'cancelled'), run
        return run['evaluation']['status'] == 'succeeded' and len(run['builds']) == 1

    cluster.retry(delivered, timeout=timedelta(seconds=150))


def run(cluster: Cluster, staging_pub, input_options):
    with cluster.subtest('Install five real HPAs with metrics-server; all worker Deployments remain cold'):
        args = ('let b = builtins.fromJSON (builtins.readFile /tmp/boot.json); '
                's = builtins.fromJSON (builtins.readFile /tmp/sources.json); in ')
        render_control(cluster, 'listeners', args + 'f.mkEvaluators {'
                       f' image = "{cluster.fleet_ref}"; authorities = b.authorities; sources = s; zones = ["az-a" "az-b"]; }}')
        render_control(cluster, 'foundation', f'f.mkFoundation {{ image = "{cluster.fleet_ref}"; includeBuiltInStaging = false; }}')
        cluster.kube1.succeed('k3s-controls preflight < /tmp/listeners.json', 'k3s-controls apply < /tmp/foundation.json')
        assert not cluster.kube1.succeed(f'{cluster.k} get deployment/staging-cache --ignore-not-found -o name').strip()
        # Install actual worker UIDs so the controller is configured exactly as
        # in the load profile. Never instantiate a warm worker in this drill.
        workers_expr = args + 'f.mkBuilders {' + (
            f' workerImage = "{cluster.worker_ref}"; receiptA = b.receipt_a; cacheBucket = "{cluster.garage_bucket}"; '
            f'region = "{cluster.garage_region}"; cacheEndpoint = "http://infra:{cluster.garage_port}"; compression = "none"; '
            f'cacheCredentialsSecret = "hydra-cache-credentials"; warmWorkers = []; {input_options} '
            f'trustedPublicKeys = [ "{staging_pub}" ]; }}')
        cluster.kube1.succeed('render-eks-fleet-manifest ' + shlex.quote(workers_expr) + ' > /tmp/builders.json',
                      'k3s-controls apply < /tmp/listeners.json', 'install-probe create-workers')
        render_control(cluster, 'controllers', args + 'f.mkControlPlane {'
                       f' image = "{cluster.fleet_ref}"; receiptA = b.receipt_a; receiptB = b.receipt_b; sources = s; '
                       'authorities = b.authorities; '
                       'deploymentUids = builtins.fromJSON (builtins.readFile /tmp/installation/worker-deployments.json); '
                       'warmWorkers = []; }')
        cluster.kube1.succeed('k3s-controls apply < /tmp/controllers.json')
        targets = {'eval-a', 'eval-b', 'highs', 'coordinator', 'gateway'}
        installed = json.loads(cluster.kube1.succeed(f'{cluster.k} get hpa -o json'))['items']
        assert {item['metadata']['name'] for item in installed} == targets
        for hpa in installed:
            assert any(cond['type'] == 'ScalingActive' and cond['status'] == 'True' for cond in hpa['status']['conditions'])
            assert (hpa['spec']['minReplicas'], hpa['spec']['maxReplicas']) == (2, 3)
        roles = sorted(targets | {'scaler'})
        for component in roles:
            cluster.rollout(component)
            initial = ready_services(cluster, component)
            assert {node for _, node in initial.values()} == {'kube1', 'kube2'}, (component, initial)
        print('Five active CPU HPAs, six real service Deployments spread across both eligible zones', flush=True)

    with cluster.subtest('Drive listener and planner growth independently; no evaluator shrink or rollout on reinstall'):
        exercise_cpu(cluster, 'eval-a', 'evaluator')
        scaled = ready_services(cluster, 'eval-a')
        exercise_cpu(cluster, 'highs', 'planner')
        cluster.kube1.wait_until_succeeds(f"{cluster.k} get hpa/eval-a -o json | jq -e '"
                                  '.spec.behavior.scaleDown.selectPolicy == "Disabled" and .status.currentReplicas == 3 '
                                  'and .status.desiredReplicas == 3 and (.status.currentMetrics[] | '
                                  'select(.type == "Resource") | (.resource.current.averageUtilization // 100) < 40)' + "'",
                                  timeout=timedelta(seconds=120))
        cluster.kube1.wait_until_succeeds(f"{cluster.k} get pdb/eval-a -o json | jq -e '"
                                  ".status.currentHealthy == 3 and .status.disruptionsAllowed == 0'")
        cluster.kube1.succeed('k3s-controls preflight < /tmp/listeners.json',
                      'k3s-controls apply < /tmp/listeners.json', 'k3s-controls apply < /tmp/foundation.json')
        assert scaled == ready_services(cluster, 'eval-a')
        assert len(ready_services(cluster, 'highs')) == 3
        assert len(ready_services(cluster, 'eval-b')) == 2
        change = '(.items[] | select(.kind == "Deployment" and .metadata.name == "eval-a") | .spec.template.metadata.annotations.trial) = "mutated"'
        error = cluster.kube1.fail(f'jq {shlex.quote(change)} /tmp/listeners.json | k3s-controls apply 2>&1')
        assert 'Changing eval-a requires separate fenced evaluator maintenance' in error, error
        assert scaled == ready_services(cluster, 'eval-a')
        print('Idle listener stayed at three; exact reinstall retained Pod UIDs, changed template refused', flush=True)

    with cluster.subtest('Keep the second service node down; wait for Kubernetes replacement and ready routes'):
        # Abruptly remove the agent with no producer in flight. Do not delete a
        # Node, force finalizers, uncordon anything, or change tolerations.
        previous = {role: ready_services(cluster, role) for role in roles}
        for role, before in previous.items():
            assert {node for _, node in before.values()} == {'kube1', 'kube2'}, (role, before)
        cluster.kube2.crash()
        for role in roles:
            wait_for_replacement(cluster, role, previous[role])
        cluster.kube1.succeed(f'{cluster.k} exec deployment/gateway -c gateway -- /bin/curl -fsS http://127.0.0.1:8080/api/v1/ready | jq -e .ready',
                      f"{cluster.k} get deploy -l hydra.io/autoscale=true -o json | jq -e '"
                      "(.items | length) == 8 and all(.items[]; .spec.replicas == 0)'")
        print('K3s replaced all six service roles on the survivor; three eval-a Pods, gateway ready, eight workers cold', flush=True)

    with cluster.subtest('Allow the real downscale window to elapse without touching the scale subresource'):
        # In addition to stabilization, metrics from a failed node may need to
        # recover. Require a positive observation rather than a fixed delay.
        cluster.kube1.wait_until_succeeds(
            f"{cluster.k} get hpa/highs -o json | jq -e '"
            '.spec.behavior.scaleDown.stabilizationWindowSeconds == 600 and '
            'any(.status.conditions[]?; .type == "ScalingActive" and .status == "True") and '
            '.status.currentReplicas == 2 and .status.desiredReplicas == 2' + "'",
            timeout=timedelta(seconds=720))
        assert rescaled(cluster, 'highs', 2) and len(ready_services(cluster, 'highs')) == 2
        assert resource(cluster, 'deployment', 'eval-a')['spec']['replicas'] == 3 and len(ready_services(cluster, 'eval-a')) == 3
        assert not rescaled(cluster, 'eval-a', 2)
        print('Automatic planner downscale 3 -> 2; evaluation pool kept all three after node loss', flush=True)

    with cluster.subtest('Both jobsets evaluate on the shared primary after node loss; recovery stays unused'):
        # Submit only after the cold, CPU and replacement checks. The scaler can
        # request builders now, but there are no builder nodes in this fixture.
        record = json.loads(cluster.kube1.succeed(f'cat {RECEIPTS}'))
        requests = [DemoRun(cluster.gateway, lane, 'shared-primary-' + lane) for lane in ('a', 'b')]
        for request in requests:
            wait_for_delivery(cluster, request)
            request.replay()
        check_shared_evaluations(record, requests, read_evidence(cluster.rows))
        print('demo/a and demo/b: two registered invocations and profiles on journal_a; journal_b unused', flush=True)
