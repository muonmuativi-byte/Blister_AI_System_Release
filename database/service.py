"""One repeatable-read snapshot for dashboard, API and AI."""
from datetime import datetime, timezone
from contextlib import nullcontext
from database.connection import transaction
from core.settings import STALE_SECONDS
from database.alarms import read_instances

def list_runs():
    with transaction(readonly=True) as cur:
        cur.execute('SELECT id,name,source,started_at,ended_at FROM blister.runs ORDER BY started_at DESC LIMIT 100')
        return [dict(zip(('id','name','source','started_at','ended_at'), (str(r[0]),*r[1:]))) for r in cur.fetchall()]

def list_machine_runs(collection_run_id=None, *, start=None, end=None):
    """At most 100 runs whose start time is inside the inclusive requested range."""
    for value in (start, end):
        if value is not None and (not isinstance(value, datetime) or value.utcoffset() is None):
            raise ValueError('Machine run filters require timezone-aware datetimes')
    if start is not None and end is not None and start > end:
        raise ValueError('Start must not be after end')
    with transaction(readonly=True) as cur:
        cur.execute("""SELECT id,collection_run_id,source,flow_id,started_at,ended_at,status,end_reason,last_seen_at
            FROM blister.machine_runs
            WHERE (%s::uuid IS NULL OR collection_run_id=%s::uuid)
              AND (%s::timestamptz IS NULL OR started_at >= %s::timestamptz)
              AND (%s::timestamptz IS NULL OR started_at <= %s::timestamptz)
            ORDER BY started_at DESC,id DESC LIMIT 100""",
            (str(collection_run_id) if collection_run_id else None,) * 2 + (start,start,end,end))
        return [machine_run_record(row) for row in cur.fetchall()]


def machine_run_record(row):
    item = dict(zip(('id','collection_run_id','source','flow_id','started_at','ended_at',
                     'status','end_reason','last_seen_at'), (str(row[0]),str(row[1]),*row[2:])))
    # Interrupted/active duration must never be presented as an observed STOP interval.
    item['duration_seconds'] = ((row[5]-row[4]).total_seconds() if row[6]=='ENDED' else None)
    return item


def snapshot(run_id=None, machine_run_id=None, *, _cursor=None, _product_limit=10):
    if type(_product_limit) is not int or not 1 <= _product_limit <= 10001:
        raise ValueError('Invalid internal product read limit')
    with (nullcontext(_cursor) if _cursor is not None else transaction(readonly=True)) as cur:
        if machine_run_id is not None:
            cur.execute('SELECT collection_run_id FROM blister.machine_runs WHERE id=%s', (str(machine_run_id),))
            parent = cur.fetchone()
            if parent is None or (run_id is not None and str(run_id) != str(parent[0])):
                raise LookupError('Machine run does not belong to the requested collection')
            run_id = parent[0]
        if run_id is None:
            cur.execute('SELECT id,name,source,started_at,ended_at,flow_id FROM blister.runs ORDER BY started_at DESC LIMIT 1')
        else:
            cur.execute('SELECT id,name,source,started_at,ended_at,flow_id FROM blister.runs WHERE id=%s', (str(run_id),))
        row = cur.fetchone()
        if row is None:
            if run_id is not None:
                raise LookupError('Run not found')
            return empty_snapshot()
        run = dict(zip(('id','name','source','started_at','ended_at','flow_id'), (str(row[0]),*row[1:])))
        rid = run['id']
        product_scope = (rid, str(machine_run_id) if machine_run_id else None)
        cur.execute('SELECT clock_timestamp()')
        now = cur.fetchone()[0]
        cur.execute('SELECT id,timestamp,payload FROM blister.samples WHERE run_id=%s ORDER BY seq DESC LIMIT 1',(rid,))
        latest = cur.fetchone()
        active = read_instances(cur, run, now)
        current = {'status':'NO_DATA','sample':None,'age_seconds':None,'stale_after_seconds':STALE_SECONDS,
                   'source':run['source'],'running':None,'servo_ready':None,'alarm_assessment':{'status':'UNKNOWN','alarms':None}}
        if latest:
            sid, timestamp, payload = latest
            age = (now-timestamp).total_seconds()
            status = ('INVALID_TIMESTAMP' if age<0 else 'ENDED' if run['ended_at'] else
                      'STALE' if age>STALE_SECONDS else 'DISCONNECTED' if not payload['connected'] else 'FRESH')
            current.update(status=status, age_seconds=max(0,age),sample={'id':str(sid),'timestamp':timestamp,**payload})
            if status=='FRESH':
                current.update(running=payload['running'],servo_ready=payload['servo_ready'])
                assessable = (payload.get('running') is not None and payload.get('speed') is not None
                              and payload.get('alarm') in (0,1))
                if assessable and run['flow_id'] is not None and all(
                        a['condition_quality']=='KNOWN' and a['severity'] in ('WARNING','CRITICAL') for a in active):
                    current['alarm_assessment'] = {'status':'ASSESSED','alarms':active}
        cur.execute("""SELECT COUNT(*), AVG((payload->>'speed')::float) FILTER(WHERE (payload->>'connected')::boolean),
                           COUNT(*) FILTER(WHERE (payload->>'alarm')::int<>0)
                       FROM blister.samples WHERE run_id=%s""",(rid,))
        samples,avg,alarm_samples = cur.fetchone()
        cur.execute("""SELECT COUNT(*),COUNT(*) FILTER(WHERE p.result='OK'),COUNT(*) FILTER(WHERE p.result='NG'),
                           COUNT(*) FILTER(WHERE p.result='ERROR'),COUNT(*) FILTER(WHERE p.result='TIMEOUT'),
                           COUNT(*) FILTER(WHERE p.sorted_to<>'UNKNOWN'),
                           COUNT(*) FILTER(WHERE p.sorted_to<>'UNKNOWN' AND p.sorted_to<>p.result)
                       FROM blister.products p JOIN blister.samples s ON s.id=p.sample_id
                       WHERE p.run_id=%s AND (%s::uuid IS NULL OR s.machine_run_id=%s::uuid)""",
                    (rid,product_scope[1],product_scope[1]))
        total,ok,ng,error,timeout,sorted_count,mismatch = cur.fetchone()
        cur.execute("""SELECT p.payload->>'defect_type',count(*) FROM blister.products p
            JOIN blister.samples s ON s.id=p.sample_id
            WHERE p.run_id=%s AND (%s::uuid IS NULL OR s.machine_run_id=%s::uuid) AND p.result='NG' GROUP BY 1""",
            (rid,product_scope[1],product_scope[1]))
        defects = dict(cur.fetchall())
        cur.execute('SELECT id,timestamp,code,description,severity,event FROM blister.alarm_events WHERE run_id=%s ORDER BY id DESC LIMIT 20',(rid,))
        events = [{**dict(zip(('id','timestamp','alarm_code','description','severity','event'),r)),
                   'source':run['source']} for r in cur.fetchall()]
        cur.execute(f"""SELECT p.id,p.timestamp,p.result,p.sorted_to,p.payload,p.sample_id,s.machine_run_id
            FROM blister.products p JOIN blister.samples s ON s.id=p.sample_id
            WHERE p.run_id=%s AND (%s::uuid IS NULL OR s.machine_run_id=%s::uuid)
            ORDER BY p.timestamp DESC,p.id DESC LIMIT {_product_limit}""", (rid,product_scope[1],product_scope[1]))
        products = [{**r[4], 'product_id':r[0], 'timestamp':r[1], 'result':r[2], 'sorted_to':r[3],
                     'inspection_timestamp':r[4].get('timestamp'), 'source':run['source'],
                     'sample_id':str(r[5]), 'machine_run_id':str(r[6]) if r[6] else None,
                     'collection_run_id':rid} for r in cur.fetchall()]
        cur.execute("""SELECT COUNT(*) FROM blister.product_events e JOIN blister.samples s ON s.id=e.sample_id
            WHERE s.run_id=%s AND (%s::uuid IS NULL OR s.machine_run_id=%s::uuid)
            AND NOT EXISTS (SELECT 1 FROM blister.products p WHERE p.id=e.id)""",
            (rid,product_scope[1],product_scope[1]))
        pending = cur.fetchone()[0]
        level = 'UNKNOWN' if current['alarm_assessment']['status']!='ASSESSED' else 'CRITICAL' if any(a['severity']=='CRITICAL' for a in active) else 'WARNING' if active else 'NORMAL'
        return {'run':run,'as_of':now,'alarm_scope':{'source':run['source'],'flow_id':run['flow_id']},
                'product_scope':{'collection_run_id':rid,'machine_run_id':product_scope[1]},'current_machine':current,'active_alarms':active,'alarm_history':events,
                'assessment_level':level,'machine_status':{'samples':samples,'average_speed':avg,'alarm_count':alarm_samples},
                'vision_status':{'total_checked':total,'pending_count':pending,'OK':ok,'NG':ng,'ERROR':error,'TIMEOUT':timeout,'defects':defects,
                                 'sorted_count':sorted_count,'sort_mismatch':mismatch,
                                 'OK_rate_percent':round(100*ok/(ok+ng),2) if ok+ng else None,
                                 'NG_rate_percent':round(100*ng/(ok+ng),2) if ok+ng else None},
                'products':products}

def empty_snapshot():
    return {'run':None,'as_of':datetime.now(timezone.utc),'assessment_level':'UNKNOWN',
            'alarm_scope':{'source':'UNKNOWN','flow_id':None},
            'product_scope':{'collection_run_id':None,'machine_run_id':None},
            'current_machine':{'status':'NO_DATA','sample':None,'age_seconds':None,'stale_after_seconds':STALE_SECONDS,
                               'source':'UNKNOWN','running':None,'servo_ready':None,'alarm_assessment':{'status':'UNKNOWN','alarms':None}},
            'active_alarms':[],'alarm_history':[],'products':[],
            'machine_status':{'samples':0,'average_speed':None,'alarm_count':0},
            'vision_status':{'total_checked':0,'pending_count':0,'OK':0,'NG':0,'ERROR':0,'TIMEOUT':0,'defects':{},'sorted_count':0,'sort_mismatch':0,'OK_rate_percent':None,'NG_rate_percent':None}}


def list_alarms(run_id=None, active_only=True, *, _cursor=None):
    """Flow-scoped instances; collection selects the flow, not the lifetime of an alarm."""
    with (nullcontext(_cursor) if _cursor is not None else transaction(readonly=True)) as cur:
        if run_id is None:
            cur.execute('SELECT id,name,source,started_at,ended_at,flow_id FROM blister.runs ORDER BY started_at DESC LIMIT 1')
        else:
            cur.execute('SELECT id,name,source,started_at,ended_at,flow_id FROM blister.runs WHERE id=%s', (str(run_id),))
        row = cur.fetchone()
        cur.execute('SELECT clock_timestamp()')
        now = cur.fetchone()[0]
        if row is None:
            if run_id is not None:
                raise LookupError('Run not found')
            return {'items':[],'as_of':now,'alarm_scope':None,'history_limit':None if active_only else 100}
        run = dict(zip(('id','name','source','started_at','ended_at','flow_id'),(str(row[0]),*row[1:])))
        return {'items':read_instances(cur,run,now,active_only),'as_of':now,
                'alarm_scope':{'source':run['source'],'flow_id':run['flow_id']},
                'history_limit':None if active_only else 100}
