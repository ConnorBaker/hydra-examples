"""Correlate release with the specific evaluator container killed on the survivor."""

import json
import re
import shlex

from release import verify_evaluator_release
from settlement import _LEDGER

from k3s_cluster import Cluster


# A missing Deployment or a zero desired count alone does not identify a
# dead container. Verify the live task and its cgroup on the actual node.
def evaluator_victim(cluster: Cluster, cid, request):
    [pod] = json.loads(cluster.kube1.succeed(f'{cluster.k} get pods -l app.kubernetes.io/name=eval-a -o json'))['items']
    uid = pod['metadata']['uid']
    assert pod['spec']['nodeName'] == cluster.kube1.name and re.fullmatch('[0-9a-f-]{36}', uid)
    assert pod['metadata'].get('deletionTimestamp') is None
    assert cluster.kube1.succeed(f'k3s crictl ps --label io.kubernetes.pod.uid={uid} -q').split() == [cid]
    pid = cluster.kube1.succeed(f'k3s crictl inspect {cid} | jq -er .info.pid').strip()
    assert pid.isdecimal() and int(pid) > 1
    group = cluster.kube1.succeed(f'cat /proc/{pid}/cgroup').strip().removeprefix('0::')
    assert group.startswith('/') and uid in group.replace('_', '-') and cid in group, (uid, cid, group)
    events = '/sys/fs/cgroup' + group + '/cgroup.events'
    cluster.kube1.succeed(f'grep -qx "populated 1" {shlex.quote(events)}')
    rows = map(json.loads, cluster.rows('ledger_a', _LEDGER).splitlines())
    [first] = [r for r in rows if r[0] == request.run_id and r[5] == 0]
    assert first[2] == 'pending' and first[6] and first[7] == 1
    return uid, events, cid, first[4]


def retire_evaluator(cluster: Cluster, victim, request):
    uid, events, cid, op = victim
    assert not cluster.kube1.succeed(f'k3s crictl ps --label io.kubernetes.pod.uid={uid} -q').strip()
    cluster.kube1.succeed(f'test ! -e {shlex.quote(events)} || grep -qx "populated 0" {shlex.quote(events)}',
                  f"{cluster.k} get pods -l app.kubernetes.io/name=eval-a -o json | jq -e '.items == []'")
    # A local CRI observation for the VM test, not a remote operator
    # termination authority. Use the exact container, not the node name.
    evidence = (request.lane, request.run_id, op, ['--host-termination', 'k3s', uid, f'cri-exit-{cid}'])

    def issue(action, *args):
        config = '/tmp/standalone-successor.json'
        command = shlex.join(['/bin/hydra-evaluation-reconciler-postgres', '--' + action,
                              config, request.trigger_id, *args])
        shell = "umask 077; /bin/jq 'del(.managedSuccessorPolicy)' /run/hydra/config/reconcile-a.json > "
        shell += config + ' && exec ' + command
        rc, out = cluster.kube1.execute(f'timeout 40 {cluster.k} exec deployment/coordinator -c reconciler-a -- '
                                f'/bin/bash -c {shlex.quote(shell)} 2>/run/settle-error')
        return rc, out, cluster.kube1.succeed('cat /run/settle-error')

    return verify_evaluator_release(cluster.rows, issue, request.lane, request.run_id, request.trigger_id, evidence)
