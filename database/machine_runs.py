"""Observed machine RUN intervals, independent of gateway collection sessions."""
from uuid import uuid4
from core.settings import STALE_SECONDS
from database.events import emit_transition


def lock_flow(cur, source, flow_id):
    # Same lock order for startup, ingestion and shutdown; no device addresses.
    cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                (source + ':' + flow_id,))


def lock_collection_flow(cur, run_id):
    cur.execute('SELECT source,flow_id FROM blister.runs WHERE id=%s', (run_id,))
    identity = cur.fetchone()
    if not identity or identity[1] is None:
        raise ValueError('Unknown or legacy collection; start a new collection')
    lock_flow(cur, *identity)
    return identity


def interrupt_runs(cur, source, flow_id, reason):
    # ended_at is the last confirmed RUN observation, NOT an inferred physical STOP.
    cur.execute("""UPDATE blister.machine_runs
        SET status='INTERRUPTED', ended_at=last_seen_at, end_reason=%s
        WHERE source=%s AND flow_id=%s AND status='ACTIVE'
        RETURNING id,collection_run_id,last_seen_at""", (reason, source, flow_id))
    interrupted = cur.fetchall()
    for machine_id, collection_id, last_seen in interrupted:
        emit_transition(cur,'MACHINE_RUN_INTERRUPTED',machine_id,source=source,
                        collection_run_id=collection_id,machine_run_id=machine_id,
                        message='Machine run interrupted; physical STOP not confirmed',
                        metadata={'reason':reason,'flow_id':flow_id,'last_confirmed_run_at':last_seen.isoformat()})


def transition(previous, machine, timestamp, now, active, stale_after=STALE_SECONDS):
    """previous=(seq,timestamp,payload); no first-RUN or UNKNOWN->RUN inference."""
    current_known = (0 <= (now-timestamp).total_seconds() <= stale_after
                     and machine.connected and machine.running is not None)
    previous_known = (previous is not None and previous[2].get('connected') is True
                      and type(previous[2].get('running')) is bool
                      and 0 <= (now-previous[1]).total_seconds() <= stale_after
                      and 0 <= (timestamp-previous[1]).total_seconds() <= stale_after)
    if not current_known or not previous_known:
        return 'INTERRUPT' if active else 'NONE'
    if active:
        if previous[2]['running'] is not True:
            return 'INTERRUPT'
        return 'KEEP' if machine.running else 'END'
    return 'START' if previous[2]['running'] is False and machine.running is True else 'NONE'


def record_machine_state(cur, frame, previous, source, flow_id):
    cur.execute('SELECT clock_timestamp()')
    now = cur.fetchone()[0]
    cur.execute("SELECT id FROM blister.machine_runs WHERE source=%s AND flow_id=%s AND status='ACTIVE'",
                (source, flow_id))
    active = cur.fetchone()
    action = transition(previous, frame.machine, frame.timestamp, now, active is not None)
    if action == 'INTERRUPT':
        interrupt_runs(cur, source, flow_id, 'DATA_GAP')
    elif action == 'END':
        cur.execute("""UPDATE blister.machine_runs SET status='ENDED', ended_at=%s, end_reason='STOP'
                       WHERE id=%s AND status='ACTIVE'""", (frame.timestamp, active[0]))
        emit_transition(cur,'MACHINE_RUN_ENDED',active[0],timestamp=frame.timestamp,source=source,
                        collection_run_id=frame.run_id,machine_run_id=active[0],
                        message='Machine run ended on observed STOP',metadata={'flow_id':flow_id,'reason':'STOP'})
    elif action == 'START':
        machine_run_id = str(uuid4())
        cur.execute("""INSERT INTO blister.machine_runs
            (id,collection_run_id,source,flow_id,started_at,last_seen_at,status)
            VALUES(%s,%s,%s,%s,%s,%s,'ACTIVE')""",
            (machine_run_id,str(frame.run_id),source,flow_id,frame.timestamp,frame.timestamp))
        emit_transition(cur,'MACHINE_RUN_STARTED',machine_run_id,timestamp=frame.timestamp,source=source,
                        collection_run_id=frame.run_id,machine_run_id=machine_run_id,
                        message='Machine run started on observed STOP to RUN',metadata={'flow_id':flow_id})
        return machine_run_id
    elif action == 'KEEP':
        cur.execute('UPDATE blister.machine_runs SET last_seen_at=%s WHERE id=%s',
                    (frame.timestamp,active[0]))
        return str(active[0])
    return None
