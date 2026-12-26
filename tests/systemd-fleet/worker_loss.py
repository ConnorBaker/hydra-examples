"""One real lost assignment and the same proof requirements in either campaign."""

import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from runner import DemoRun
from settlement import ObservedGrant

from .evidence import Admissions
from .setup import BUSY, DIRECTORY, SCHEDULER, SOURCES, Fleet, held, serving, write


@dataclass(frozen=True, kw_only=True)
class WorkerCut:
    victim: Any
    process: Any
    slot: str
    fallback: Any
    claimant: str
    actor: str
    run: DemoRun


def lose_worker(fleet: Fleet, admissions: Admissions, operations, physical) -> WorkerCut:
    # Exercise both directions on existing installations. Fix the intended
    # victim and standby before the new trigger; do not infer them from a grant.
    reverse_hosts = not (fleet.lose_peer or fleet.boundaries)
    if reverse_hosts:
        failed_host, failed_slot, failed_id = fleet.worker1, 'worker-a', '19'
        fallback_host, fallback_slot, fallback_id = fleet.worker2, 'worker-b', '20'
    else:
        failed_host, failed_slot, failed_id = fleet.worker2, 'worker-b', '20'
        fallback_host, fallback_slot, fallback_id = fleet.worker1, 'worker-a', '19'
    assert operations == {'19': 81, '20': 82}
    for vm, slot_name, who in ((failed_host, failed_slot, failed_id), (fallback_host, fallback_slot, fallback_id)):
        assert fleet.endpoints['workers'][slot_name]['host'] == vm.name
        assert fleet.slots[slot_name]['claimant'] == fleet.configs[vm.name]['claimant'] == who

    with fleet.machines.subtest("Crash an executing systemd host; replan only with positive termination evidence"):
        # Reserve the other idle worker for fallback. Keep its gRPC endpoint up.
        print(f'Charged host loss: {failed_host.name}/{failed_id} -> {fallback_host.name}/{fallback_id}', flush=True)
        fleet.policy([fleet.active], [fallback_slot])
        assert fleet.reconcile()[fallback_host.name]["closed"]
        for vm in fleet.evaluators.values():
            vm.succeed(f"cp {SOURCES}/interrupted.nix {SOURCES}/b.nix")
        lost = DemoRun(fleet.gateway, "b", "systemd-host-loss", force=True)
        failed_host.wait_until_succeeds(BUSY, timeout=timedelta(seconds=90))
        dead, survivor = fleet.actors[failed_host.name], fleet.actors[fallback_host.name]
        original = fleet.launch_rows("s.held")
        assert len(original) == 1 and original[0][2:] == ["0", failed_id, "t", "claimed", dead, ""], original
        request, generation = original[0][:2]
        where = f"g.request_id={int(request)} AND g.generation={int(generation)}"
        boot = failed_host.succeed("cat /proc/sys/kernel/random/boot_id").strip()
        proc = failed_host.process
        assert proc is not None and proc.poll() is None and fleet.invocation(failed_host) == dead
        failed_host.succeed(BUSY)
        failed_host.crash()
        # QEMU's monitor quit waits for process exit. Loss of the route alone
        # would NOT establish this (see the earlier partition).
        assert proc.poll() is not None
        proof = f"qemu-exit-{proc.pid}"
        # The directory knows the original survivor. Keep reopening disabled
        # first, then change only this policy. No test gate for this transition.
        fleet.policy([fleet.active], [failed_slot])
        blocked = fleet.reconcile()
        held(blocked[failed_host.name], dead)
        standby = blocked[fallback_host.name]
        assert standby["action"] == "waitClosed" and standby["admitted"] is None, standby
        assert standby["live"] == standby["directoryWorker"] == survivor, standby
        fleet.policy([fleet.active], [failed_slot], reopen=True)
        resumed = fleet.reconcile()
        held(resumed[failed_host.name], dead)
        assert resumed[fallback_host.name]["reopened"], resumed
        assert serving(fleet.inspect_group()[fallback_host.name], survivor)
        cmd = f"{SCHEDULER} replan-lost-managed-warm-group {DIRECTORY}/lane-b-schedule.json {lost.trigger_id} {failed_id}"
        for args, reason in [
            (f"{dead} {fallback_id} --host-termination qemu {boot} timeout", "invalid termination proof"),
            (f"{dead} {fallback_id} --termination-evidence host-terminated:qemu:{boot}:{survivor}:{proof}", "actor mismatch"),
            (f"{survivor} {fallback_id} --host-termination qemu {boot} {proof}", "different worker instance"),
        ]:
            refusal = fleet.active.fail(f"{cmd} {args} 2>&1")
            assert reason in refusal, refusal
            assert fleet.launch_rows(where) == original
        if fleet.lose_peer:
            with fleet.machines.subtest(
                'Check the retained binding against the new controller and a simulated provider after QEMU exit'
            ):
                assert proc.poll() is not None
                write(
                    fleet.admin,
                    'provider',
                    dict(
                        binding=admissions.captured[failed_host.name],
                        inspection=fleet.inspect_report(),
                        instance=fleet.ssm_ids[failed_host.name],
                        state='terminated',
                    ),
                )
                proof_read = json.loads(fleet.admin.succeed('simulate-ec2 < /tmp/provider.json'))
                assert proof_read == dict(
                    account='123456789012',
                    region='us-east-2',
                    instanceId=fleet.ssm_ids[failed_host.name],
                    state='terminated',
                    requestId='qemu-stub',
                    invocation=dead,
                    claimant=failed_id,
                )
                # A claimant-level hold is not the exact assignment. Check the
                # entire live set separately. QEMU, not the stub, supplies proof.
                assert fleet.launch_rows('s.held') == original
        verified = f"{cmd} {dead} {fallback_id} --host-termination qemu {boot} {proof}"
        replanned = json.loads(fleet.active.succeed(verified))
        assert replanned == {
            "action": "replanned",
            "assignment": 1,
            "claimant": fallback_id,
            "operation": str(operations[fallback_id]),
        }, replanned
        fallback_host.wait_until_succeeds(BUSY, timeout=timedelta(seconds=90))
        evidence = f"host-terminated:qemu:{boot}:{dead}:{proof}"
        retired = [request, generation, "0", failed_id, "f", "retired-claimed", dead, evidence]
        expected = [retired, [request, generation, "1", fallback_id, "t", "claimed", survivor, ""]]
        assert fleet.launch_rows(where) == expected, fleet.launch_rows(where)
        # A late result on the retired assignment must be rejected by the
        # completion store itself, not just by the CLI's replan preflight.
        late = f"timeout 60 gate /tmp/{failed_host.name}.json late {request} {generation} 0"
        fleet.active.succeed(late)
        refusal = fleet.active.fail(verified + " 2>&1")
        assert "not a pending held assignment" in refusal, refusal
        assert fleet.launch_rows(where) == expected
        assert fleet.reconcile()[failed_host.name]["closed"]
        assert lost.wait(150) == fleet.outputs["interrupted"]
        lost.replay()
        fleet.active.succeed(late)
        fallback_host.succeed(f"test $(cat {fleet.outputs['interrupted']}) = interrupted")
        assert fleet.launch_rows(where)[0] == retired and not fleet.launch_rows("s.held")
        physical[lost.run_id, 0] = ObservedGrant(
            int(request), operations[failed_id], int(failed_id), dead, evidence
        )
        physical[lost.run_id, 1] = ObservedGrant(
            int(request), int(replanned['operation']), int(replanned['claimant']), survivor
        )
    return WorkerCut(
        victim=failed_host, process=proc, slot=failed_slot, fallback=fallback_host, claimant=fallback_id,
        actor=survivor, run=lost,
    )
