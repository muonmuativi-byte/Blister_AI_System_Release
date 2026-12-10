"""Append-only events, transactional producers and bounded history reads. No network I/O."""
from contextlib import nullcontext
import base64
import hashlib
import json
from uuid import UUID, uuid5, NAMESPACE_URL
from pydantic import AwareDatetime
from core.models import Model
from core.events import Event, EventQuery, EVENT_CATEGORIES
from core.settings import STALE_SECONDS
from database.connection import transaction
from psycopg2.extras import Json

COLUMNS = ('event_id','timestamp','event_type','category','source','message','collection_run_id',
           'machine_run_id','actor_id','actor_name','metadata','recorded_at')
SELECT_COLUMNS = ','.join(COLUMNS)


def serialize(row):
    item = dict(zip(COLUMNS,row))
    for key in ('event_id','collection_run_id','machine_run_id'):
        if item[key] is not None:
            item[key] = str(item[key])
    return item


def record_event(*, cur=None, **values):
    """Internal only: actor must come from trusted Auth code, never a frontend username.

    Supply a stable event_id AND identical content on retry. No update/delete interface.
    Pass cur to commit atomically with the business transition; otherwise open one transaction.
    """
    event = Event(**values)
    if cur is None:
        with transaction() as cursor:
            return record_event(cur=cursor,**event.model_dump())
    data = (str(event.event_id),event.timestamp,event.event_type,event.category,event.source,event.message,
            str(event.collection_run_id) if event.collection_run_id else None,
            str(event.machine_run_id) if event.machine_run_id else None,
            event.actor.id if event.actor else None,event.actor.name if event.actor else None,event.metadata)
    cur.execute('INSERT INTO blister.events ('+','.join(COLUMNS[:-1])+') VALUES ('+','.join(['%s']*11)+
                ') ON CONFLICT(event_id) DO NOTHING RETURNING '+SELECT_COLUMNS, (*data[:-1],Json(data[-1])))
    row = cur.fetchone()
    if row is None:
        cur.execute('SELECT '+SELECT_COLUMNS+' FROM blister.events WHERE event_id=%s',(str(event.event_id),))
        row = cur.fetchone()
        if row is None or tuple(serialize(row)[key] for key in COLUMNS[:-1]) != data:
            raise ValueError('Event identity conflicts with immutable history')
    return serialize(row)


def emit_transition(cur, event_type, identity, *, timestamp=None, **values):
    if timestamp is None:
        cur.execute('SELECT clock_timestamp()')
        timestamp = cur.fetchone()[0]
    return record_event(cur=cur,event_id=uuid5(NAMESPACE_URL,'blister:event:'+event_type+':'+str(identity)),
                        timestamp=timestamp,event_type=event_type,category=EVENT_CATEGORIES[event_type],**values)


def record_connection_state(cur, frame, source, flow_id):
    # Caller holds the existing flow lock. Old/stale samples do not overwrite observed state.
    cur.execute('SELECT clock_timestamp()')
    now = cur.fetchone()[0]
    if not 0 <= (now-frame.timestamp).total_seconds() <= STALE_SECONDS:
        return
    cur.execute('SELECT connected,observed_at,collection_run_id FROM blister.event_connection_state WHERE source=%s AND flow_id=%s',
                (source,flow_id))
    prior = cur.fetchone()
    if prior and frame.timestamp < prior[1]:
        return
    connected = frame.machine.connected
    if prior is None or prior[0] != connected:
        event_type = 'DATA_SOURCE_CONNECTED' if connected else 'DATA_SOURCE_DISCONNECTED'
        emit_transition(cur,event_type,frame.id,timestamp=frame.timestamp,source=source,
                        collection_run_id=frame.run_id,message='Data source observed '+('connected' if connected else 'disconnected'),
                        metadata={'flow_id':flow_id,'previous_connected':prior[0] if prior else None,
                                  'initial_observation':prior is None,
                                  'previous_observed_at':prior[1].isoformat() if prior else None,
                                  'sample_id':str(frame.id)})
    cur.execute("""INSERT INTO blister.event_connection_state(source,flow_id,connected,observed_at,collection_run_id)
        VALUES(%s,%s,%s,%s,%s) ON CONFLICT(source,flow_id) DO UPDATE
        SET connected=EXCLUDED.connected,observed_at=EXCLUDED.observed_at,collection_run_id=EXCLUDED.collection_run_id""",
        (source,flow_id,connected,frame.timestamp,str(frame.run_id)))


class EventCursor(Model):
    timestamp: AwareDatetime
    event_id: UUID
    filters: str


def filter_digest(query):
    values = query.model_dump(mode='json',exclude={'limit','cursor'})
    return hashlib.sha256(json.dumps(values,sort_keys=True).encode('utf-8')).hexdigest()


def list_events(*, include_auth=True, _cursor=None, **filters):
    query = EventQuery(**filters)  # Also validate internal callers, before opening a DB connection.
    boundary = None
    digest = filter_digest(query) + (':all' if include_auth else ':operational')
    if query.cursor is not None:
        try:
            raw = base64.b64decode(query.cursor.encode('ascii'),altchars=b'-_',validate=True)
            boundary = EventCursor.model_validate_json(raw)
            if boundary.filters != digest:
                raise ValueError('Cursor filters differ')
        except (ValueError,UnicodeError) as exc:
            raise ValueError('Invalid event cursor or changed filters') from exc
    clauses,params = ([] if include_auth else ["category<>'AUTH'"]),[]
    for field,operator,value in (('timestamp','>=',query.start),('timestamp','<=',query.end),
            ('category','=',query.category),('event_type','=',query.event_type),('source','=',query.source),
            ('collection_run_id','=',query.collection_run_id),('machine_run_id','=',query.machine_run_id)):
        if value is not None:
            clauses.append(field+operator+'%s')
            params.append(str(value) if isinstance(value,UUID) else value)
    if boundary:
        clauses.append('(timestamp,event_id)<(%s,%s::uuid)')
        params.extend((boundary.timestamp,str(boundary.event_id)))
    where = ' WHERE '+' AND '.join(clauses) if clauses else ''
    with (nullcontext(_cursor) if _cursor is not None else transaction(readonly=True)) as cur:
        cur.execute('SELECT '+SELECT_COLUMNS+' FROM blister.events'+where+
                    ' ORDER BY timestamp DESC,event_id DESC LIMIT %s',(*params,query.limit+1))
        rows = cur.fetchall()
    more = len(rows)>query.limit
    items = [serialize(row) for row in rows[:query.limit]]
    cursor = None
    if more:
        last = items[-1]
        data = EventCursor(timestamp=last['timestamp'],event_id=last['event_id'],filters=digest)
        cursor = base64.urlsafe_b64encode(data.model_dump_json().encode('utf-8')).decode('ascii')
    return {'items':items,'next_cursor':cursor,'limit':query.limit}
