"""Bounded report reads reuse domain queries inside one read-only snapshot."""
from datetime import datetime, timezone
from core.events import EventQuery
from database.connection import transaction
from database.service import snapshot, machine_run_record, list_alarms
from database.events import list_events

MAX_ROWS = 10000


class ReportTooLarge(ValueError):
    pass


def bounded(rows):
    if len(rows) > MAX_ROWS:
        raise ReportTooLarge('Report exceeds 10000 rows; narrow the filter or select a smaller run.')
    return rows


def history_report(machine_run_id):
    with transaction(readonly=True) as cur:
        cur.execute("SELECT id,collection_run_id,source,flow_id,started_at,ended_at,status,end_reason,last_seen_at FROM blister.machine_runs WHERE id=%s",(str(machine_run_id),))
        row=cur.fetchone()
        if row is None:raise LookupError('Machine run not found')
        run=machine_run_record(row)
        data=snapshot(run['collection_run_id'],machine_run_id,_cursor=cur,_product_limit=MAX_ROWS+1)
        bounded(data['products'])
        cur.execute("SELECT timestamp,payload FROM blister.samples WHERE run_id=%s AND machine_run_id=%s ORDER BY timestamp,id LIMIT %s",(run['collection_run_id'],str(machine_run_id),MAX_ROWS+1))
        samples=bounded(cur.fetchall())
        # Only normalized telemetry fields, never device addresses or arbitrary payload keys.
        telemetry=[{'timestamp':ts,'source':run['source'],
                    **{key:payload.get(key) for key in ('connected','running','servo_ready')},
                    'speed':payload.get('speed') if payload.get('connected') is True else None}
                   for ts,payload in samples]
        return {'generated_at':data['as_of'],'machine_run':run,'summary':data['vision_status'],
                'products':data['products'],'telemetry':telemetry}


def events_report(*, include_auth, **filters):
    query=EventQuery(**filters)  # Validate before opening the report transaction.
    normalized=query.model_dump(exclude={'limit','cursor'})
    with transaction(readonly=True) as cur:
        cur.execute('SELECT clock_timestamp()');now=cur.fetchone()[0]
        rows=[];cursor=None
        while True:
            page=list_events(include_auth=include_auth,_cursor=cur,limit=200,cursor=cursor,**normalized)
            rows.extend(page['items']);bounded(rows)
            cursor=page['next_cursor']
            if not cursor:break
            if len(rows)>=MAX_ROWS:raise ReportTooLarge('Report exceeds 10000 rows; narrow the filter.')
        return {'generated_at':now,'filters':normalized,'items':rows}


def alarms_report(run_id=None):
    with transaction(readonly=True) as cur:
        active=list_alarms(run_id,True,_cursor=cur)
        history=list_alarms(run_id,False,_cursor=cur)
        return {'generated_at':active['as_of'],'scope':active['alarm_scope'],'run_id':run_id,
                'active':bounded(active['items']),
                'history':[a for a in history['items'] if a.get('cleared_at') is not None]}
