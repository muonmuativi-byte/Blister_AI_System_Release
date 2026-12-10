"""Bounded single-owner VisionSession -> observation artifacts. Never writes PLC.

Default DRY_RUN. --replay performs fresh inference; --frames exports saved
snapshots. --live --confirm-camera-free is operator-only acquisition. Versioned Job Candidates
can be exported separately with scripts.phase09b_candidates; V2 remains TEST-only.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import time

from vision.job_observation import VisionObservationAdapter
from vision.observation_timing import validate_limit

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / '.runtime/vision_v153_multi_object/run-20261023T040901932067Z/after-replay/run-20261023T041640027332Z/summary.json'


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False), encoding='utf-8')
    temporary.replace(path)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def export_frames(frames_path, out, *, session_status=None, max_objects=10000, max_observation_age_ms=250.):
    """Stream all saved snapshots; preview slot is never the evidence source.

    One summary per UID, latest confirmed evidence retained as HISTORICAL.
    This is not a logical Job or Gateway queue. Overflow fails visibly.
    """
    if type(max_objects) is not int or max_objects <= 0:
        raise ValueError('Positive object summary capacity required')
    out = Path(out)
    adapter, objects = VisionObservationAdapter(max_observation_age_ms), {}
    report = dict(timing_counts={}, max_observation_age_ms=max_observation_age_ms, state='EXPORTING', frames=0, observation_events=0, unique_objects=0,
                  duplicate_frames_ignored=0, skipped_blocks=0, skipped_blocks_unknown_frames=0,
                  inference_ms_total=0., inference_ms_max=None, host_arrival_age_ms_max=None,
                  source=None, source_frames=str(Path(frames_path).resolve()),
                  source_session_status=session_status, jobs_created=0, plc_write_enabled=False,
                  job_mapping_status='BLOCKED_V2_TEST_ONLY_USE_CANDIDATE_ADAPTER', error=None)
    started = time.perf_counter()
    try:
        with Path(frames_path).open(encoding='utf-8') as source, \
                (out/'observations.jsonl').open('x', encoding='utf-8') as observations, \
                (out/'detections.jsonl').open('x', encoding='utf-8') as detections:
            for line in source:
                if not line.endswith('\n'):
                    raise ValueError('Incomplete source JSONL tail; preserve original, do not accept partial frame')
                snap = json.loads(line)
                envelope = adapter.consume(snap)
                if envelope is None:
                    report['duplicate_frames_ignored'] += 1
                    continue
                new = {o['object_uid'] for o in envelope['observations']} - objects.keys()
                if len(objects)+len(new) > max_objects:
                    raise ValueError('OBJECT_SUMMARY_CAPACITY_REACHED; no silent eviction')
                # Full raw detector, associations, clocks and model metadata remain traceable.
                detections.write(json.dumps(envelope.pop('raw_snapshot'), allow_nan=False)+'\n')
                detections.flush()
                envelope['evidence'] = dict(file='detections.jsonl', line=report['frames']+1)
                observations.write(json.dumps(envelope, allow_nan=False)+'\n')
                observations.flush()
                timing_status = envelope['timing']['status']
                report['timing_counts'][timing_status] = report['timing_counts'].get(timing_status, 0)+1
                report['frames'] += 1
                report['source'] = envelope['source']
                report['observation_events'] += len(envelope['observations'])
                for obs in envelope['observations']:
                    uid = obs['object_uid']
                    if uid not in objects:
                        objects[uid] = dict(object_uid=uid, first_frame_id=obs['frame_id'],
                                            confirmed_observations=0, latest_confirmed_observation=None,
                                            evidence_state='HISTORICAL_NOT_CURRENT', is_job=False)
                    objects[uid]['confirmed_observations'] += 1
                    objects[uid]['latest_confirmed_observation'] = obs
                skipped = snap.get('acquisition_skipped_blocks')
                if skipped is None:
                    report['skipped_blocks_unknown_frames'] += 1
                else:
                    report['skipped_blocks'] += skipped
                for field, total, maximum in [('inference_ms', 'inference_ms_total', 'inference_ms_max'),
                                               ('host_acquisition_age_ms', None, 'host_arrival_age_ms_max')]:
                    value = snap.get(field)
                    if value is not None:
                        if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                            raise ValueError('Invalid processing latency')
                        if total:
                            report[total] += value
                        report[maximum] = max(value, report[maximum] or 0)
        report['state'] = 'COMPLETE' if not session_status or session_status['state'] in ('COMPLETED','STOPPED') else 'SOURCE_ERROR'
        if report['state'] == 'COMPLETE' and not report['frames']:
            report['state'] = 'NO_FRAMES'
        report['source_sha256'] = digest(frames_path)
    except KeyboardInterrupt:
        report.update(state='CANCELLED', error='OPERATOR_CANCELLED_EXPORT; source frame log preserved')
    except Exception as exc:
        report.update(state='ERROR', error=f'{type(exc).__name__}: {exc}')
    finally:
        report.update(unique_objects=len(objects), export_seconds=time.perf_counter()-started,
                      skipped_block_semantics='UNPROCESSED_BLOCK_IDS_NOT_PROVEN_NETWORK_LOSS')
        write_json(out/'objects_summary.json', dict(is_job_queue=False, objects=list(objects.values())))
        write_json(out/'session_summary.json', report)
        write_json(out/'validity_report.json', dict(
            timing_counts=report['timing_counts'], max_observation_age_ms=max_observation_age_ms,
            timing_policy='PROVISIONAL_DIAGNOSTIC_NOT_MOTION', dispatch_status='NOT_EVALUATED_HISTORICAL',
            status=report['state'], source=report['source'], quality_valid=False,
            quality_reason='NOT_EVALUATED', coordinates_valid=False,
            coordinates_reason='PROVISIONAL_BOARD_NO_ACCEPTED_MACHINE_TCP_TRANSFORM',
            encoder_snapshot_valid=False, encoder_reason='NO_CAPTURE_CLOCK_MAPPING',
            eligible_for_motion=False, jobs_created=0, job_mapping_status=report['job_mapping_status'],
            gx_simulator='PENDING', plc_hardware='PENDING', plc_write_enabled=False,
            note='Live source label does not establish calibration, quality, sync or motion acceptance'))
    return report


def configuration(reference, out, live):
    # Read exact existing files and check preserved hashes, never change camera/model/ROI/H.
    from vision.standalone_session import SessionConfig
    summary = json.loads(Path(reference).read_text(encoding='utf-8'))
    paths = summary['input_sha256']
    for path, sha in paths.items():
        if digest(path) != sha:
            raise ValueError('Reference input changed: '+path)
    def one(suffix):
        matches = [p for p in paths if p.endswith(suffix)]
        if len(matches) != 1:
            raise ValueError('Require exactly one reference '+suffix)
        return matches[0]
    manifest = one('sequence.json')
    serial = json.loads(Path(manifest).read_text(encoding='utf-8'))['camera_serial']
    if summary['model_info']['profile'] != 'V1_BLISTER_POCKET':
        raise ValueError('Require five-class V1 reference')
    return SessionConfig(source='BASLER LIVE' if live else 'REPLAY REAL', manifest=manifest,
        model=summary['model_info']['path'], calibration=one('board-plane.json'),
        setup_id=summary['setup_id'], output_root=str(out/'vision'), serial=serial,
        live_confirmed=live, detection_roi=one('detection_roi_v1.json'))


def run_session(config, out, *, seconds, session=None, max_observation_age_ms=250.):
    from vision.standalone_session import VisionSession
    session = session or VisionSession()
    began = time.monotonic()
    capture_start = None
    try:
        session.start(config)
        while session.busy:
            status = session.status()
            if status['state'] == 'RUNNING' and capture_start is None:
                capture_start = time.monotonic()
            if config.source == 'BASLER LIVE':
                if ((capture_start is not None and time.monotonic()-capture_start >= seconds)
                        or (capture_start is None and time.monotonic()-began >= 120)):
                    session.stop()
            time.sleep(.05)
    except KeyboardInterrupt:
        session.stop()
    finally:
        # Keep owner lock until worker has released its camera and finished logs.
        if session.busy:
            session.stop()
            while session.busy:
                session.thread.join(.2)
    status = session.status()
    write_json(out/'vision_status.json', status)
    frames = Path(status['output'])/'frames.jsonl' if status.get('output') else None
    if not frames or not frames.is_file():
        raise RuntimeError('VisionSession produced no frame log: '+str(status))
    report = export_frames(frames, out, session_status=status, max_observation_age_ms=max_observation_age_ms)
    packet = session.take_latest()
    if packet is not None:
        from vision.calibration import core as c
        # Historical last overlay only, never used to count or export observations.
        ok, data = c.cv2.imencode('.png', packet[0])
        if ok:
            (out/'preview_last_historical.png').write_bytes(data.tobytes())
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--live', action='store_true')
    mode.add_argument('--replay', action='store_true')
    mode.add_argument('--frames', type=Path)
    p.add_argument('--confirm-camera-free', action='store_true')
    p.add_argument('--reference-summary', type=Path, default=REFERENCE)
    p.add_argument('--max-observation-age-ms', type=float, default=250.)
    p.add_argument('--seconds', type=float, default=30.)
    p.add_argument('--output-root', type=Path, default=ROOT/'.runtime/phase09b_live_observations')
    a = p.parse_args(argv)
    try:
        validate_limit(a.max_observation_age_ms)
    except ValueError as exc:
        p.error(str(exc))
    if a.live != a.confirm_camera_free:
        p.error('--live requires --confirm-camera-free; confirmation applies only to LIVE')
    if not math.isfinite(a.seconds) or not 1 <= a.seconds <= 300:
        p.error('--seconds must be 1..300')
    if not (a.live or a.replay or a.frames):
        print(json.dumps(dict(state='DRY_RUN', camera_opened=False, plc_write_enabled=False,
                              job_mapping_status='BLOCKED_V2_TEST_ONLY_USE_CANDIDATE_ADAPTER',
                              reference_summary=str(a.reference_summary))))
        return 0
    out = a.output_root/datetime.now(timezone.utc).strftime('run-%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True, exist_ok=False)
    try:
        if a.frames:
            report = export_frames(a.frames, out, max_observation_age_ms=a.max_observation_age_ms)
        else:
            from vision.standalone import single_owner
            # Same lock as Standalone and dual recorder. SDK also refuses Pylon control ownership.
            with single_owner(ROOT/'.runtime/vision_standalone/owner.lock'):
                config = configuration(a.reference_summary, out, a.live)
                report = run_session(config, out, seconds=a.seconds, max_observation_age_ms=a.max_observation_age_ms)
        print(json.dumps(dict(output=str(out), **report)))
        return 0 if report['state'] == 'COMPLETE' else 1
    except Exception as exc:
        error = dict(state='ERROR', error=f'{type(exc).__name__}: {exc}', plc_write_enabled=False,
                     jobs_created=0, live_capture_status='FAILED_OR_NOT_STARTED',
                     job_mapping_status='BLOCKED_V2_TEST_ONLY_USE_CANDIDATE_ADAPTER')
        write_json(out/'run_error.json', error)
        print(json.dumps(dict(output=str(out), **error)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
