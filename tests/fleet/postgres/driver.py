"""Run one disposable PostgreSQL scenario against the selected Hydra packages."""

import time
from contextlib import ExitStack
from pathlib import Path

from fixture import Inputs
from runner import DemoRun
from settlement import exact_evaluations, read_evidence

from .checkpoint import checkpoint_race
from .entry import pre_entry
from .exhaustion import repeat_takeover
from .expansion import reserve_without_grant
from .fallback import fallback_race
from .fleet import Fleet, Services
from .historical import historical_reads
from .history import handover_test
from .late_evaluator import late_evaluator
from .migration import migrate
from .outage import evaluator_outage
from .parallel_journal import parallel_transfer
from .placement import (
    charged_lock_test,
    schedule_burst,
    scheduler_stop,
    verify_cold_placements,
)
from .provision import configure, prepare_audits, provision
from .replanning import (
    claimed_fallback,
    retry_after_loss,
    unused_fallback,
    worker_controls,
)
from .reverse import reverse_succession
from .runtime import Lab, wait_for
from .scheduler_profile import profile_pass
from .shared_evaluation import shared_delivery
from .takeover import accounting, takeover, verify_rescued_grant


def scenario(inputs: Inputs, cleanup: ExitStack, machines, *, service_file: str, work: Path):
    if not __debug__:
        raise RuntimeError('PostgreSQL fixtures require Python assertions')
    assert machines is None
    lab = Lab.open(inputs, cleanup, work, service_file)
    fleet = configure(provision(lab))
    prepare_audits(lab)
    if lab.options.expansion and lab.options.migration == 'installed':
        reserve_without_grant(fleet)
    if lab.options.shutdown:
        return scheduler_stop(fleet)
    return exercise(fleet, Services.start(fleet))


def budget_trial(fleet: Fleet, settings: dict):
    from budget import BudgetTrial

    lab, install = fleet.lab, fleet.install
    return BudgetTrial(
        work=lab.work, receipts={'a': install.receipt_a, 'b': install.receipt_b}, authority=install.authorities[0],
        record=install.record, refuse=install.refuse, cfg_files=fleet.cfg_files, reconciler_bin=fleet.reconciler,
        issuer_bin=lab.paths['issuer'], nix_cfg=lab.nix_cfg, read_rows=lab.read_rows, wait_for=wait_for,
        evidence=lambda: read_evidence(lab.read_rows), exact_evaluations=exact_evaluations,
        submit_run=lambda lane, trigger: DemoRun(fleet.gateway, lane, trigger, force=True),
        **settings,
    ).run()


def exercise(fleet: Fleet, services: Services):
    lab = fleet.lab
    options, paths = lab.options, lab.paths
    if options.budget is not None:
        return budget_trial(fleet, options.budget)
    if options.gateway_lookup:
        from gateways import gateway_lookup

        return gateway_lookup(fleet, services)
    # A nested v2 history installation may share its evaluator. Do not
    # replace that half of the handover with the ordinary shared trial.
    if options.shared and not options.handover:
        if options.listener_drain:
            from drain import drain_listener

            return drain_listener(fleet, services, fleet.gateway)
        return shared_delivery(fleet, services, fleet.gateway)
    if options.checkpoint is not None:
        return checkpoint_race(fleet, fleet.gateway, fleet.wait_transferred, options.checkpoint)
    if options.handover:
        return handover_test(fleet, fleet.gateway, paths['history_client'], lab.lean('history_worker'),
                             paths['next_cluster'] if options.old_stream else '', shared=options.shared)
    if options.outage:
        return evaluator_outage(fleet, services, fleet.gateway, lab.lean('history_worker'))
    if options.historical_reads:
        return historical_reads(fleet, services, fleet.gateway, fleet.wait_transferred)
    if options.profile is not None:
        return profile_pass(fleet, options.profile, fleet.gateway, fleet.wait_transferred,
                            paths.get('timing_server', ''), paths.get('timing_client', ''), paths.get('timing_claim', ''))
    if options.parallel_journal is not None:
        return parallel_transfer(fleet, services, fleet.gateway, options.parallel_journal)
    if options.reverse == 'late':
        return late_evaluator(fleet, services, fleet.gateway)
    if options.reverse:
        returning = reverse_succession(fleet, services, options.reverse == 'legacy', fleet.gateway)
        if options.reverse in ('repeat', 'headroom'):
            repeat_takeover(fleet, returning, fleet.gateway, options.reverse == 'headroom')
        return
    if options.fallback:
        return fallback_race(fleet, paths['inspect'], paths['replan'])
    return placement_trial(fleet, services)


def placement_trial(fleet: Fleet, services: Services):
    lab = fleet.lab
    options, paths = lab.options, lab.paths
    if options.load or options.expansion:
        for lane in fleet.install.sources:
            (lab.work / f'{lane}.nix.done').touch()
    if options.migration in ('cold', 'before-install'):
        return migrate(fleet, services, {}, options.additions, paths['render_load'])

    burst_start = time.monotonic()
    burst, samples = schedule_burst(fleet)
    if options.charged_stop:
        return charged_lock_test(fleet, services, burst)
    if options.expansion:
        return migrate(fleet, services, burst, options.additions, paths['render_load'])
    if options.entry:
        return pre_entry(fleet, burst, lab.lean('entry_probe'), paths['inspect'], paths['replan'])
    before = verify_cold_placements(fleet, samples)
    if options.load:
        return

    spot_cfg, spot_tid = unused_fallback(fleet, burst, before)
    recovery = worker_controls(fleet)
    claimed_fallback(fleet, spot_cfg, spot_tid)
    retry_id = retry_after_loss(fleet, burst)
    death = takeover(fleet, services, burst_start)
    verify_rescued_grant(fleet, retry_id, recovery)
    accounting(fleet, burst, death)
