"""Correlate a real builder process with its Pod UID, live container and cgroup."""

import re
import shlex


def running_build(machine):
    # Match the actual sleep process, not Linux's short comm, the worker,
    # or the surrounding shell. The parent is the demo builder; its literal
    # printf argument identifies the job without reading /proc/*/environ.
    lines = machine.succeed("ps -eww -o pid=,ppid=,args= | grep -F /bin/sleep || :")
    procs = {pid: (ppid, argv) for pid, ppid, argv in (line.split(None, 2) for line in lines.splitlines())}
    found = []
    for pid, (ppid, argv) in procs.items():
        if re.fullmatch(r'/nix/store/[^ ]+/bin/sleep 75', argv):
            parent = procs.get(ppid, ('', ''))[1]
            match = re.search(r' ([ab]|load-(?:[0-9]|10)) > ', parent)
            assert match, (machine.name, pid, parent)
            found.append((pid, match[1]))
    assert len(found) <= 1, (machine.name, found)
    return found[0] if found else None


def live_container(machine, pod, job):
    # API absence and an empty filtered CRI query can both be false
    # positives. Prove the same query and the host cgroup identified the
    # *running* builder, then check both at the actual loss boundary.
    uid = pod['metadata']['uid']
    assert re.fullmatch('[0-9a-f-]{36}', uid) and pod['spec']['nodeName'] == machine.name
    [cid] = machine.succeed(f'k3s crictl ps --label io.kubernetes.pod.uid={uid} -q').split()
    assert re.fullmatch('[0-9a-f]{64}', cid), cid
    assert running_build(machine) == job
    group = machine.succeed(f'cat /proc/{int(job[0])}/cgroup').strip().removeprefix('0::')
    assert group.startswith('/') and uid in group.replace('_', '-') and cid in group, (uid, cid, group)
    events = '/sys/fs/cgroup' + group + '/cgroup.events'
    machine.succeed(f'grep -qx "populated 1" {shlex.quote(events)}')
    return uid, events


def require_container_gone(machine, identity):
    uid, events = identity
    assert not machine.succeed(f'k3s crictl ps --label io.kubernetes.pod.uid={uid} -q').strip()
    assert not running_build(machine)
    probe = shlex.quote(events)
    machine.succeed(f'test ! -e {probe} || grep -qx "populated 0" {probe}')
