"""Persistent alarm conditions. Called under the existing collection-flow lock.

ACK accepts a trusted principal from an internal caller; the HTTP boundary enforces Manager access.
State is derived from independent acknowledgement and clearance timestamps.
"""
from uuid import uuid4
from core.alarms import check_alarm
from core.settings import STALE_SECONDS
from database.connection import transaction
from database.events import emit_transition

COLUMNS = ('alarm_instance_id','code','severity','description','source','flow_id',
           'collection_run_id','machine_run_id','raised_at','acknowledged_at',
           'acknowledged_by','cleared_at','condition_quality','last_observed_at','last_observed_run_id')
SELECT_COLUMNS = ','.join(COLUMNS)


def serialize(row, now=None, run=None):
    item = dict(zip(COLUMNS,row))
    for key in ('alarm_instance_id','collection_run_id','machine_run_id','last_observed_run_id'):
        if item[key] is not None:
            item[key] = str(item[key])
    item['alarm_code'] = item['code']  # Existing dashboard/AI contract.
    ack, cleared = item['acknowledged_at'] is not None, item['cleared_at'] is not None
    item['state'] = ('CLOSED' if ack else 'CLEARED_UNACKNOWLEDGED') if cleared else (
        'ACTIVE_ACKNOWLEDGED' if ack else 'ACTIVE_UNACKNOWLEDGED')
    if not cleared and now is not None:
        observed = item['last_observed_at']
        fresh = observed is not None and 0 <= (now-observed).total_seconds() <= STALE_SECONDS
        if not fresh or (run and (run['ended_at'] is not None or item['last_observed_run_id'] != run['id'])):
            item['condition_quality'] = 'UNKNOWN'
    if item['severity'] not in ('WARNING','CRITICAL'):
        item['severity'] = 'UNKNOWN'
        item['condition_quality'] = 'UNKNOWN'
    return item


def read_instances(cur, run, now, active_only=True):
    if run['flow_id'] is None:
        # No mapping is invented for collections recorded before migration 002.
        cur.execute('SELECT code,severity,description,raised_at FROM blister.active_alarms WHERE run_id=%s ORDER BY severity,code', (run['id'],))
        return [dict(alarm_instance_id=None,code=r[0],alarm_code=r[0],severity=r[1],description=r[2],
                     raised_at=r[3],source=run['source'],flow_id=None,collection_run_id=run['id'],
                     machine_run_id=None,acknowledged_at=None,acknowledged_by=None,cleared_at=None,
                     state='UNKNOWN',condition_quality='UNKNOWN') for r in cur.fetchall()]
    suffix = ' AND cleared_at IS NULL' if active_only else ''
    # History is bounded; active conditions must not be silently truncated.
    limit = '' if active_only else ' LIMIT 100'
    cur.execute('SELECT '+SELECT_COLUMNS+' FROM blister.alarm_instances WHERE source=%s AND flow_id=%s'+
                suffix+' ORDER BY raised_at DESC,alarm_instance_id DESC'+limit, (run['source'],run['flow_id']))
    return [serialize(row,now,run) for row in cur.fetchall()]


def record_alarm_state(cur, frame, source, flow_id, machine_run_id):
    cur.execute('SELECT clock_timestamp()')
    now = cur.fetchone()[0]
    cur.execute('SELECT '+SELECT_COLUMNS+' FROM blister.alarm_instances WHERE source=%s AND flow_id=%s AND cleared_at IS NULL FOR UPDATE',
                (source,flow_id))
    active = {a['code']:a for a in (serialize(row) for row in cur.fetchall())}
    age = (now-frame.timestamp).total_seconds()
    known, desired = set(), {}
    if 0 <= age <= STALE_SECONDS:
        known.add('CONNECTION_LOST')
        if not frame.machine.connected:
            desired['CONNECTION_LOST'] = dict(alarm_code='CONNECTION_LOST',severity='CRITICAL',
                                              description='Gateway cannot read device')
        elif frame.machine.running is not None:
            if frame.machine.speed is not None:
                known.update(('HIGH_SPEED','LOW_SPEED'))
            if frame.machine.alarm is not None:
                known.add('PLC_ALARM')
            desired = {a['alarm_code']:a for a in check_alarm(frame.machine.model_dump())}
    for code in sorted(active.keys() | desired.keys()):
        a = active.get(code)
        if code not in known:
            cur.execute("UPDATE blister.alarm_instances SET condition_quality='UNKNOWN' WHERE alarm_instance_id=%s", (a['alarm_instance_id'],))
            continue
        if a is not None:
            # A regressed device clock must not clear a previously observed condition.
            if frame.timestamp < (a['last_observed_at'] or a['raised_at']):
                cur.execute("UPDATE blister.alarm_instances SET condition_quality='UNKNOWN' WHERE alarm_instance_id=%s", (a['alarm_instance_id'],))
                continue
            cur.execute("UPDATE blister.alarm_instances SET condition_quality='KNOWN',last_observed_at=%s,last_observed_run_id=%s WHERE alarm_instance_id=%s",
                        (frame.timestamp,str(frame.run_id),a['alarm_instance_id']))
            if code in desired:
                continue
            cur.execute('UPDATE blister.alarm_instances SET cleared_at=%s WHERE alarm_instance_id=%s',
                        (frame.timestamp,a['alarm_instance_id']))
            event = 'CLEARED'
        else:
            a = desired[code]
            if a['severity'] not in ('WARNING','CRITICAL'):
                raise ValueError('Unsupported alarm severity')
            a = {**a,'alarm_instance_id':str(uuid4())}
            cur.execute("""INSERT INTO blister.alarm_instances
                (alarm_instance_id,code,severity,description,source,flow_id,collection_run_id,machine_run_id,
                 raised_sample_id,raised_at,condition_quality,last_observed_at,last_observed_run_id)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'KNOWN',%s,%s)""",
                (a['alarm_instance_id'],code,a['severity'],a['description'],source,flow_id,str(frame.run_id),
                 machine_run_id,str(frame.id),frame.timestamp,frame.timestamp,str(frame.run_id)))
            event = 'RAISED'
        cur.execute("""INSERT INTO blister.alarm_events
            (run_id,sample_id,timestamp,code,severity,description,event,alarm_instance_id)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
            (str(frame.run_id),str(frame.id),frame.timestamp,code,a['severity'],a['description'],event,a['alarm_instance_id']))


def acknowledge_alarm(alarm_instance_id, actor_id, *, audit_actor=None):
    """Internal foundation only. Caller must supply an authenticated, authorized principal.

    First acknowledgement wins; retries never replace its identity/time. ACK may follow CLEAR.
    """
    if not isinstance(actor_id,str) or not actor_id.strip() or len(actor_id.strip()) > 200:
        raise ValueError('A trusted principal ID is required')
    if audit_actor is not None and audit_actor.id != actor_id.strip():
        raise ValueError('Audit actor must match acknowledgement identity')
    with transaction() as cur:
        cur.execute('SELECT '+SELECT_COLUMNS+' FROM blister.alarm_instances WHERE alarm_instance_id=%s FOR UPDATE',
                    (str(alarm_instance_id),))
        row = cur.fetchone()
        if row is None:
            raise LookupError('Alarm instance not found')
        item = serialize(row)
        if item['acknowledged_at'] is None:
            cur.execute("""UPDATE blister.alarm_instances SET acknowledged_at=clock_timestamp(),acknowledged_by=%s
                WHERE alarm_instance_id=%s RETURNING """+SELECT_COLUMNS, (actor_id.strip(),str(alarm_instance_id)))
            item = serialize(cur.fetchone())
            if audit_actor is not None:
                emit_transition(cur,'ALARM_ACKNOWLEDGED',item['alarm_instance_id'],
                                timestamp=item['acknowledged_at'],source=item['source'],
                                collection_run_id=item['collection_run_id'],machine_run_id=item['machine_run_id'],
                                message='Alarm acknowledged; condition not cleared by acknowledgement',actor=audit_actor,
                                metadata={'alarm_instance_id':item['alarm_instance_id'],'code':item['code']})
        return item
