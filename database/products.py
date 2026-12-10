"""Trigger identity and terminal inspection persistence. No Vision/network calls here."""
from psycopg2.extras import Json
from core.models import Inspection
from core.product_manager import product_manager
from database.connection import transaction


def create_product_event(cur, sample_id, ordinal=0, product_id=None):
    product_id = product_id or product_manager.generate_product_id()
    cur.execute('INSERT INTO blister.product_events(id,sample_id,ordinal) VALUES(%s,%s,%s)',
                (product_id,str(sample_id),ordinal))
    return product_id


def pending_product_events(sample_id):
    with transaction(readonly=True) as cur:
        cur.execute("""SELECT e.id,s.timestamp,r.source,s.machine_run_id,s.run_id
            FROM blister.product_events e JOIN blister.samples s ON s.id=e.sample_id
            JOIN blister.runs r ON r.id=s.run_id
            WHERE e.sample_id=%s AND NOT EXISTS (SELECT 1 FROM blister.products p WHERE p.id=e.id)
            ORDER BY e.ordinal""", (str(sample_id),))
        return [dict(zip(('product_id','timestamp','source','machine_run_id','collection_run_id'),
                         (r[0],r[1],r[2],str(r[3]),str(r[4])))) for r in cur.fetchall()]


def persist_inspection(cur, sample_id, inspection):
    # Lock the durable trigger, not a machine flow, while saving an already computed result.
    cur.execute("""SELECT s.run_id,s.timestamp,r.source FROM blister.product_events e
        JOIN blister.samples s ON s.id=e.sample_id JOIN blister.runs r ON r.id=s.run_id
        WHERE e.id=%s AND e.sample_id=%s FOR UPDATE OF e""",
        (inspection.product_id,str(sample_id)))
    event = cur.fetchone()
    if event is None:
        raise ValueError('Inspection has no matching product trigger')
    run_id, timestamp, source = event
    if inspection.source not in ('UNKNOWN', source):
        raise ValueError('Inspection source conflicts with trigger source')
    payload = inspection.model_dump(mode='json')
    payload['source'] = source
    expected = (str(run_id),str(sample_id),timestamp,inspection.result,inspection.sorted_to,payload)
    cur.execute('SELECT run_id,sample_id,timestamp,result,sorted_to,payload FROM blister.products WHERE id=%s',
                (inspection.product_id,))
    existing = cur.fetchone()
    if existing:
        actual = (str(existing[0]),str(existing[1]),*existing[2:])
        if actual != expected:
            raise ValueError('Conflicting result for an existing product ID')
        return False
    cur.execute('INSERT INTO blister.products(id,run_id,sample_id,timestamp,result,sorted_to,payload) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                (inspection.product_id,*expected[:-1],Json(payload)))
    return True


def record_inspection(sample_id, data):
    inspection = Inspection.model_validate(data.model_dump() if isinstance(data, Inspection) else data)
    with transaction() as cur:
        return persist_inspection(cur, sample_id, inspection)
