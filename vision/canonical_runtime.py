"""Nonblocking canonical Vision -> Quality -> Candidate -> Gateway observer.

The worker consumes the persisted-order VisionSession snapshots. It has no MC
writer, motion command, camera owner, or production recipe approval capability.
"""
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import socket
import threading
import time
from uuid import uuid4

from core.atomic_status import (ATOMIC_TIMING_STAGES, AtomicJSONPublisher, AtomicPublishError,
                                atomic_write_bytes, atomic_write_json)
from gateway.job_candidates import JobCandidateAdapter
from gateway.job_gateway import BlockedVisionGateway, LifecycleLedger
from gateway.motion_job import MotionJobBuilder, MotionLifecycleLedger
from gateway.plc.auto_executor_v3 import unavailable_executor_status
from gateway.plc.revc_diagnostics import MockRevCDiagnosticSource
from gateway.plc.result_mailbox import MAGIC, VERSION, STATUS as ACK_STATUS, crc, get32
from scripts.phase09e_observability import ReadOnlyPLCWorker
from vision.product_recipe import load_recipe
from vision.pick_target import PickTargetPreviewBuilder, unavailable_preview
from vision.conveyor_tracking import ConveyorShadowTracker
from vision.quality_decision import InspectionDecisionGate, QualityDecisionEngine

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.runtime' / 'canonical_runtime'
ACTIVE_STATUS = RUNTIME / 'active_status.json'
RECIPE = ROOT / 'vision/config/product_recipes/blister_live_2x5_draft_20261029.json'
TIMING_STAGES = ('QUEUE_WAIT', 'QUALITY_PROCESSING', 'CANDIDATE_LEDGER_IO',
                 'PREVIEW_JPEG', 'STATUS_PUBLICATION', 'JSONL_WRITE',
                 'TOTAL_CONSUMER_PROCESSING')
ATOMIC_PATHS = {
    'GLOBAL_ACTIVE_STATUS': 'CANONICAL_GLOBAL_STATUS',
    'SESSION_LATEST_STATUS': 'CANONICAL_SESSION_STATUS',
}
FAST_VISION_UDP_HOST = '127.0.0.1'
FAST_VISION_UDP_PORT_DEFAULT = 50560


def _resolve_fast_udp_port(explicit_port=None):
    raw = explicit_port if explicit_port is not None else os.environ.get('BLISTER_VISION_FAST_UDP_PORT', str(FAST_VISION_UDP_PORT_DEFAULT))
    try:
        port = int(str(raw).strip())
    except (TypeError, ValueError):
        return FAST_VISION_UDP_PORT_DEFAULT
    return port if 0 < port <= 65535 else 0


def session_logs_disabled(explicit=None):
    """Return True when per-frame session disk logs should be skipped (e.g., Release builds)."""
    if explicit is not None:
        return bool(explicit)
    raw = os.environ.get('BLISTER_DISABLE_SESSION_LOGS')
    if raw is not None and str(raw).strip() != '':
        return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')
    return (Path(__file__).resolve().parents[1] / 'RELEASE_MANIFEST.json').is_file()


def _utc():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _write_json(path, value):
    atomic_write_json(path, value)


def _append(path, value):
    with Path(path).open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(value, separators=(',', ':'), allow_nan=False) + '\n')
        stream.flush()


class CanonicalRuntime:
    """Bounded single worker. submit() never waits for storage or PLC activity."""
    def __init__(self, *, runtime_root=RUNTIME, recipe_path=RECIPE, capacity=500,
                 diagnostic_source=None, plc_polling=True, plc_worker=None,
                 plc_stale_after_seconds=3.0, slow_stage_threshold_ms=250.0,
                 pick_target_builder=None, conveyor_tracker=None, motion_job_builder=None,
                 inspection_gate=None, routine_publish_interval_seconds=.5,
                 fast_udp_port=None, disable_session_logs=None):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError('Positive canonical runtime queue capacity required')
        self.root = Path(runtime_root)
        self.recipe_path = Path(recipe_path)
        self.capacity = capacity
        if (type(plc_stale_after_seconds) not in (int, float)
                or plc_stale_after_seconds <= 0):
            raise ValueError('Positive PLC stale threshold required')
        self.runtime_session_id = str(uuid4())
        self._active_path = ACTIVE_STATUS if self.root == RUNTIME else self.root/'active_status.json'
        self._publisher = AtomicJSONPublisher(self._active_path)
        self.queue = Queue(maxsize=capacity)
        self.diagnostic_source = diagnostic_source or MockRevCDiagnosticSource()
        self._lock = threading.Lock()
        self._closed = False
        self._overflow = 0
        self._error = None
        self._error_detail = None
        self._publish_error = None
        self._publish_failures = 0
        self._preview_revision = 0
        self._pick_target_builder = pick_target_builder or PickTargetPreviewBuilder()
        self._conveyor_tracker = conveyor_tracker or ConveyorShadowTracker(
            stale_after_seconds=plc_stale_after_seconds)
        self._motion_job_builder = motion_job_builder or MotionJobBuilder()
        self._inspection_gate = (inspection_gate if isinstance(inspection_gate, InspectionDecisionGate)
                                 else InspectionDecisionGate(inspection_gate)
                                 if inspection_gate is not None else None)
        self._preview_next_monotonic = float('-inf')
        if (type(routine_publish_interval_seconds) not in (int, float)
                or routine_publish_interval_seconds <= 0
                or routine_publish_interval_seconds >= plc_stale_after_seconds):
            raise ValueError('Routine publication interval must be positive and below stale threshold')
        self._routine_publish_interval_ns = int(routine_publish_interval_seconds * 1e9)
        self._last_vision_routine_publish_ns = None
        self._last_plc_routine_publish_ns = None
        self._routine_publish_pending = None
        self._routine_publications_skipped = 0
        self._preview_backpressure_depth = max(2, capacity // 2)
        self._preview_backpressure_skips = 0
        self._fast_udp_port = _resolve_fast_udp_port(fast_udp_port)
        self._disable_session_logs = session_logs_disabled(disable_session_logs)
        self._fast_udp_sock = None
        if self._fast_udp_port > 0:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setblocking(False)
                self._fast_udp_sock = sock
            except OSError:
                self._fast_udp_sock = None
        self._pipeline = None
        self._latest = None
        self._vision_terminal = None
        if (type(slow_stage_threshold_ms) not in (int, float)
                or slow_stage_threshold_ms <= 0):
            raise ValueError('Positive slow-stage threshold required')
        self._slow_stage_threshold_ms = float(slow_stage_threshold_ms)
        self._timings = {name: dict(count=0, total_ms=0.0, max_ms=0.0,
                                    last_ms=None, samples=deque(maxlen=256))
                         for name in TIMING_STAGES}
        self._status_gaps = dict(count=0, total_ms=0.0, max_ms=0.0,
                                 last_ms=None, samples=deque(maxlen=256))
        self._last_status_publish_ns = None
        self._last_status_publish_utc = None
        self._current_stage = None
        self._latest_success = None
        self._slow_events = deque(maxlen=32)
        self._atomic_timings = {
            path_type: dict(publisher_identity=publisher_identity,
                publications=0, successes=0, failures=0, total_retries=0,
                publications_with_retry=0, max_retries=0,
                publication_reasons={},
                stages={name: dict(count=0, total_ms=0.0, max_ms=0.0,
                                   last_ms=None, samples=deque(maxlen=256))
                        for name in ATOMIC_TIMING_STAGES},
                slow_events=deque(maxlen=32), errors=deque(maxlen=16))
            for path_type, publisher_identity in ATOMIC_PATHS.items()
        }
        self._max_queue_depth = 0
        self._plc_worker = plc_worker if plc_worker is not None else (
            ReadOnlyPLCWorker(1.0) if plc_polling else None)
        self._plc_revision = self._plc_polls = self._plc_responses = 0
        self._plc_updated_monotonic = None
        self._plc_last_success_utc = None
        self._plc_stale_after = float(plc_stale_after_seconds)
        self._plc = dict(status='NOT_POLLED' if self._plc_worker else 'DISABLED',
            source='REAL_PLC_MC_READ' if self._plc_worker else 'PLC_READ_DISABLED_FOR_TEST',
            readiness='UNAVAILABLE', values={}, rows=[], valid_responses=0,
            expected_responses=6, rtt_ms=None, write_performed=False,
            axis4_encoder=None, auto_executor=unavailable_executor_status())
        try:
            if self._plc_worker is not None:
                self._plc_worker.start()
            self._thread = threading.Thread(target=self._run, name='canonical-vision-runtime', daemon=False)
            self._thread.start()
        except Exception:
            self._publisher.close()
            raise

    @staticmethod
    def _metric_value(metric):
        samples = sorted(metric['samples'])
        p95 = (samples[max(0, (95 * len(samples) + 99) // 100 - 1)]
               if samples else None)
        return dict(count=metric['count'],
                    average_ms=(round(metric['total_ms']/metric['count'], 3)
                                if metric['count'] else None),
                    max_ms=round(metric['max_ms'], 3) if metric['count'] else None,
                    p95_ms=round(p95, 3) if p95 is not None else None,
                    last_ms=(round(metric['last_ms'], 3)
                             if metric['last_ms'] is not None else None),
                    sample_count=len(samples))

    def _record_timing(self, name, elapsed_ms, *, frame_id=None):
        with self._lock:
            metric = self._timings[name]
            metric['count'] += 1
            metric['total_ms'] += elapsed_ms
            metric['max_ms'] = max(metric['max_ms'], elapsed_ms)
            metric['last_ms'] = elapsed_ms
            metric['samples'].append(elapsed_ms)
            if elapsed_ms >= self._slow_stage_threshold_ms:
                self._slow_events.append(dict(stage=name, elapsed_ms=round(elapsed_ms, 3),
                    frame_id=frame_id, observed_at_utc=_utc()))

    def _record_atomic_timing(self, diagnostics):
        if not diagnostics:
            return
        path_type = diagnostics.get('path_type')
        if path_type not in self._atomic_timings:
            return
        with self._lock:
            target = self._atomic_timings[path_type]
            target['publications'] += 1
            target['successes'] += int(bool(diagnostics.get('success')))
            target['failures'] += int(not diagnostics.get('success'))
            retries = int(diagnostics.get('retry_count') or 0)
            target['total_retries'] += retries
            target['publications_with_retry'] += int(retries > 0)
            target['max_retries'] = max(target['max_retries'], retries)
            reason = diagnostics.get('publication_reason') or 'UNSPECIFIED'
            target['publication_reasons'][reason] = (
                target['publication_reasons'].get(reason, 0) + 1)
            for name in ATOMIC_TIMING_STAGES:
                elapsed_ms = float((diagnostics.get('stages_ms') or {}).get(name, 0.0))
                metric = target['stages'][name]
                metric['count'] += 1
                metric['total_ms'] += elapsed_ms
                metric['max_ms'] = max(metric['max_ms'], elapsed_ms)
                metric['last_ms'] = elapsed_ms
                metric['samples'].append(elapsed_ms)
                if elapsed_ms >= self._slow_stage_threshold_ms:
                    target['slow_events'].append(dict(
                        stage=name, elapsed_ms=round(elapsed_ms, 3),
                        publisher_identity=diagnostics.get('publisher_identity'),
                        path_type=path_type,
                        runtime_session_id=diagnostics.get('runtime_session_id'),
                        vision_session_id=diagnostics.get('vision_session_id'),
                        frame_id=diagnostics.get('frame_id'),
                        publication_reason=diagnostics.get('publication_reason'),
                        retry_count=retries, observed_at_utc=_utc()))
            for error in diagnostics.get('errors') or []:
                target['errors'].append(dict(
                    publisher_identity=diagnostics.get('publisher_identity'),
                    path_type=path_type,
                    runtime_session_id=diagnostics.get('runtime_session_id'),
                    vision_session_id=diagnostics.get('vision_session_id'),
                    frame_id=diagnostics.get('frame_id'),
                    publication_reason=diagnostics.get('publication_reason'),
                    attempt=error.get('attempt'),
                    exception_type=error.get('exception_type'),
                    winerror=error.get('winerror'), errno=error.get('errno'),
                    observed_at_utc=_utc()))

    @contextmanager
    def _stage(self, name, *, frame_id=None, vision_session_id=None):
        started_ns = time.perf_counter_ns()
        current = dict(stage=name, frame_id=frame_id,
                       vision_session_id=vision_session_id,
                       started_at_utc=_utc(), started_monotonic_ns=started_ns)
        with self._lock:
            previous = self._current_stage
            self._current_stage = current
        try:
            yield
        finally:
            elapsed_ms = (time.perf_counter_ns()-started_ns)/1_000_000
            self._record_timing(name, elapsed_ms, frame_id=frame_id)
            with self._lock:
                self._current_stage = previous

    def _record_status_success(self):
        now_ns = time.perf_counter_ns()
        now_utc = _utc()
        with self._lock:
            if self._last_status_publish_ns is not None:
                elapsed_ms = (now_ns-self._last_status_publish_ns)/1_000_000
                metric = self._status_gaps
                metric['count'] += 1
                metric['total_ms'] += elapsed_ms
                metric['max_ms'] = max(metric['max_ms'], elapsed_ms)
                metric['last_ms'] = elapsed_ms
                metric['samples'].append(elapsed_ms)
            self._last_status_publish_ns = now_ns
            self._last_status_publish_utc = now_utc

    def _timing_snapshot(self):
        with self._lock:
            stages = {name: self._metric_value(metric)
                      for name, metric in self._timings.items()}
            status_gap = self._metric_value(self._status_gaps)
            current = deepcopy(self._current_stage)
            if current:
                current['elapsed_ms'] = round(
                    (time.perf_counter_ns()-current.pop('started_monotonic_ns'))/1_000_000, 3)
            atomic_publication = {}
            for path_type, value in self._atomic_timings.items():
                atomic_publication[path_type] = dict(
                    publisher_identity=value['publisher_identity'],
                    publications=value['publications'], successes=value['successes'],
                    failures=value['failures'], total_retries=value['total_retries'],
                    publications_with_retry=value['publications_with_retry'],
                    max_retries=value['max_retries'],
                    publication_reasons=dict(value['publication_reasons']),
                    stages={name: self._metric_value(metric)
                            for name, metric in value['stages'].items()},
                    slow_events=list(value['slow_events']), errors=list(value['errors']))
            return dict(schema_version='canonical-timing/v1', clock='PERF_COUNTER_MONOTONIC',
                slow_stage_threshold_ms=self._slow_stage_threshold_ms,
                stages=stages, status_update_gap=status_gap,
                atomic_publication=atomic_publication,
                current_stage=current, latest_successful_processing=deepcopy(self._latest_success),
                last_status_publication_at_utc=self._last_status_publish_utc,
                queue=dict(capacity=self.capacity, current_depth=self.queue.qsize(),
                           max_observed_depth=self._max_queue_depth),
                slow_events=list(self._slow_events))

    def _append_timed(self, path, value, *, frame_id=None):
        if self._disable_session_logs:
            return
        with self._stage('JSONL_WRITE', frame_id=frame_id):
            _append(path, value)

    @staticmethod
    def _mailbox_ack_state(words):
        if not isinstance(words, list) or len(words) != 16:
            return 'UNAVAILABLE'
        if words == [0] * 16:
            return 'ALL_ZERO_UNVERIFIED'
        if words[:2] != [MAGIC, VERSION]:
            return 'INVALID_MAGIC_OR_VERSION'
        if crc(words[:14]) != get32(words, 14):
            return 'INVALID_CRC'
        if words[2] not in (0, 1):
            return 'INVALID_READY'
        name = next((name for name, code in ACK_STATUS.items() if code == words[3]), None)
        return name or 'UNKNOWN_STATUS'

    def _refresh_plc(self):
        if self._plc_worker is None:
            return False
        revision, value = self._plc_worker.latest()
        if revision <= self._plc_revision or value is None:
            return False
        self._plc_revision = revision
        self._plc_polls += 1
        self._plc_responses += value.get('valid_responses', 0)
        self._plc_updated_monotonic = time.monotonic()
        if value.get('status') == 'CONNECTED':
            self._plc_last_success_utc = value.get('completed_at_utc')
        self._plc = deepcopy(value)
        new_ranges = value.get('live_new_ranges_read') is True
        self._plc.update(poll_count=self._plc_polls,
            response_count=self._plc_responses,
            last_successful_read_at_utc=self._plc_last_success_utc,
            mailbox_ack_state=self._mailbox_ack_state(value.get('values', {}).get('mailbox_ack')),
            live_verified_allowlist=True,
            revc_new_ranges=('LIVE_COHERENT_READ' if new_ranges
                              and (value.get('reconciliation') or {}).get('coherent') is True
                              else 'LIVE_READ_INVALID' if new_ranges
                              else 'UNVERIFIED_NOT_READ'),
            write_performed=False)
        if self._pipeline:
            self._append_timed(self._pipeline['output']/'plc_reads.jsonl', self._plc)
        return True

    def submit(self, snapshot, preview_frame=None):
        """Queue one immutable completed snapshot or fail closed on overflow."""
        if self._closed:
            raise RuntimeError('Canonical runtime is closed')
        enqueued_ns = time.perf_counter_ns()
        metadata = dict(enqueued_monotonic_ns=enqueued_ns,
                        frame_id=snapshot.get('frame_id'),
                        vision_session_id=snapshot.get('vision_session_id'))
        try:
            self.queue.put_nowait(('snapshot', (snapshot, preview_frame, metadata)))
            with self._lock:
                self._max_queue_depth = max(self._max_queue_depth, self.queue.qsize())
            return True
        except Full:
            with self._lock:
                self._overflow += 1
                if self.capacity <= 10:
                    self._error = 'SNAPSHOT_QUEUE_OVERFLOW_NEWEST_REJECTED'
                    current = deepcopy(self._current_stage)
                    if current:
                        current.pop('started_monotonic_ns', None)
                        current['elapsed_ms'] = round((time.perf_counter_ns()
                            - self._current_stage['started_monotonic_ns'])/1_000_000, 3)
                    evidence = dict(runtime_session_id=self.runtime_session_id,
                        vision_session_id=snapshot.get('vision_session_id'),
                        tracking_generation=snapshot.get('tracking_generation'),
                        frame_id=snapshot.get('frame_id'), queue_capacity=self.capacity,
                        queue_depth=self.queue.qsize(), overflow_count=self._overflow,
                        consumer_stage=current,
                        latest_successful_processing=deepcopy(self._latest_success),
                        observed_at_utc=_utc())
                    self._error_detail = dict(
                        code='SNAPSHOT_QUEUE_OVERFLOW_NEWEST_REJECTED',
                        message=('Canonical snapshot queue is full; newest snapshot was rejected '
                                 'and downstream remains fail-closed.'), evidence=evidence)
                    return False
                else:
                    try:
                        self.queue.get_nowait()
                    except Empty:
                        pass
                    try:
                        self.queue.put_nowait(('snapshot', (snapshot, preview_frame, metadata)))
                        return True
                    except Full:
                        return False

    def submit_preview(self, snapshot, preview_frame):
        return self.submit(snapshot, preview_frame=preview_frame)

    def session_end(self, status):
        if self._closed:
            return False
        try:
            # Inference/source cleanup has finished, so a bounded wait is safe and
            # preserves the terminal lifecycle marker without blocking frames.
            self.queue.put(('end', deepcopy(status)), timeout=5)
            return True
        except Full:
            with self._lock:
                self._overflow += 1
                self._error = 'SESSION_END_QUEUE_OVERFLOW'
                self._error_detail = dict(code='SESSION_END_QUEUE_OVERFLOW',
                    message='Canonical queue stayed full while recording the terminal Vision state.',
                    evidence=dict(runtime_session_id=self.runtime_session_id,
                        queue_capacity=self.capacity, queue_depth=self.queue.qsize(),
                        overflow_count=self._overflow,
                        latest_successful_processing=deepcopy(self._latest_success),
                        observed_at_utc=_utc()))
            return False

    def _new_pipeline(self, snapshot):
        stamp = datetime.now(timezone.utc).strftime('run-%Y%m%dT%H%M%S%fZ')
        output = self.root / 'sessions' / stamp
        persist_logs = not self._disable_session_logs
        if persist_logs:
            output.mkdir(parents=True, exist_ok=False)
        recipe = load_recipe(self.recipe_path, usage='diagnostic')
        pipeline = dict(identity=(snapshot['vision_session_id'], snapshot['tracking_generation']),
            output=output, adapter=JobCandidateAdapter(),
            quality=QualityDecisionEngine(recipe, diagnostic_only=True),
            ledger=LifecycleLedger(output/'gateway_lifecycle.jsonl', persist=persist_logs), candidates={},
            motion_ledger=MotionLifecycleLedger(output/'motion_lifecycle.jsonl', persist=persist_logs),
            quality_by_uid={}, motion_jobs={}, track_uid={},
            inspection_gate=self._inspection_gate,
            gateway=None, frames=0, observations=0, duplicates=0, quality_results=0,
            latest_candidate=None, latest_quality=None, source=None, finalized=False)
        pipeline['gateway'] = BlockedVisionGateway(pipeline['ledger'])
        self._pipeline = pipeline
        if self._plc_polls:
            self._append_timed(output/'plc_reads.jsonl', self._plc)
        return pipeline

    def _commit_quality(self, identity, context):
        p = self._pipeline
        uid = identity[2]
        if uid in p['quality_by_uid']:
            return p['quality_by_uid'][uid]
        candidate = p['candidates'].get(uid)
        context = deepcopy(context)
        context['candidate_id'] = candidate.get('job_id') if candidate else None
        with self._stage('QUALITY_PROCESSING', vision_session_id=identity[0]):
            result = p['quality'].finalize(identity,
                decision_timestamp=context.get('decision_timestamp'),
                finalization_context=context)
        with self._stage('CANDIDATE_LEDGER_IO', vision_session_id=identity[0]):
            gateway_result = (p['gateway'].ingest_quality_result(candidate, result)
                              if candidate is not None else {'status': 'NO_CONFIRMED_CANDIDATE'})
        self._append_timed(p['output']/'quality_results.jsonl', result)
        self._append_timed(p['output']/'quality_gateway_trace.jsonl', dict(
            object_uid=uid, quality_status=result['quality_label'],
            quality_valid=result['quality_valid'], gateway=gateway_result['status'],
            finalization=deepcopy(result['finalization'])))
        p['quality_results'] += 1
        p['quality_by_uid'][uid] = result
        p['latest_quality'] = dict(object_uid=uid,
            quality_status=result['quality_label'], quality_valid=result['quality_valid'],
            diagnostic=result.get('diagnostic'), rejection_reason=result.get('rejection_reason'),
            evidence_frame_range=deepcopy(result.get('evidence_frame_range')),
            representative_frame=deepcopy(result.get('representative_frame')),
            finalization=deepcopy(result.get('finalization')),
            recipe_revision=result.get('recipe_revision'))
        latest_object = p.get('camera', {}).get('latest_object')
        if latest_object and latest_object.get('object_uid') == uid:
            latest_object.update(quality_status=result['quality_label'],
                                 quality_valid=result['quality_valid'])
        for confirmed_obj in p.get('camera', {}).get('confirmed_objects') or []:
            if confirmed_obj and confirmed_obj.get('object_uid') == uid:
                confirmed_obj.update(quality_status=result['quality_label'],
                                     quality_valid=result['quality_valid'])
        return result

    def _finalize(self, reason):
        p = self._pipeline
        if p is None or p['finalized']:
            return
        for identity in p['quality'].identities():
            self._commit_quality(identity, dict(trigger='SESSION_ENDED_UNDECIDED',
                gate_id=None, decision_timestamp=None, position_anchor=None,
                terminal_reason=reason))
        # Persist exactly one immutable shadow decision for each Candidate.  A
        # non-latest object has no current target and therefore remains rejected.
        latest_pick = p.get('camera', {}).get('pick_target') or {}
        latest_shadow = p.get('camera', {}).get('conveyor_tracking') or {}
        for uid, candidate in p['candidates'].items():
            target = latest_pick if latest_pick.get('object_uid') == uid else {}
            shadow = latest_shadow if latest_shadow.get('object_uid') == uid else {}
            job = self._motion_job_builder.build(candidate,
                quality_result=p['quality_by_uid'].get(uid), pick_target=target,
                conveyor_shadow=shadow, plc=self._plc,
                executor_contract=dict(approved=False, source2_approved=False, version=None))
            p['motion_ledger'].register(job)
            p['motion_jobs'][uid] = job
            self._append_timed(p['output']/'motion_jobs.jsonl', job)
        p['finalized'] = True
        p['camera'].update(status='ERROR' if reason == 'ERROR' else 'OFFLINE')
        self._routine_publish_pending = None
        if not self._disable_session_logs:
            _write_json(p['output']/'integration_summary.json', dict(
                schema_version='real-camera-pc-plc-web-session/v1',
                runtime_session_id=self.runtime_session_id,
                vision_session_id=p['identity'][0], tracking_generation=p['identity'][1],
                source=p['source'], frames=p['frames'], observations=p['observations'],
                candidates=len(p['candidates']), duplicate_observations=p['duplicates'],
                quality_results=p['quality_results'], motion_jobs=len(p['motion_jobs']),
                motion_job_lifecycle='SHADOW_ONLY', plc_poll_count=self._plc_polls,
                plc_response_count=self._plc_responses,
                plc_last_successful_read_at_utc=self._plc_last_success_utc,
                plc_write_performed=False, motion_command_created=False,
                terminal_reason=reason, completed_at_utc=_utc(),
                error=deepcopy(self._error_detail), timing=self._timing_snapshot()))
        self._publish('STOPPED', terminal_reason=reason,
                      publication_reason='TERMINAL_STATUS')
        if not self._disable_session_logs:
            _write_json(p['output']/'timing_diagnostics.json', self._timing_snapshot())

    def _consume(self, snapshot, preview_frame=None):
        identity = (snapshot['vision_session_id'], snapshot['tracking_generation'])
        if self._pipeline is None or self._pipeline['identity'] != identity:
            self._finalize('NEW_TRACKING_GENERATION')
            p = self._new_pipeline(snapshot)
        else:
            p = self._pipeline
        result = p['adapter'].consume(snapshot)
        p['frames'] += 1
        p['observations'] += result['observations']
        p['duplicates'] += sum(t['action'] in ('SAME_UID_NO_NEW_CANDIDATE',
                                                'IDENTICAL_FRAME_RETRY')
                               for t in result['trace'])
        # Quality receives every current confirmed observation before Candidate intake.
        with self._stage('QUALITY_PROCESSING', frame_id=snapshot['frame_id'],
                         vision_session_id=snapshot['vision_session_id']):
            quality_outcomes = [(observation, p['quality'].consume(
                observation, frame_audit=snapshot))
                for observation in result.get('observation_events', [])]
        for observation, outcome in quality_outcomes:
            self._append_timed(p['output']/'quality_trace.jsonl', dict(
                frame_id=snapshot['frame_id'], object_uid=observation['object_uid'],
                status=outcome['status']), frame_id=snapshot['frame_id'])
            p['track_uid'][observation['track_id']] = observation['object_uid']
        for candidate in result['candidates']:
            with self._stage('CANDIDATE_LEDGER_IO', frame_id=snapshot['frame_id'],
                             vision_session_id=snapshot['vision_session_id']):
                outcome = p['gateway'].ingest_candidate(candidate)
            p['candidates'][candidate['object_uid']] = candidate
            p['latest_candidate'] = dict(job_id=candidate['job_id'],
                object_uid=candidate['object_uid'], source=candidate['source'],
                quality_status='NOT_EVALUATED', quality_valid=False,
                eligible_for_motion=False, ledger_status=outcome['status'])
            self._append_timed(p['output']/'job_candidates.jsonl', candidate,
                               frame_id=snapshot['frame_id'])
        if p['inspection_gate'] is not None:
            for observation, outcome in quality_outcomes:
                # A confirmed identity may still have an ambiguous current
                # parent/pocket association.  It remains observable, but that
                # frame cannot close the immutable product inspection.
                if outcome['status'] == 'FRAME_REJECTED_AMBIGUOUS':
                    continue
                event = p['inspection_gate'].observe(observation)
                if event is not None:
                    self._commit_quality((observation['vision_session_id'],
                        observation['tracking_generation'], observation['object_uid']), event)
        for expired in snapshot.get('expired_tracks', []):
            uid = p['track_uid'].get(expired.get('track_id'))
            if uid and uid not in p['quality_by_uid']:
                self._commit_quality((snapshot['vision_session_id'],
                    snapshot['tracking_generation'], uid), dict(
                    trigger='EXPIRED_UNDECIDED', gate_id=(p['inspection_gate'].config['gate_id']
                        if p['inspection_gate'] is not None else None),
                    decision_timestamp=None, position_anchor=None,
                    track_id=expired.get('track_id'),
                    last_observed_s=expired.get('last_observed_s')))
        p['source'] = {'BASLER LIVE': 'REAL_LIVE', 'REPLAY REAL': 'REAL_REPLAY'}[snapshot['source']]
        current = [x for x in snapshot.get('objects', [])
                   if x.get('observed') and x.get('track_state') == 'CONFIRMED']
        latest = current[-1] if current else None
        prior_preview = p.get('camera', {}).get('preview')
        p['camera'] = dict(status='STREAMING', source=p['source'],
            last_frame_at_utc=snapshot.get('processing_timestamp_utc'),
            fps=snapshot.get('capture_fps'), inference_ms=snapshot.get('inference_ms'),
            host_acquisition_age_ms=snapshot.get('host_acquisition_age_ms'),
            frame_id=snapshot['frame_id'], object_count=len(current),
            processed_frames=p['frames'],
            model=dict(profile=snapshot.get('model_info', {}).get('profile'),
                       sha256=snapshot.get('model_info', {}).get('sha256'),
                       path=snapshot.get('model_info', {}).get('path')),
            latest_object=self._latest_object(snapshot, latest),
            confirmed_objects=[self._latest_object(snapshot, item) for item in current],
            pick_target=(self._pick_target_builder.build(snapshot, latest) if latest
                         else unavailable_preview(snapshot)),
            provenance=dict(vision_session_id=snapshot['vision_session_id'],
                tracking_generation=snapshot['tracking_generation'],
                camera_clock_id=snapshot['clock_id'],
                raw_camera_ticks=snapshot['acquisition']['raw_camera_ticks'],
                capture_wall_ns=snapshot['acquisition'].get('capture_wall_ns')))
        if prior_preview:
            p['camera']['preview'] = prior_preview
        # Push ultra-low-latency localhost UDP datagram (<0.2ms) BEFORE disk status I/O so Fly-Pick never stalls behind Windows replace().
        self._push_fast_udp(p['camera'])
        # Publish active_status BEFORE supervisory JPEG compression so Fly-Pick never stalls behind 33..733ms JPEG IO.
        self._publish_routine('RUNNING', publication_reason='PER_FRAME_ROUTINE')
        with self._stage('PREVIEW_JPEG', frame_id=snapshot['frame_id'],
                         vision_session_id=snapshot['vision_session_id']):
            self._publish_preview(p, snapshot, preview_frame, current)

    def _push_fast_udp(self, camera_payload):
        sock = self._fast_udp_sock
        if sock is None or self._fast_udp_port <= 0 or not isinstance(camera_payload, dict):
            return
        try:
            prov = camera_payload.get('provenance') or {}
            msg = {
                'schema_version': 'vision-fast-udp/v1',
                'frame_id': camera_payload.get('frame_id'),
                'inference_ms': camera_payload.get('inference_ms'),
                'capture_wall_ns': prov.get('capture_wall_ns'),
                'confirmed_objects': camera_payload.get('confirmed_objects') or [],
                'latest_object': camera_payload.get('latest_object'),
            }
            data = json.dumps(msg, separators=(',', ':'), allow_nan=False).encode('utf-8')
            if len(data) <= 60000:
                sock.sendto(data, (FAST_VISION_UDP_HOST, self._fast_udp_port))
        except Exception:
            pass

    def _publish_preview(self, pipeline, snapshot, frame, current):
        """Encode at most 2 FPS on the canonical worker, never on inference."""
        now = time.monotonic()
        if frame is None or now < self._preview_next_monotonic:
            return
        # Preview is supervisory. Never let JPEG/disk latency hold identity,
        # Quality or Candidate processing while the bounded snapshot queue is
        # already under pressure. The last preview keeps its original timestamp.
        if self.queue.qsize() >= self._preview_backpressure_depth:
            self._preview_backpressure_skips += 1
            return
        self._preview_next_monotonic = now + .5
        import cv2
        height, width = frame.shape[:2]
        scale = min(1, 960/width, 720/height)
        image = cv2.resize(frame, (max(1, int(width*scale)), max(1, int(height*scale))),
                           interpolation=cv2.INTER_AREA)
        ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if not ok:
            return
        self._preview_revision += 1
        name = f'{self.runtime_session_id}-{self._preview_revision}.jpg'
        path = self.root/'previews'/name
        atomic_write_bytes(path, encoded.tobytes())
        detections = []
        for obj in current:
            parent = next((row.get('detection') for row in snapshot.get('detections', [])
                           if row.get('track_id') == obj.get('track_id')), None)
            if parent:
                detections.append(dict(class_name='Blister', confidence=parent.get('confidence'),
                    bbox_xyxy_px=parent.get('bbox_xyxy_px'), center_px=parent.get('center_px')))
        pipeline['camera']['preview'] = dict(status='LIVE', revision=self._preview_revision,
            file_name=name, observed_at_utc=snapshot.get('processing_timestamp_utc'),
            width_px=1280, height_px=960, detections=detections)
        files = sorted((self.root/'previews').glob(f'{self.runtime_session_id}-*.jpg'),
                       key=lambda item: item.stat().st_mtime, reverse=True)
        for old in files[3:]:
            try: old.unlink()
            except OSError: pass

    @staticmethod
    def _latest_object(snapshot, latest):
        if latest is None:
            return None
        parent = next((row.get('detection') for row in snapshot.get('detections', [])
                       if row.get('track_id') == latest.get('track_id')), None)
        return dict(object_uid=latest['object_uid'], track_state=latest['track_state'],
            track_id=latest.get('track_id'),
            raw_yolo_class=parent.get('class_name') if parent else None,
            confidence=parent.get('confidence') if parent else None,
            bbox_xyxy_px=parent.get('bbox_xyxy_px') if parent else None,
            center_px=parent.get('center_px') if parent else None,
            live_pocket_counts=deepcopy((latest.get('evidence') or {}).get('latest_counts')),
            pockets=deepcopy(parent.get('pockets') or (latest.get('evidence') or {}).get('latest_pockets') or []),
            detection_roi_status=latest.get('detection_roi_status'),
            calibration_roi_status=latest.get('calibration_roi_status'),
            quality_status='NOT_EVALUATED', quality_valid=False)

    def _status(self, state, terminal_reason=None):
        p = self._pipeline
        with self._lock:
            overflow, error = self._overflow, self._error
            error_detail = deepcopy(self._error_detail)
        source = p['source'] if p and p['source'] else 'SYSTEM_INTEGRATION'
        diagnostics = self.diagnostic_source.poll()
        idle_status = ('ERROR' if self._vision_terminal and self._vision_terminal.get('state') == 'ERROR'
                       else 'OFFLINE' if self._vision_terminal else 'IDLE')
        camera = (deepcopy(p.get('camera')) if p and p.get('camera') else
                  dict(status=idle_status, source=source, last_frame_at_utc=None, fps=None,
                       inference_ms=None, frame_id=None, object_count=0, latest_object=None,
                       confirmed_objects=[], provenance=None))
        plc = deepcopy(self._plc)
        plc.setdefault('auto_executor', unavailable_executor_status())
        if (self._plc_worker is not None and self._plc_updated_monotonic is not None
                and time.monotonic()-self._plc_updated_monotonic > self._plc_stale_after):
            plc.update(status='STALE', readiness='UNAVAILABLE',
                       values={key: None for key in plc.get('values', {})},
                       mailbox_ack_state='UNAVAILABLE')
            plc['auto_executor'] = unavailable_executor_status()
            plc['auto_executor'].update(telemetry_status='STALE',
                                        reason_codes=['EXECUTOR_V3_TELEMETRY_STALE'])
        camera['conveyor_tracking'] = self._conveyor_tracker.build(
            camera, plc, now_monotonic_ns=time.perf_counter_ns())
        latest_uid = (camera.get('latest_object') or {}).get('object_uid')
        candidate = p['candidates'].get(latest_uid) if p and latest_uid else None
        motion_preview = (self._motion_job_builder.build(candidate,
            quality_result=p['quality_by_uid'].get(latest_uid),
            pick_target=camera.get('pick_target'),
            conveyor_shadow=camera.get('conveyor_tracking'), plc=plc,
            executor_contract=dict(approved=False, source2_approved=False, version=None))
            if candidate else None)
        plc['diagnostics_revc_mock'] = diagnostics
        plc.setdefault('live_new_ranges_read', False)
        return dict(schema_version='canonical-runtime/v1',
            runtime_session_id=self.runtime_session_id,
            vision_session_id=p['identity'][0] if p else None,
            tracking_generation=p['identity'][1] if p else None,
            generated_at_utc=_utc(),
            source=source, state='ERROR' if error or self._publish_error else state,
            terminal_reason=terminal_reason, camera=camera,
            quality_recipe=dict(revision=(p['quality'].recipe.revision if p else None),
                approval_status=(p['quality'].recipe.approval_status if p else 'PROPOSED'),
                production_allowed=False),
            plc=plc,
            gateway=dict(status='HOLDING_INVALID_CANDIDATES',
                candidate_count=len(p['candidates']) if p else 0,
                duplicate_observations=p['duplicates'] if p else 0, queue_depth=0,
                latest_candidate=p['latest_candidate'] if p else None,
                latest_quality=p['latest_quality'] if p else None,
                motion_job=motion_preview,
                writer_owner_active=False, source2='BLOCKED', dispatch_enabled=False,
                plc_write_performed=False,
                restart_policy='DURABLE_LEDGER_NO_AUTOMATIC_MOTION_REPLAY'),
            final_inspection=dict(
                gate_status=('CONFIGURED_DIAGNOSTIC_ONLY' if p and p.get('inspection_gate')
                             else 'DISABLED_NO_APPROVED_GEOMETRY'),
                gate=(deepcopy(p['inspection_gate'].config)
                      if p and p.get('inspection_gate') else None),
                finalized_count=len(p['quality_by_uid']) if p else 0,
                latest=deepcopy(p['latest_quality']) if p else None,
                production_allowed=False),
            transport=dict(queue_capacity=self.capacity, queue_depth=self.queue.qsize(),
                overflow_count=overflow, overflow_policy='REJECT_NEWEST_FAIL_CLOSED',
                routine_publish_interval_ms=self._routine_publish_interval_ns/1_000_000,
                routine_publications_skipped=self._routine_publications_skipped,
                preview_backpressure_depth=self._preview_backpressure_depth,
                preview_backpressure_skips=self._preview_backpressure_skips),
            timing=self._timing_snapshot(),
            safety=dict(plc_write_performed=False, motion_command_created=False,
                        auto_dispatch_enabled=False),
            status_publisher=dict(authoritative_writer=True,
                health='ERROR' if self._publish_error else 'HEALTHY',
                failure_count=self._publish_failures, error=self._publish_error),
            error=error or self._publish_error,
            error_detail=(error_detail if error_detail else
                (dict(code='STATUS_PUBLICATION_FAILED', message=self._publish_error,
                      evidence=dict(runtime_session_id=self.runtime_session_id,
                                    observed_at_utc=_utc()))
                 if self._publish_error else None)))

    def _publish_routine(self, state, *, publication_reason, _count_skip=True):
        """Bound routine disk publications; error/terminal paths stay immediate.

        Vision PER_FRAME_ROUTINE and PLC routine updates use independent
        throttle clocks so PLC heartbeats never block or skip live Vision
        frames. Live Vision frames publish immediately whenever the queue has
        no backlog (qsize == 0) and coalesce only under backpressure.
        """
        now_ns = time.perf_counter_ns()
        if publication_reason == 'PER_FRAME_ROUTINE':
            if (self.queue.qsize() > 0
                    and self._last_vision_routine_publish_ns is not None
                    and now_ns - self._last_vision_routine_publish_ns < self._routine_publish_interval_ns):
                if _count_skip:
                    self._routine_publications_skipped += 1
                self._routine_publish_pending = (state, publication_reason)
                return False
            self._routine_publish_pending = None
            try:
                return self._publish(state, publication_reason=publication_reason)
            finally:
                self._last_vision_routine_publish_ns = time.perf_counter_ns()
        if (self._last_plc_routine_publish_ns is not None
                and now_ns - self._last_plc_routine_publish_ns < self._routine_publish_interval_ns):
            if _count_skip:
                self._routine_publications_skipped += 1
            if (self._routine_publish_pending is None
                    or self._routine_publish_pending[1] != 'PER_FRAME_ROUTINE'):
                self._routine_publish_pending = (state, publication_reason)
            return False
        self._routine_publish_pending = None
        try:
            return self._publish(state, publication_reason=publication_reason)
        finally:
            self._last_plc_routine_publish_ns = time.perf_counter_ns()

    def _flush_routine_publish(self):
        pending = self._routine_publish_pending
        if pending is None:
            return False
        return self._publish_routine(pending[0], publication_reason=pending[1],
                                     _count_skip=False)

    def _publish(self, state, terminal_reason=None, *, publication_reason=None):
        # A prior transient failure is cleared for this attempt. If this attempt
        # fails, the current failure is restored below and latest() stays fail-closed.
        with self._lock:
            self._publish_error = None
        value = self._status(state, terminal_reason)
        frame_id = (value.get('camera') or {}).get('frame_id')
        context = dict(runtime_session_id=self.runtime_session_id,
                       vision_session_id=value.get('vision_session_id'), frame_id=frame_id,
                       publication_reason=(publication_reason or 'DIRECT_STATE_TRANSITION'))
        # Routine status is ephemeral and replaced atomically. Avoid putting a
        # filesystem durability barrier in the consumer critical path; ERROR,
        # terminal and state-transition evidence retains fsync durability.
        durable = context['publication_reason'] not in (
            'PER_FRAME_ROUTINE', 'PLC_UPDATE_HEARTBEAT', 'PLC_UPDATE_AFTER_EVENT')
        context['durability'] = 'DURABLE' if durable else 'ATOMIC_EPHEMERAL'
        try:
            with self._stage('STATUS_PUBLICATION'):
                diagnostics = self._publisher.publish(value, context=dict(context,
                    publisher_identity=ATOMIC_PATHS['GLOBAL_ACTIVE_STATUS'],
                    path_type='GLOBAL_ACTIVE_STATUS'))
                self._record_atomic_timing(diagnostics)
                if self._pipeline and not self._disable_session_logs:
                    diagnostics = atomic_write_json(
                        self._pipeline['output']/'latest_status.json', value,
                        context=dict(context,
                            publisher_identity=ATOMIC_PATHS['SESSION_LATEST_STATUS'],
                            path_type='SESSION_LATEST_STATUS'), durable=durable)
                    self._record_atomic_timing(diagnostics)
        except AtomicPublishError as exc:
            self._record_atomic_timing(exc.diagnostics)
            with self._lock:
                self._publish_failures += 1
                self._publish_error = str(exc)
            failed = self._status(state, terminal_reason)
            with self._lock:
                self._latest = deepcopy(failed)
            return False
        except OSError as exc:
            self._record_atomic_timing(getattr(exc, 'atomic_diagnostics', None))
            raise
        self._record_status_success()
        if self._pipeline:
            self._append_timed(self._pipeline['output']/'status_history.jsonl', value)
        with self._lock:
            self._latest = deepcopy(value)
        return True

    def latest(self):
        with self._lock:
            return deepcopy(self._latest)

    def _runtime_state(self):
        return ('RUNNING' if self._pipeline is not None and not self._pipeline['finalized']
                else 'WAITING_FOR_VISION')

    def _run(self):
        while True:
            try:
                kind, value = self.queue.get(timeout=.25)
            except Empty:
                if self._refresh_plc():
                    self._publish_routine(self._runtime_state(),
                                          publication_reason='PLC_UPDATE_HEARTBEAT')
                self._flush_routine_publish()
                continue
            try:
                if kind == 'close':
                    self._finalize('RUNTIME_CLOSED')
                    return
                if kind == 'end':
                    self._vision_terminal = deepcopy(value)
                    self._finalize(value.get('state', 'SESSION_ENDED'))
                    if self._pipeline is None:
                        self._publish('ERROR' if value.get('state') == 'ERROR' else 'WAITING_FOR_VISION',
                                      publication_reason='VISION_STATE_TRANSITION')
                else:
                    snapshot, preview, metadata = value
                    queue_wait_ms = ((time.perf_counter_ns()
                                      - metadata['enqueued_monotonic_ns'])/1_000_000)
                    self._record_timing('QUEUE_WAIT', queue_wait_ms,
                                        frame_id=metadata.get('frame_id'))
                    started_ns = time.perf_counter_ns()
                    with self._stage('TOTAL_CONSUMER_PROCESSING',
                                     frame_id=metadata.get('frame_id'),
                                     vision_session_id=metadata.get('vision_session_id')):
                        self._consume(snapshot, preview)
                    with self._lock:
                        self._latest_success = dict(
                            runtime_session_id=self.runtime_session_id,
                            vision_session_id=metadata.get('vision_session_id'),
                            frame_id=metadata.get('frame_id'),
                            completed_at_utc=_utc(), queue_wait_ms=round(queue_wait_ms, 3),
                            consumer_processing_ms=round(
                                (time.perf_counter_ns()-started_ns)/1_000_000, 3),
                            queue_depth_after_dequeue=self.queue.qsize())
                if self._refresh_plc():
                    self._publish_routine(self._runtime_state(),
                                          publication_reason='PLC_UPDATE_AFTER_EVENT')
                self._flush_routine_publish()
            except Exception as exc:
                with self._lock:
                    self._error = f'{type(exc).__name__}: {exc}'
                    self._error_detail = dict(code='CANONICAL_CONSUMER_EXCEPTION',
                        message=self._error,
                        evidence=dict(runtime_session_id=self.runtime_session_id,
                            consumer_stage=deepcopy(self._current_stage),
                            latest_successful_processing=deepcopy(self._latest_success),
                            observed_at_utc=_utc()))
                try:
                    self._publish('ERROR', publication_reason='ERROR_STATUS')
                except Exception:
                    pass
            finally:
                self.queue.task_done()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._plc_worker is not None:
            self._plc_worker.close()
        self.queue.join()
        self.queue.put(('close', None))
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise RuntimeError('Canonical runtime worker did not close')
        if self._fast_udp_sock is not None:
            try:
                self._fast_udp_sock.close()
            except OSError:
                pass
            self._fast_udp_sock = None
        self._publisher.close()
