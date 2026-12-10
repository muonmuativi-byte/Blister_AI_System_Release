"""V1.5 pure offline association contract; no I/O, camera, model or PLC owner.

Consumes ObjectLedger events and normalized encoder evidence. A clock map is
external evidence, never estimated from unrelated sessions by this module.
Outputs never authorize motion or convert motor feedback into belt/TCP position.
"""
from math import isfinite
import json
from uuid import NAMESPACE_URL, uuid5


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def diagnostic_rows(rows):
    """Preserve existing encoder parser guards. Host receive time is NOT source time."""
    return [dict(sample_id=f"{r['clock_id']}/{r['sample_index']}",
                 clock_id=r['clock_id'], source_time_s=None,
                 source_age_s=r.get('sample_age'), position_mm=r['position_mm'],
                 raw_position_signed32=r['raw_position_signed32'],
                 encoder_epoch=r.get('encoder_epoch'), reset=r.get('reset'),
                 coherent=r.get('coherent') is True, valid=r.get('validity') is True,
                 cpu_status=r.get('cpu_status'), servo_alarm=r.get('servo_alarm'),
                 status_verified=r.get('status_verified') is True,
                 time_uncertainty_s=None, evidence_kind='REAL',
                 request_start=r['request_start'], request_end=r['request_end'])
            for r in rows]


def associate_capture(event, samples, mapping, *, max_gap_s, max_age_s,
                      max_uncertainty_s):
    """Interpolate motor position only inside evidenced brackets and clock domain.

    Mapping fields: camera_clock_id, encoder_clock_id, vision_session_id,
    tracking_generation, encoder_epoch, scale, offset_s, valid_from_s,
    valid_to_s, uncertainty_s, evidence_kind (SIMULATED or VERIFIED), revision.
    Limits are explicit caller policy, not machine acceptance defaults.
    """
    result = dict(schema='encoder-camera-association/v1.5-offline',
                  object_uid=event.get('object_uid'),
                  vision_session_id=event.get('vision_session_id'),
                  tracking_generation=event.get('tracking_generation'),
                  capture_time=event.get('capture_time'),
                  sync_status='UNSYNCHRONIZED', reason=None, sample_ids=[],
                  encoder_at_capture_mm=None, encoder_epoch=None,
                  uncertainty_s=None, mapping_revision=None,
                  belt_displacement_mm=None, blister_position_mm=None,
                  predicted_pick_mm=None, calibration_valid=False,
                  machine_ready=False, handoff_valid=False)

    def reject(reason, status='INVALID'):
        return dict(result, reason=reason, sync_status=status)

    if any(not _number(x) or x <= 0 for x in (max_gap_s, max_age_s, max_uncertainty_s)):
        return reject('INVALID_POLICY')
    keys = ('vision_session_id', 'tracking_generation', 'track_id', 'object_uid')
    if any(not isinstance(event.get(k), str) or not event[k] for k in keys):
        return reject('MISSING_IDENTITY')
    identity = json.dumps([event[k] for k in keys[:3]])
    if event['object_uid'] != str(uuid5(NAMESPACE_URL, identity)):
        return reject('OBJECT_UID_REUSED_OR_MISMATCH')
    if event.get('observed') is not True:
        return reject('OBJECT_NOT_CURRENT')
    capture = event.get('capture_time') or {}
    t = capture.get('seconds')
    if not _number(t) or capture.get('source') not in ('CAPTURE_TIME', 'SIMULATED_TIME'):
        return reject('CAPTURE_TIME_REQUIRED')
    if not mapping:
        return reject('NO_CLOCK_MAPPING', 'UNSYNCHRONIZED')
    simulated = mapping.get('evidence_kind') == 'SIMULATED'
    if mapping.get('evidence_kind') not in ('SIMULATED', 'VERIFIED') or not mapping.get('revision'):
        return reject('UNVERIFIED_CLOCK_MAPPING', 'UNSYNCHRONIZED')
    if simulated != (capture['source'] == 'SIMULATED_TIME'):
        return reject('MIXED_SIMULATION_REAL')
    if not simulated:
        if (event.get('detection_roi_status') != 'PASS'
                or event.get('calibration_roi_status') != 'PASS'):
            return reject('REAL_ROI_NOT_VERIFIED', 'UNSYNCHRONIZED')
        if any(s.get('cpu_status') != 'RUN' or s.get('servo_alarm') is not False
               or s.get('status_verified') is not True for s in samples):
            return reject('PLC_SERVO_STATUS_UNVERIFIED', 'UNSYNCHRONIZED')
    if any(mapping.get(k) != event[k] for k in keys[:2]) or mapping.get('camera_clock_id') != capture.get('clock_id'):
        return reject('CLOCK_OR_SESSION_MISMATCH', 'UNSYNCHRONIZED')
    fields = ('scale', 'offset_s', 'valid_from_s', 'valid_to_s', 'uncertainty_s')
    if any(not _number(mapping.get(k)) for k in fields) or mapping['scale'] <= 0 or mapping['uncertainty_s'] < 0:
        return reject('INVALID_CLOCK_MAPPING')
    if not mapping['valid_from_s'] <= t <= mapping['valid_to_s']:
        return reject('CLOCK_MAPPING_EXPIRED')
    epoch = mapping.get('encoder_epoch')
    if not isinstance(epoch, str) or not epoch or not mapping.get('encoder_clock_id'):
        return reject('UNKNOWN_EPOCH_OR_CLOCK')
    mapped = t*mapping['scale'] + mapping['offset_s']
    if not isfinite(mapped):
        return reject('INVALID_MAPPED_TIME')
    if len(samples) < 2:
        return reject('MISSING_BRACKETS')
    times, ids = [], set()
    for s in samples:
        if (s.get('evidence_kind') != ('SIMULATED' if simulated else 'REAL')
                or s.get('encoder_epoch') != epoch or s.get('clock_id') != mapping['encoder_clock_id']
                or s.get('reset') is not False):
            return reject('SOURCE_EPOCH_RESET_OR_CLOCK_MISMATCH')
        if s.get('valid') is not True or s.get('coherent') is not True:
            return reject('ENCODER_SOURCE_UNVERIFIED')
        if (any(not _number(s.get(k)) for k in ('source_time_s', 'source_age_s', 'time_uncertainty_s', 'position_mm'))
                or not 0 <= s['source_age_s'] <= max_age_s or s['time_uncertainty_s'] < 0):
            return reject('STALE_OR_UNKNOWN_SOURCE_TIME')
        raw = s.get('raw_position_signed32')
        if type(raw) is not int or not -2**31 <= raw < 2**31 or abs(raw*.0001-s['position_mm']) > 1e-8:
            return reject('RAW_SCALE_INVALID')
        if not s.get('sample_id') or s['sample_id'] in ids or (times and s['source_time_s'] <= times[-1]):
            return reject('DUPLICATE_OR_NONMONOTONIC_SAMPLE')
        ids.add(s['sample_id']); times.append(s['source_time_s'])
    for a, b in zip(samples, samples[1:]):
        if not a['source_time_s'] <= mapped <= b['source_time_s']:
            continue
        gap = b['source_time_s']-a['source_time_s']
        uncertainty = mapping['uncertainty_s'] + max(a['time_uncertainty_s'], b['time_uncertainty_s'])
        if gap > max_gap_s or uncertainty > max_uncertainty_s:
            return reject('GAP_OR_UNCERTAINTY_EXCEEDED')
        if mapped-uncertainty < a['source_time_s'] or mapped+uncertainty > b['source_time_s']:
            return reject('UNCERTAINTY_OUTSIDE_BRACKETS')
        if abs(b['raw_position_signed32']-a['raw_position_signed32']) >= 2**31:
            return reject('ROLLOVER_OR_RESET_UNRESOLVED')
        alpha = (mapped-a['source_time_s'])/gap
        return dict(result, sync_status='SIMULATED_ALIGNED' if simulated else 'ALIGNED_DIAGNOSTIC',
                    reason='LINEAR_INTERPOLATION_NOT_MACHINE_ACCEPTANCE',
                    encoder_at_capture_mm=a['position_mm']+alpha*(b['position_mm']-a['position_mm']),
                    encoder_epoch=epoch, sample_ids=[a['sample_id'], b['sample_id']],
                    uncertainty_s=uncertainty, mapping_revision=mapping['revision'])
    return reject('MISSING_BRACKETS_NO_EXTRAPOLATION')


def object_encoder_displacement(first, last, samples, mapping, **policy):
    """Diagnostic motor-feedback delta for two observations of the SAME UID.

    No extrapolation, deduplication counter, belt/no-slip assumption or pick target.
    """
    result = dict(sync_status='INVALID', reason='IDENTITY_OR_ORDER_MISMATCH',
                  object_uid=last.get('object_uid'), motor_displacement_mm=None,
                  belt_displacement_mm=None, blister_position_mm=None,
                  predicted_pick_mm=None, machine_ready=False)
    a = associate_capture(first, samples, mapping, **policy)
    b = associate_capture(last, samples, mapping, **policy)
    if any(r['encoder_at_capture_mm'] is None for r in (a, b)):
        bad = a if a['encoder_at_capture_mm'] is None else b
        return dict(result, sync_status=bad['sync_status'], reason=bad['reason'])
    if (any(first.get(k) != last.get(k) for k in
            ('object_uid', 'vision_session_id', 'tracking_generation', 'track_id'))
            or first['capture_time']['seconds'] >= last['capture_time']['seconds']):
        return result
    return dict(result, sync_status=b['sync_status'],
                reason='MOTOR_FEEDBACK_DELTA_NOT_BELT_OR_BLISTER',
                motor_displacement_mm=b['encoder_at_capture_mm']-a['encoder_at_capture_mm'])
