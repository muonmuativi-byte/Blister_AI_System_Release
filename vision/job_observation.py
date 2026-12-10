"""Phase09B Vision-only boundary. Observation envelopes are NOT Phase09A Jobs.

No camera/model/PLC/DB ownership or I/O. Feed every persisted VisionSession
snapshot in order, never the lossy preview slot. Versioned Candidate mapping lives in gateway/job_candidates.py; V2 transport
remains TEST-only. New session/generation requires a new adapter.
"""
from copy import deepcopy
from hashlib import sha256
import json
from math import isfinite
from uuid import NAMESPACE_URL, uuid5
from vision.observation_timing import assess_timing, validate_limit


class VisionObservationAdapter:
    def __init__(self, max_observation_age_ms=250.):
        self.max_observation_age_ms = validate_limit(max_observation_age_ms)
        self._identity = self._last = self._last_event = None
        self._provenance = self._last_ticks = None

    def consume(self, snapshot):
        """Return one frame envelope, or None for an identical last-frame retry.

        Observations include only current CONFIRMED parents. All tentative,
        lost, ambiguous and unassigned evidence remains in raw_snapshot.
        No quality decision, logical Job creation/update/finalize, or queue.
        """
        s = deepcopy(snapshot)
        fingerprint = sha256(json.dumps(s, sort_keys=True, allow_nan=False).encode()).hexdigest()
        source = {'BASLER LIVE': 'REAL_LIVE', 'REPLAY REAL': 'REAL_REPLAY'}.get(s.get('source'))
        if source is None or s.get('time_source') != 'CAPTURE_TIME':
            raise ValueError('Require explicit real VisionSession source and capture time')
        identity = tuple(s.get(k) for k in ('vision_session_id', 'tracking_generation', 'clock_id'))
        if any(not isinstance(v, str) or not v for v in identity):
            raise ValueError('Missing session/generation/camera clock')
        if self._identity is not None and identity != self._identity:
            raise ValueError('New generation/clock requires a new adapter')
        frame, timestamp = s.get('frame_id'), s.get('timestamp_s')
        if (not isinstance(frame, str) or not frame or type(timestamp) not in (int, float)
                or not isfinite(timestamp) or timestamp < 0):
            raise ValueError('Invalid frame/capture timestamp')
        if self._last:
            if (frame, fingerprint) == (self._last[0], self._last[2]):
                return None
            if frame == self._last[0] or timestamp <= self._last[1]:
                raise ValueError('Conflicting/stale frame')
        acq = s['acquisition']
        if (acq.get('frame_id') != frame or acq.get('timestamp_s') != timestamp
                or ('clock_id' in acq and acq['clock_id'] != identity[2])):
            raise ValueError('Acquisition does not belong to frame')
        if type(acq.get('raw_camera_ticks')) is not int or acq['raw_camera_ticks'] <= 0:
            raise ValueError('Camera ticks required; no host timestamp fallback')
        if source == 'REAL_LIVE':
            if (type(acq.get('host_acquisition_monotonic_ns')) is not int
                    or acq['host_acquisition_monotonic_ns'] <= 0
                    or type(acq.get('tick_frequency_hz')) not in (int, float)
                    or not isfinite(acq['tick_frequency_hz']) or acq['tick_frequency_hz'] <= 0):
                raise ValueError('LIVE requires original host arrival and camera frequency')
        if s.get('model_info', {}).get('profile') != 'V1_BLISTER_POCKET':
            raise ValueError('Require existing five-class V1 model')
        provenance = (source, s['model_info']['sha256'], s['calibration_id'], acq.get('tick_frequency_hz'))
        if self._provenance is not None and provenance != self._provenance:
            raise ValueError('Source/model/calibration/tick frequency changed')
        if self._last_ticks is not None and acq['raw_camera_ticks'] <= self._last_ticks:
            raise ValueError('Camera ticks reset or stale')
        decisions = {}
        for d in s['detections']:
            tid = d.get('track_id')
            if tid:
                if tid in decisions:
                    raise ValueError('Multiple parents assigned to same track')
                decisions[tid] = d['detection']
        timing = assess_timing(s, self.max_observation_age_ms)
        observations, seen, last_event = [], set(), self._last_event
        for obj in s['objects']:
            sid, generation, tid = (obj[k] for k in ('vision_session_id', 'tracking_generation', 'track_id'))
            uid = str(uuid5(NAMESPACE_URL, json.dumps([sid, generation, tid])))
            if ((sid, generation) != identity[:2] or obj['object_uid'] != uid or uid in seen
                    or obj.get('calibration_id') != s['calibration_id']
                    or obj.get('model_id') != s['model_info']['sha256']):
                raise ValueError('Object identity/model/calibration mismatch or duplicate UID')
            seen.add(uid)
            capture = obj.get('capture_time') or {}
            if (capture.get('frame_id') != frame or capture.get('seconds') != timestamp
                    or capture.get('clock_id') != identity[2] or capture.get('source') != 'CAPTURE_TIME'
                    or capture.get('raw_camera_ticks') != acq['raw_camera_ticks']):
                raise ValueError('Object capture does not match frame')
            seq = obj.get('event_sequence_id')
            if (type(seq) is not int or seq <= 0 or (last_event is not None and seq <= last_event)
                    or obj.get('event_id') != f'{sid}/{generation}/{seq}'):
                raise ValueError('Invalid/stale tracking event')
            last_event = seq
            if obj.get('observed') is not True or obj.get('track_state') != 'CONFIRMED':
                continue
            if tid not in decisions:
                raise ValueError('Confirmed object missing current parent')
            parent = decisions[tid]
            pockets = obj['evidence']['latest_pockets']
            if any(p.get('parent_track_id') != tid or p.get('ownership_status') != 'ASSIGNED'
                   for p in pockets):
                raise ValueError('Pocket belongs to another or ambiguous parent')
            observations.append(dict(
                timing=deepcopy(timing), dispatch_status="NOT_EVALUATED_HISTORICAL",
                object_uid=uid, vision_session_id=sid, tracking_generation=generation,
                track_id=tid, tracking_event_id=obj['event_id'], frame_id=frame,
                camera_block_id=acq.get('camera_block_id'), capture_time=deepcopy(capture),
                camera_tick_frequency_hz=acq.get('tick_frequency_hz'),
                host_arrival_monotonic_ns=acq.get('host_acquisition_monotonic_ns'),
                parent_class=parent['class_name'], parent_confidence=parent['confidence'],
                bbox_xyxy=deepcopy(parent['bbox_xyxy_px']), center_px=deepcopy(parent['center_px']),
                pocket_evidence=deepcopy(pockets), pocket_counts=deepcopy(obj['evidence']['latest_counts']),
                detection_roi_status=parent.get('detection_roi_status', 'NOT_CONFIGURED'),
                bbox_inside_detection_roi=parent.get('bbox_inside_detection_roi'),
                image_clipping_status=parent.get('image_clipping_status'),
                class_code=None, quality_valid=False, reason='NOT_EVALUATED',
                calibration_revision=s['calibration_id'], calibration_valid=False,
                calibration_roi_status=obj['calibration_roi_status'],
                board_projection_mm=deepcopy(obj['position']['board_mm']), board_position_valid=False,
                board_projection_status='PROVISIONAL' if obj['position']['board_mm'] is not None else 'UNAVAILABLE',
                world_mm=None, world_coordinate_frame='MACHINE', machine_coordinates_valid=False,
                encoder_at_capture=None, encoder_count_at_capture=None, encoder_snapshot_valid=False,
                synchronization_valid=False, sync_status='UNSYNCHRONIZED', eligible_for_motion=False,
                metadata=dict(source=source, diagnostic_only=True, plc_write_enabled=False)))
        envelope = dict(schema_version='vision-observation-envelope/v1',
                        gateway_mapping_status='USE_VERSIONED_CANDIDATE_ADAPTER_V09B3', source=source,
                        frame_id=frame, timing=timing, observations=observations, raw_snapshot=s)
        # Commit dedup state only after the entire frame has passed validation.
        self._identity, self._last_event = identity, last_event
        self._provenance, self._last_ticks = provenance, acq['raw_camera_ticks']
        self._last = (frame, timestamp, fingerprint)
        return envelope
