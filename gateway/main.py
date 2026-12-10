"""PLC/Vision-selectable Gateway runner; unsupported REAL adapters fail before persistence."""
import argparse
import logging
import time
from datetime import datetime, timezone
import psycopg2
from core.models import Frame, Inspection
from core.product_tracking import ProductTracking
from core.settings import POLL_SECONDS
from database.repository import create_run, finish_run, record_frame
from database.products import pending_product_events, record_inspection
from gateway.plc.factory import configured_plc_source, create_plc
from gateway.plc.interface import PLCInterface
from vision.factory import configured_vision_source, create_vision
from vision.interface import VisionInterface
from vision.simulator import simulate_sorting

log = logging.getLogger(__name__)

def build_frame(run_id, seq, plc: PLCInterface, vision=None):
    # vision argument retained for callers; sampling never creates a product or runs Vision.
    machine = plc.read_data()
    health = plc.get_health()
    if machine['connected'] != (health.state == 'CONNECTED'):
        raise ValueError('PLC snapshot connection state conflicts with adapter health')
    product_event = plc.read_product_event()
    if not machine['connected'] and product_event is not None:
        raise ValueError('Disconnected PLC adapter cannot report a product event')
    return Frame(run_id=run_id, seq=seq, timestamp=datetime.now(timezone.utc), machine=machine,
                 product_event=product_event is not None)


def process_frame(frame, vision: VisionInterface, inspection_cache=None):
    """Process pending products and return their runtime-only final tracking states."""
    cache = inspection_cache if inspection_cache is not None else {}
    completed_tracking = []
    record_frame(frame)  # Commits sample, machine transition and product trigger first.
    for event in pending_product_events(frame.id):
        pid = event['product_id']
        if event['source'] != 'SIMULATION':
            raise ValueError('Simulation runner cannot inspect a REAL trigger')
        if pid not in cache:
            tracking = ProductTracking(product_id=pid).begin_inspection()
            try:
                inspection = vision.inspect(pid)
            except TimeoutError:
                inspection = Inspection(product_id=pid, source='SIMULATION', result='TIMEOUT')
            except RuntimeError:
                inspection = Inspection(product_id=pid, source='SIMULATION', result='ERROR')
            if inspection.product_id != pid or inspection.source != 'SIMULATION':
                raise ValueError('Vision must preserve product ID and source')
            tracking = tracking.complete_inspection(inspection)
            tracking = tracking.assign_routing_intent()
            # Keep domain state and synthetic acknowledgement only across this frame's DB retry.
            cache[pid] = (tracking, simulate_sorting(inspection))
        tracking, acknowledged_inspection = cache[pid]
        if tracking.product_id != pid or acknowledged_inspection.product_id != pid:
            raise ValueError('Cached product lifecycle must preserve Product ID')
        record_inspection(frame.id, acknowledged_inspection)
        completed_tracking.append(tracking)
    cache.clear()
    return completed_tracking


def run(count=None, interval=POLL_SECONDS):
    plc_source = configured_plc_source()
    vision_source = configured_vision_source()
    plc = create_plc(plc_source)  # REAL fails here, before collection creation or persistence.
    vision = create_vision(vision_source)  # REAL fails here before collection/persistence.
    run_id = create_run(source=plc_source.value, flow_id='simulation-main')
    seq = 0
    try:
        while count is None or seq < count:
            frame = build_frame(run_id, seq, plc, vision)
            inspection_cache = {}
            delay = 1
            while True:
                try:
                    process_frame(frame, vision, inspection_cache)
                    break
                except psycopg2.OperationalError:
                    log.warning('Database unavailable; retrying same frame in %ss (simulation paused)', delay)
                    time.sleep(delay)
                    delay = min(delay * 2, 10)
            log.info('run=%s seq=%s trigger=%s', run_id,seq,frame.product_event)
            seq += 1
            time.sleep(interval)
    finally:
        try:
            finish_run(run_id)
        except psycopg2.Error:
            log.warning('Cannot mark run ended; stale timeout will mark samples unavailable')
    return run_id

if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--count', type=int)
    p.add_argument('--interval', type=float, default=POLL_SECONDS)
    args = p.parse_args()
    if (args.count is not None and args.count <= 0) or args.interval < 0:
        p.error('count must be positive; interval non-negative')
    logging.basicConfig(level=logging.INFO)
    try:
        run(args.count,args.interval)
    except KeyboardInterrupt:
        print('Simulation stopped.')
