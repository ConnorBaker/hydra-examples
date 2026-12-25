"""A complete commit, a deliberate pause, and an unpaused partial WAL record.

No edited WAL, promotion, cluster manager or forced election. PostgreSQL's
background writer can flush complete pages while an uncommitted record still
has its last bytes only in the primary's buffers. Prove the actual record
boundaries *after* it finishes, not just the alignment of a sampled LSN.
"""
import os
import subprocess
import time

import psycopg2


def query(connection, sql, args=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, args)
        if cursor.description:
            [row] = cursor.fetchall()
            return row


def wait_for(sample, ready):
    end = time.monotonic() + 8
    while True:
        value = sample()
        if ready(value):
            return value
        if time.monotonic() >= end:
            raise AssertionError(value)
        time.sleep(0.05)


def position():
    return query(reader, """SELECT pg_is_in_recovery(), pg_get_wal_replay_pause_state(),
        pg_last_wal_replay_lsn(), pg_last_wal_receive_lsn(), (SELECT array_agg(id ORDER BY id) FROM marker)""")


def guard(label, sample, allowed):
    assert position() == sample
    run = subprocess.run(['./guard'], env=os.environ | {'PGHOST': target}, capture_output=True, timeout=4)
    # Compare the guard's own snapshot to the two independent reads.
    expected = b''
    if not allowed:
        recovery, state, replay, received, _ = sample
        assert recovery and state in ('paused', 'not paused')
        paused = 't' if state == 'paused' else 'f'
        expected = (f'hydra-registry-replay refused promotion: in_recovery=t wal_replay_paused={paused} '
                    f'replay_lsn={replay} receive_lsn={received}\n').encode()
    assert (run.returncode, run.stdout, run.stderr) == (0 if allowed else 1, b'', expected), run
    assert position() == sample
    print(f'H7: {label}: guard={run.returncode} recovery/pause/replay/received/visible={sample}')


def offset(lsn):
    hi, lo = lsn.split('/')
    return (int(hi, 16) << 32) + int(lo, 16)


def caught_up(label, ids):
    (committed,) = query(writer, 'SELECT pg_current_wal_flush_lsn()')
    sample = wait_for(position, lambda r: r[:2] == (True, 'not paused') and r[4] == ids
                      and r[2] == r[3] and offset(r[2]) >= offset(committed))
    guard(label, sample, True)
    return sample[2]


target = os.path.join(os.environ['TMPDIR'], 'target')
writer = psycopg2.connect(connect_timeout=3)
reader = psycopg2.connect(host=target, connect_timeout=3)
writer.autocommit = reader.autocommit = True
wait_for(lambda: query(writer, """SELECT count(*) FROM pg_stat_replication
    WHERE application_name='witness' AND state='streaming' AND sync_state='sync'"""), lambda r: r == (1,))
assert query(writer, "SELECT current_setting('synchronous_commit'),current_setting('fsync'),current_setting('wal_level')") == (
    'remote_apply', 'on', 'replica')
query(writer, 'INSERT INTO marker VALUES (1)')
caught_up('synchronous commit', [1])

# Known complete transaction waiting only for replay. Use the same local
# synchronous_commit override as the journal on this pin, on this row only.
query(reader, 'SELECT pg_wal_replay_pause()')
wait_for(position, lambda r: r[1] == 'paused')
query(writer, "BEGIN; SET LOCAL synchronous_commit='on'; INSERT INTO marker VALUES (2); COMMIT")
(flushed,) = query(writer, 'SELECT pg_current_wal_flush_lsn()')
paused = wait_for(position, lambda r: offset(r[3]) >= offset(flushed) > offset(r[2]))
assert paused[:2] == (True, 'paused') and paused[4] == [1]
guard('paused with complete commit', paused, False)
query(reader, 'SELECT pg_wal_replay_resume()')
before = caught_up('resumed', [1, 2])

# No pause, disconnect, file edits or simulated LSNs. Keep the transaction
# open until its prefix reaches the standby, without committing the marker.
query(writer, 'BEGIN; INSERT INTO marker VALUES (3)')
(end_lsn,) = query(writer, "SELECT pg_logical_emit_message(true,'replay-lab',repeat('x',20000))")
(block,) = query(writer, "SELECT setting::int FROM pg_settings WHERE name='wal_block_size'")
gap = wait_for(position, lambda r: offset(before) < offset(r[2]) < offset(r[3]) < offset(end_lsn))
assert gap[:2] == (True, 'not paused') and gap[4] == [1, 2]
assert offset(gap[3]) % block == 0 and offset(gap[3]) == offset(end_lsn) // block * block
guard('partial record', gap, False)
query(writer, 'COMMIT')
final = caught_up('whole record and commit', [1, 2, 3])
record = """SELECT start_lsn, end_lsn, record_length FROM pg_get_wal_records_info(%s,%s)
            WHERE start_lsn <= %s::pg_lsn AND %s::pg_lsn < end_lsn"""
args = (before, final, gap[3], gap[3])
start, end, size = query(writer, record, args)
assert (start, end, size) == query(reader, record, args)
assert offset(gap[2]) <= offset(start) < offset(gap[3]) < offset(end) and end == end_lsn and size > 20000
print(f'H7: received {gap[3]} strictly inside {size}-byte record {start}..{end} on both members')

# Repeat the partial record, but now lose the only writer before COMMIT.
# No abort, clean checkpoint, standby restart, manual WAL adjustment or
# promotion. Demonstrate what remains when the next bytes cannot arrive.
reader_pid = reader.get_backend_pid()
control = 'SELECT timeline_id FROM pg_control_checkpoint()'
timeline = query(writer, control)
query(writer, 'BEGIN; INSERT INTO marker VALUES (4)')
(limit,) = query(writer, "SELECT pg_logical_emit_message(true,'replay-lab',repeat('y',20000))")
cut = wait_for(position, lambda r: offset(final) < offset(r[2]) < offset(r[3]) < offset(limit))
assert cut[:2] == (True, 'not paused') and cut[4] == [1, 2, 3]
assert offset(cut[3]) == offset(limit) // block * block
assert query(writer, 'SELECT pg_current_wal_flush_lsn(), pg_current_wal_insert_lsn()') == (cut[3], limit)
subprocess.run(['pg_ctl', '-D', 'writer', '-w', '-m', 'immediate', 'stop'], check=True, timeout=8)
writer.close()
assert subprocess.run(['pg_isready', '-t', '1'], timeout=3).returncode == 2
waiting = 'SELECT count(*) FROM pg_stat_wal_receiver WHERE status = \'streaming\''
wait_for(lambda: query(reader, waiting), lambda r: r == (0,))
guard('partial record, writer stopped', cut, False)
# Span a failed receiver reconnect, not just the instant of interruption.
with open('reader.log') as logs:
    logs.seek(0, os.SEEK_END)
    wait_for(logs.readline, lambda line: 'could not connect to the primary server' in line)
guard('same gap after reconnect failure', cut, False)

# Separate control, NOT an HA escape hatch. The only writer in this
# isolated pair can do crash recovery because we never elected another.
subprocess.run(['pg_ctl', '-D', 'writer', '-w', '-l', 'writer.log', '-o', os.environ['LAB_WRITER_OPTIONS'],
                'start'], check=True, timeout=10)
writer = psycopg2.connect(connect_timeout=3)
writer.autocommit = True
assert query(writer, control) == timeline
assert query(writer, 'SELECT array_agg(id ORDER BY id) FROM marker') == ([1, 2, 3],)
wait_for(lambda: query(writer, """SELECT count(*) FROM pg_stat_replication
    WHERE application_name='witness' AND state='streaming' AND sync_state='sync'"""), lambda r: r == (1,))
assert query(writer, "SELECT current_setting('synchronous_commit')") == ('remote_apply',)
query(writer, 'INSERT INTO marker VALUES (5)')
restored = caught_up('same writer after crash recovery', [1, 2, 3, 5])
assert offset(restored) > offset(cut[3]) and reader.get_backend_pid() == reader_pid
