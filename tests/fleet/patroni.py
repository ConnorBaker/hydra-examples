# Independent of any HAProxy and of the DB leader's view of itself.

from datetime import timedelta


local_db = 'psql -XqAtw -v ON_ERROR_STOP=1 -h /var/lib/patroni -U postgres -d postgres'


def live_writer(probe_host, excluded=None, *, db_nodes, db_addresses):
    # Wait for exactly one primary with a streaming synchronous peer. Check
    # the Patroni REST result independently from HAProxy and SQL routing.
    candidates = [name for name in db_nodes if name != excluded]
    probes = '; '.join(f'if curl -fs --max-time 2 http://{db_addresses[name]}:8008/primary >/dev/null; then echo {name}; fi'
                       for name in candidates)
    result = probe_host.wait_until_succeeds(f'out=$({probes}); test "$(echo "$out" | grep -c ^db)" = 1 && echo "$out"',
                                          timeout=timedelta(seconds=150)).strip()
    node = db_nodes[result]
    # A wildcard synchronous_standby_names allows a commit before Patroni
    # has registered a promotion candidate. Gate the DBA step on both views.
    synced = node.wait_until_succeeds('hydra-patroni-ready', timeout=timedelta(seconds=100)).strip()
    assert synced in candidates and synced != result, (result, synced)
    candidate = db_nodes[synced]
    candidate.wait_until_succeeds(f'hydra-patroni-ready --standby {synced}', timeout=timedelta(seconds=30))
    # The primary's view of a streaming synchronous peer is not itself
    # the local replay predicate that upstream requires at pre_promote.
    check = ("SELECT pg_is_in_recovery() AND NOT pg_is_wal_replay_paused() "
             "AND pg_last_wal_replay_lsn() >= pg_last_wal_receive_lsn()")
    candidate.wait_until_succeeds(f'{local_db} -c "{check}" | grep -x t', timeout=timedelta(seconds=30))
    return node, candidate
