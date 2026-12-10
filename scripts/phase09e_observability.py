"""Single-owner REAL Basler + READ-only PLC + blocked Gateway observability.

Default is DRY_RUN. LIVE is operator-started and has no Mailbox writer, sender,
dispatch, device-write, motion, conveyor, vacuum, or recipe-approval path.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import threading
import time
from uuid import uuid4

from core.atomic_status import atomic_write_json
from gateway.job_candidates import JobCandidateAdapter
from gateway.job_gateway import LifecycleLedger
from gateway.plc.mc_udp import (MCBlockReadConfig, MCReadError,
                                MitsubishiMCUDPReader, MCMailboxUDPExchange)
from gateway.plc.auto_executor_v3 import unavailable_executor_status
from gateway.plc.production_authority import read_reconciliation_snapshot
from scripts.phase09b_observations import REFERENCE, configuration
from scripts.phase09d_readonly_acceptance import ENDPOINT, READ_ALLOWLIST as PHASE09D_READ_ALLOWLIST
from vision.conveyor_tracking import QD75_CONFIGURED_MM_PER_RAW, signed32_from_words


ROOT = Path(__file__).resolve().parents[1]
ACTIVE_STATUS = ROOT / '.runtime' / 'phase09e' / 'active_status.json'
RECIPE = ROOT / 'vision/config/product_recipes/blister_live_2x5_draft_20261029.json'
READ_ALLOWLIST = PHASE09D_READ_ALLOWLIST + (('axis4_encoder_position', 400, 2),)


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def write_json(path, value):
    atomic_write_json(path, value)


def append_jsonl(path, value):
    with Path(path).open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(value, separators=(',', ':'), allow_nan=False) + '\n')
        stream.flush()


def read_plc(*, reader_factory=MitsubishiMCUDPReader, timeout_seconds=.4,
             reconciliation_exchange_factory=None):
    """One bounded pass over the Phase09D allowlist; no retry and no old-value carry."""
    rows, values, rtts = [], {}, []
    began_at = utc_now()
    for label, address, count in READ_ALLOWLIST:
        config = MCBlockReadConfig(
            ENDPOINT[0], ENDPOINT[1], f'D{address}', 'uint16', count=count,
            timeout_seconds=timeout_seconds,
            readback_evidence='Phase09D hardware READ PASS; Phase30 reviewed',
            active_open_setting_evidence='MC 3E Binary UDP 192.168.0.10:5040',
            user_approval='Phase09E operator-authorized READ-only polling allowlist')
        started = time.perf_counter_ns()
        try:
            result = reader_factory(config).read_once()
            rtt = (time.perf_counter_ns() - started) / 1e6
            ended = time.perf_counter_ns()
            rows.append(dict(label=label, device=config.device, word_count=count,
                             status=result['status'], end_code=result['end_code'],
                             words=result['words'], sender=result['sender'], rtt_ms=rtt,
                             request_start_monotonic_ns=started,
                             response_end_monotonic_ns=ended))
            values[label] = result['words']
            rtts.append(rtt)
        except MCReadError as exc:
            rtt = (time.perf_counter_ns() - started) / 1e6
            rows.append(dict(label=label, device=config.device, word_count=count,
                             status='READ_FAILED', end_code=(f'0x{exc.end_code:04X}' if exc.end_code is not None else None),
                             words=None, sender=None, rtt_ms=rtt, error_kind=exc.kind))
            values[label] = None
    valid = len(rtts) == len(READ_ALLOWLIST)
    lease = values.get('epoch_lease')
    axis4 = None
    if valid:
        encoder_row = next(row for row in rows if row['label'] == 'axis4_encoder_position')
        raw = signed32_from_words(values['axis4_encoder_position'])
        axis4 = dict(source='QD75MH4/Axis4/Md.101 CPU mirror', source_device='D400-D401',
            raw_count_signed32=raw,
            configured_scale_mm_per_raw=QD75_CONFIGURED_MM_PER_RAW,
            scale_status='QD75_CONFIGURED_MODULE_SCALE_NOT_BELT_CALIBRATION',
            module_position_mm_diagnostic=raw * QD75_CONFIGURED_MM_PER_RAW,
            sample_monotonic_ns=encoder_row['response_end_monotonic_ns'],
            request_start_monotonic_ns=encoder_row['request_start_monotonic_ns'],
            clock_source='HOST_REQUEST_RESPONSE_NOT_PLC_CAPTURE', encoder_epoch=None,
            reset_rollover_status='UNVERIFIED', validity='DIAGNOSTIC_CURRENT_SAMPLE')
    result = dict(status='CONNECTED' if valid else 'DISCONNECTED', source='REAL_PLC_MC_READ',
                endpoint={'ip': ENDPOINT[0], 'udp_port': ENDPOINT[1]}, read_at_utc=began_at,
                completed_at_utc=utc_now(), values=values if valid else {k: None for k, _, _ in READ_ALLOWLIST},
                rows=rows, valid_responses=len(rtts), expected_responses=len(READ_ALLOWLIST),
                axis4_encoder=axis4,
                rtt_ms=(dict(min=min(rtts), median=statistics.median(rtts), max=max(rtts)) if rtts else None),
                readiness=('NOT_READY_ZERO_EPOCH_LEASE' if valid and lease == [0, 0, 0, 0]
                           else 'UNVERIFIED_NONZERO_EPOCH_LEASE' if valid else 'UNAVAILABLE'),
                online_compare='NOT_VERIFIED', write_performed=False,
                auto_executor=unavailable_executor_status(), live_new_ranges_read=False,
                executor_contract_evidence='CONTRACT_CONFIGURED_ONLY')
    if valid and reconciliation_exchange_factory is not None:
        try:
            snapshot = read_reconciliation_snapshot(reconciliation_exchange_factory())
            executor = dict(snapshot['executor'])
            bridge = snapshot['bridge_words']
            executor.update(bridge_hold_primary=bridge[0], bridge_hold_secondary=bridge[1],
                            restart_reason=bridge[2], queue_depth=bridge[4],
                            readiness='READBACK_VALID_WRITE_AUTHORITY_NOT_EVALUATED',
                            production_dispatch='BLOCKED')
            result.update(reconciliation=snapshot, auto_executor=executor,
                          live_new_ranges_read=True,
                          executor_contract_evidence=(
                              'LIVE_SNAPSHOT_VERIFIED' if snapshot['coherent']
                              and executor['snapshot_valid']
                              else 'LIVE_SNAPSHOT_OBSERVED_INVALID'))
            if not snapshot['coherent']:
                result['readiness'] = 'NOT_READY_RECONCILIATION_TORN'
            elif snapshot['epoch'] in (0, 0xffffffff) or snapshot['lease'] in (0, 0xffffffff):
                result['readiness'] = 'NOT_READY_ZERO_EPOCH_LEASE'
            elif (not executor['snapshot_valid'] or bridge[0] or bridge[1]
                  or bridge[2] == 310):
                result['readiness'] = 'NOT_READY_EXECUTOR_OR_HOLD'
            else:
                result['readiness'] = 'UNVERIFIED_AUTHORITY_GATES'
        except (OSError, MCReadError, ValueError, KeyError, TypeError) as exc:
            result.update(reconciliation=None, live_new_ranges_read=False,
                          reconciliation_error=type(exc).__name__,
                          executor_contract_evidence='LIVE_SNAPSHOT_READ_FAILED')
    return result


class ReadOnlyPLCWorker:
    """One polling owner; camera/main loop never waits for a UDP timeout."""
    def __init__(self, interval, reader_factory=MitsubishiMCUDPReader,
                 owner_path=ROOT/'.runtime/plc_readonly/owner.lock',
                 reconciliation_exchange_factory=None):
        self.interval, self.reader_factory = interval, reader_factory
        if reconciliation_exchange_factory is None and reader_factory is MitsubishiMCUDPReader:
            reconciliation_exchange_factory = lambda: MCMailboxUDPExchange(
                ENDPOINT[0], ENDPOINT[1], timeout_seconds=.4)
        self.reconciliation_exchange_factory = reconciliation_exchange_factory
        self.owner_path, self._owner_stream = Path(owner_path), None
        self._stop, self._lock = threading.Event(), threading.Lock()
        self._latest, self._revision = None, 0
        self._thread = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError('PLC read worker already started')
        import msvcrt
        self.owner_path.parent.mkdir(parents=True, exist_ok=True)
        self._owner_stream = self.owner_path.open('a+b')
        if not self.owner_path.stat().st_size:
            self._owner_stream.write(b'0'); self._owner_stream.flush()
        self._owner_stream.seek(0)
        try:
            msvcrt.locking(self._owner_stream.fileno(), msvcrt.LK_NBLCK, 1)
            self._thread = threading.Thread(target=self._run, name='plc-read-only-owner', daemon=False)
            self._thread.start()
        except Exception:
            self._owner_stream.close(); self._owner_stream = None
            raise RuntimeError('PLC READ poller is already owned by another process') from None

    def _run(self):
        while not self._stop.is_set():
            began = time.monotonic()
            result = read_plc(reader_factory=self.reader_factory,
                              reconciliation_exchange_factory=self.reconciliation_exchange_factory)
            with self._lock:
                self._latest, self._revision = result, self._revision + 1
            self._stop.wait(max(0, self.interval-(time.monotonic()-began)))

    def latest(self):
        with self._lock:
            return self._revision, self._latest

    def close(self):
        import msvcrt
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            if self._thread.is_alive():
                raise RuntimeError('PLC read-only worker did not stop after bounded socket timeouts')
        if self._owner_stream is not None:
            self._owner_stream.seek(0)
            msvcrt.locking(self._owner_stream.fileno(), msvcrt.LK_UNLCK, 1)
            self._owner_stream.close(); self._owner_stream = None


class Coordinator:
    def __init__(self, output, *, recipe_path=RECIPE):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=False)
        recipe = json.loads(Path(recipe_path).read_text(encoding='utf-8'))
        if recipe.get('approval_status') != 'PROPOSED':
            raise ValueError('Phase09E expects the reviewed recipe to remain PROPOSED')
        self.recipe = dict(revision=recipe['revision'], approval_status='PROPOSED',
                           production_allowed=False)
        self.session_id = str(uuid4())
        self.adapter = JobCandidateAdapter()
        self.ledger = LifecycleLedger(self.output/'gateway_lifecycle.jsonl')
        self.camera = dict(status='STARTING', source='REAL_LIVE', last_frame_at_utc=None,
                           fps=None, inference_ms=None, frame_id=None, object_count=None,
                           latest_object=None, provenance=None)
        self.plc = dict(status='NOT_POLLED', source='REAL_PLC_MC_READ', readiness='UNAVAILABLE',
                        values={k: None for k, _, _ in READ_ALLOWLIST}, write_performed=False)
        self.duplicates = 0
        self.latest_candidate = None

    def consume_vision(self, snapshot):
        result = self.adapter.consume(snapshot)
        self.duplicates += sum(t['action'] in ('SAME_UID_NO_NEW_CANDIDATE', 'IDENTICAL_FRAME_RETRY')
                               for t in result['trace'])
        for candidate in result['candidates']:
            outcome = self.ledger.record_candidate(candidate)
            self.latest_candidate = dict(job_id=candidate['job_id'], object_uid=candidate['object_uid'],
                                         source=candidate['source'], quality_status=candidate['quality_status'],
                                         quality_valid=False, eligible_for_motion=False,
                                         ledger_status=outcome['status'])
            append_jsonl(self.output/'job_candidates.jsonl', candidate)
        current = [o for o in snapshot.get('objects', [])
                   if o.get('observed') is True and o.get('track_state') == 'CONFIRMED']
        latest = None
        if current:
            obj = current[-1]
            parent = next((d.get('detection') for d in snapshot.get('detections', [])
                           if d.get('track_id') == obj.get('track_id')), None)
            latest = dict(object_uid=obj['object_uid'], track_state=obj['track_state'],
                          raw_yolo_class=parent.get('class_name') if parent else None,
                          confidence=parent.get('confidence') if parent else None,
                          bbox_xyxy_px=parent.get('bbox_xyxy_px') if parent else None,
                          center_px=parent.get('center_px') if parent else None,
                          quality_status='NOT_EVALUATED', quality_valid=False)
        acq = snapshot['acquisition']
        self.camera = dict(status='STREAMING', source='REAL_LIVE',
                           last_frame_at_utc=snapshot['processing_timestamp_utc'],
                           fps=snapshot.get('capture_fps'), inference_ms=snapshot.get('inference_ms'),
                           frame_id=snapshot['frame_id'], object_count=len(current), latest_object=latest,
                           provenance=dict(camera_clock_id=snapshot['clock_id'], raw_camera_ticks=acq['raw_camera_ticks'],
                               camera_block_id=acq.get('camera_block_id'), camera_timestamp_s=snapshot['timestamp_s'],
                               host_arrival_monotonic_ns=acq.get('host_acquisition_monotonic_ns'),
                               processing_timestamp_utc=snapshot['processing_timestamp_utc']))
        return result

    def snapshot(self, state='RUNNING'):
        return dict(schema_version='phase09e-observability/v1', session_id=self.session_id,
                    generated_at_utc=utc_now(), source='REAL_LIVE', state=state,
                    camera=self.camera, quality_recipe=self.recipe, plc=self.plc,
                    gateway=dict(status='HOLDING_INVALID_CANDIDATES', candidate_count=len(self.adapter.jobs),
                                 duplicate_observations=self.duplicates, queue_depth=0,
                                 latest_candidate=self.latest_candidate, writer_owner_active=False,
                                 source2='BLOCKED', dispatch_enabled=False, plc_write_performed=False,
                                 restart_policy='NEW_SESSION_IDENTITY_NO_AUTOMATIC_REPLAY'),
                    clocks=dict(camera='BASLER_DEVICE_CLOCK', host='HOST_MONOTONIC_PLUS_UTC_PROCESSING',
                                plc='HOST_UTC_REQUEST_WINDOW'),
                    safety=dict(plc_write_performed=False, motion_command_created=False,
                                auto_dispatch_enabled=False))

    def publish(self, state='RUNNING', *, history=True):
        value = self.snapshot(state)
        write_json(ACTIVE_STATUS, value)
        write_json(self.output/'latest_status.json', value)
        if history:
            append_jsonl(self.output/'status_history.jsonl', value)
        return value


def run_live(output, *, seconds, poll_seconds, reference=REFERENCE, session=None,
             plc_reader_factory=MitsubishiMCUDPReader):
    from vision.standalone import single_owner
    from vision.standalone_session import VisionSession
    coordinator = Coordinator(output)
    session = session or VisionSession()
    config = configuration(reference, coordinator.output, True)
    began, capture_began, plc_revision = time.monotonic(), None, 0
    plc_worker = ReadOnlyPLCWorker(poll_seconds, plc_reader_factory)
    with single_owner(ROOT/'.runtime/phase09e/owner.lock'), \
            single_owner(ROOT/'.runtime/vision_standalone/owner.lock'):
        coordinator.publish('STARTING')
        try:
            plc_worker.start()
            session.start(config)
            while session.busy:
                now = time.monotonic()
                status = session.status()
                if status['state'] == 'RUNNING' and capture_began is None:
                    capture_began = now
                packet = session.take_latest()
                if packet is not None:
                    coordinator.consume_vision(packet[1])
                    coordinator.publish('RUNNING', history=False)
                revision, plc = plc_worker.latest()
                if revision > plc_revision:
                    plc_revision, coordinator.plc = revision, plc
                    coordinator.publish('RUNNING')
                if ((capture_began is not None and now-capture_began >= seconds)
                        or (capture_began is None and now-began >= 120)):
                    session.stop()
                time.sleep(.05)
        except KeyboardInterrupt:
            session.stop()
        finally:
            if session.busy:
                session.stop()
                while session.busy:
                    session.thread.join(.2)
            plc_worker.close()
            packet = session.take_latest()
            if packet is not None:
                coordinator.consume_vision(packet[1])
            vision_status = session.status()
            last_plc_read = coordinator.plc
            if vision_status['state'] == 'ERROR':
                coordinator.camera.update(status='ERROR', fps=None, inference_ms=None,
                                          object_count=None, latest_object=None)
            else:
                coordinator.camera.update(status='OFFLINE', fps=None, inference_ms=None,
                                          object_count=None, latest_object=None)
            coordinator.plc = dict(status='STOPPED', source='REAL_PLC_MC_READ', readiness='UNAVAILABLE',
                                   values={k: None for k, _, _ in READ_ALLOWLIST},
                                   last_read_at_utc=last_plc_read.get('read_at_utc'), write_performed=False)
            final = coordinator.publish('STOPPED' if vision_status['state'] != 'ERROR' else 'ERROR')
            write_json(coordinator.output/'health_report.json', dict(final_status=final,
                vision_session_status=vision_status, last_plc_read=last_plc_read,
                physical_auto='GATED', online_compare='NOT_VERIFIED'))
    return final


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--confirm-camera-free', action='store_true')
    parser.add_argument('--confirm-plc-read-only', action='store_true')
    parser.add_argument('--seconds', type=float, default=30.)
    parser.add_argument('--plc-poll-seconds', type=float, default=1.)
    parser.add_argument('--reference-summary', type=Path, default=REFERENCE)
    args = parser.parse_args(argv)
    if not args.live:
        print(json.dumps(dict(state='DRY_RUN', camera_opened=False, plc_socket_opened=False,
                              web_status_path=str(ACTIVE_STATUS), plc_write_performed=False,
                              auto_dispatch_enabled=False)))
        return 0
    if not (args.confirm_camera_free and args.confirm_plc_read_only):
        parser.error('LIVE requires camera-free and PLC READ-only confirmations')
    if not math.isfinite(args.seconds) or not 5 <= args.seconds <= 3600:
        parser.error('--seconds must be 5..3600')
    if not math.isfinite(args.plc_poll_seconds) or not .5 <= args.plc_poll_seconds <= 10:
        parser.error('--plc-poll-seconds must be 0.5..10')
    output = ROOT/'.runtime/phase09e'/datetime.now(timezone.utc).strftime('run-%Y%m%dT%H%M%S%fZ')
    final = run_live(output, seconds=args.seconds, poll_seconds=args.plc_poll_seconds,
                     reference=args.reference_summary)
    print(json.dumps(dict(output=str(output), state=final['state'],
                          candidates=final['gateway']['candidate_count'],
                          plc_status=final['plc']['status'], plc_write_performed=False)))
    return 0 if final['state'] == 'STOPPED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
