"""Versioned diagnostic Candidates derived through the verified Phase09A source.

No transport, PLC addresses, network, motion commands or final quality decisions.
One immutable first-confirmed Candidate per UID; later evidence is trace-only.
"""
from copy import deepcopy
from hashlib import sha256
import json
from math import isclose, isfinite
from pathlib import Path
from types import ModuleType
from uuid import NAMESPACE_URL, uuid5

from vision.job_observation import VisionObservationAdapter

ROOT = Path(__file__).resolve().parents[1]
LEGACY_PATH = ROOT/'Documentation/PLC_PHASE09_HANDOFF/20261029_bridge/phase09a_build_jobs.py'
LEGACY_SHA256 = '16c86c51f33ee5e382ff27d6105bd51adb80b93e276c14f5423c130b30d01e82'
VERSION = 'blister-job-candidate/09B.3-v1'
QUALITY_VIEW_VERSION = 'blister-job-candidate-quality-view/v1'


def load_legacy(path=LEGACY_PATH):
    """Execute only the reviewed, pinned original bytes, without touching its files."""
    data = Path(path).read_bytes()
    if sha256(data).hexdigest() != LEGACY_SHA256:
        raise ValueError('Phase09A source hash mismatch; review required')
    module = ModuleType('verified_phase09a_legacy')
    exec(compile(data, str(path), 'exec'), module.__dict__)
    return module.make_jobs


def candidate_id(observation):
    identity = [observation[k] for k in ('vision_session_id', 'tracking_generation', 'object_uid')]
    return str(uuid5(NAMESPACE_URL, VERSION+'/'+json.dumps(identity, separators=(',', ':'))))


def gateway_admission(candidate):
    """Review interface only. A Candidate is never an enqueueable V2 TEST record."""
    return dict(status='BLOCKED', candidate_id=candidate.get('job_id'),
                source=candidate.get('source'), protocol_version=2,
                reasons=['CANDIDATE_ONLY_NOT_RELEASED', 'V2_ACCEPTS_SIMULATED_TEST_ONLY',
                         'SOURCE2_PROTOCOL_MIGRATION_NOT_APPROVED', 'QUALITY_NOT_ACCEPTED',
                         'MACHINE_TCP_NOT_ACCEPTED', 'ENCODER_SYNC_NOT_ACCEPTED',
                         'HISTORICAL_EVIDENCE_NOT_DISPATCH_AUTHORIZATION',
                         candidate.get('timing', {}).get('status', 'TIMING_UNKNOWN')],
                enqueue_allowed=False, protocol_seq=None, plc_write_enabled=False)


def attach_quality_result(candidate, quality_result):
    """Create an auditable view; preserve the immutable Phase09B.3 Candidate."""
    expected = tuple(candidate.get(k) for k in
                     ('vision_session_id', 'tracking_generation', 'object_uid'))
    actual = tuple(quality_result.get(k) for k in
                   ('vision_session_id', 'tracking_generation', 'object_uid'))
    if expected != actual or any(not value for value in expected):
        raise ValueError('QualityResult does not belong to Candidate identity')
    if quality_result.get('schema_version') != 'vision-quality-result/v1' or quality_result.get('final') is not True:
        raise ValueError('Final versioned QualityResult required')
    if quality_result.get('quality_valid') != (quality_result.get('class_code') in (1, 2, 3, 4)):
        raise ValueError('QualityResult code/validity mismatch')
    view = dict(schema_version=QUALITY_VIEW_VERSION,
                base_candidate_sha256=sha256(json.dumps(candidate, sort_keys=True,
                    separators=(',', ':'), allow_nan=False).encode()).hexdigest(),
                candidate=deepcopy(candidate), quality_result=deepcopy(quality_result),
                quality_status='FINAL' if quality_result['quality_valid'] else 'UNKNOWN',
                class_code=quality_result['class_code'] if quality_result['quality_valid'] else None,
                quality_valid=quality_result['quality_valid'], coordinates_valid=False,
                encoder_snapshot_valid=False, eligible_for_motion=False,
                motion_gate_reasons=deepcopy(quality_result.get('motion_gate_reasons', [])),
                gateway_admission=deepcopy(candidate.get('gateway_admission')))
    return view


class JobCandidateAdapter:
    def __init__(self, *, max_observation_age_ms=250., capacity=10000):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError('Positive Candidate capacity required')
        self.legacy = load_legacy()
        self.observations = VisionObservationAdapter(max_observation_age_ms)
        self.capacity = capacity
        self.jobs = {}
        self.closed = False

    def _build(self, observation, snapshot):
        o, s = observation, snapshot
        # The camera clock identifier is evidence, not an invented hardware serial.
        legacy = self.legacy(dict(frame_id=o['frame_id'], camera_id=s['clock_id'], detections=[dict(
            class_name=o['parent_class'], confidence=o['parent_confidence'], bbox_xyxy=o['bbox_xyxy'])]))['jobs'][0]
        center = o['center_px']
        b = o['bbox_xyxy']
        if (not isinstance(center, list) or len(center) != 2
                or any(type(v) not in (int, float) or not isfinite(v) for v in center)
                or not all(isclose(v, expected, rel_tol=0, abs_tol=1e-6)
                           for v, expected in zip(center, [(b[0]+b[2])/2, (b[1]+b[3])/2]))):
            raise ValueError('Center does not match detector bbox evidence')
        job = deepcopy(legacy)
        job.update(schema_version=VERSION, job_id=candidate_id(o), object_uid=o['object_uid'],
            vision_session_id=o['vision_session_id'], tracking_generation=o['tracking_generation'],
            source=o['metadata']['source'], camera_id_semantics='RECORDED_CAMERA_CLOCK_ID_NOT_SERIAL',
            status='CANDIDATE_WAIT_VALIDATION', candidate_policy='FIRST_CONFIRMED_IMMUTABLE',
            quality_decision_finalized=False, quality_status='NOT_EVALUATED', quality_valid=False,
            raw_yolo_class=o['parent_class'], confidence=o['parent_confidence'], center_px=deepcopy(center),
            class_code=None, world_mm=None, world_coordinate_frame='MACHINE', coordinates_valid=False,
            encoder_count_at_capture=None, encoder_snapshot_valid=False, protocol_seq=None,
            eligible_for_motion=False, dispatch_status='NOT_EVALUATED_HISTORICAL',
            timing=deepcopy(o['timing']), capture_time=deepcopy(o['capture_time']),
            pocket_evidence=deepcopy(o['pocket_evidence']), pocket_counts=deepcopy(o['pocket_counts']),
            board_projection_mm=deepcopy(o['board_projection_mm']), board_position_valid=False,
            calibration_revision=o['calibration_revision'], model_sha256=s['model_info']['sha256'],
            legacy_projection=legacy, legacy_source_sha256=LEGACY_SHA256,
            observation=deepcopy(o),
            clock_provenance=dict(acquisition=deepcopy(s['acquisition']),
                processing_timestamp_utc=s.get('processing_timestamp_utc'),
                host_processing_end_monotonic_ns=s.get('host_processing_end_monotonic_ns'),
                host_processing_clock_id=s.get('host_processing_clock_id')),
            plc_write_performed=False, motion_command_performed=False)
        job['gateway_admission'] = gateway_admission(job)
        return job

    def consume(self, snapshot):
        """Normalize real raw evidence via existing Observation adapter, then dedup.

        Entire frame is transactional. Invalid second object cannot leave the first
        issued. LOST/tentative objects remain trace-only; dedup state is never evicted.
        New session/generation requires a fresh adapter. IDs remain stable on re-export.
        """
        if self.closed:
            raise ValueError('Candidate export finalized; create a new adapter for a new stream')
        next_observations = deepcopy(self.observations)
        envelope = next_observations.consume(snapshot)
        if envelope is None:
            return dict(candidates=[], trace=[dict(frame_id=snapshot['frame_id'], action='IDENTICAL_FRAME_RETRY')],
                        observations=0, duplicate_frame=True)
        new, trace = [], []
        observed = {o['object_uid']: o for o in envelope['observations']}
        for obj in envelope['raw_snapshot']['objects']:
            uid = obj['object_uid']
            o = observed.get(uid)
            row = dict(frame_id=snapshot['frame_id'], object_uid=uid, track_state=obj['track_state'],
                       tracking_event_id=obj['event_id'], job_id=self.jobs.get(uid, {}).get('job_id'),
                       timing=envelope['timing'], source=envelope['source'])
            if o is None:
                row['action'] = 'NOT_CURRENT_CONFIRMED'
            else:
                # Validate even suppressed updates; never hide malformed evidence under dedup.
                job = self._build(o, envelope['raw_snapshot'])
                row.update(job_id=job['job_id'], capture_time=o['capture_time'])
                if uid in self.jobs:
                    row['action'] = 'SAME_UID_NO_NEW_CANDIDATE'
                else:
                    row['action'] = 'CANDIDATE_CREATED'
                    new.append(job)
            trace.append(row)
        if len(self.jobs)+len(new) > self.capacity:
            raise ValueError('CANDIDATE_CAPACITY_REACHED; no silent eviction')
        self.observations = next_observations
        self.jobs.update({j['object_uid']: deepcopy(j) for j in new})
        return dict(candidates=new, trace=trace, observations=len(observed),
                    observation_events=deepcopy(envelope['observations']), duplicate_frame=False)

    def finalize(self):
        """Close historical export only, never finalize quality or release a Job."""
        self.closed = True
        return dict(state='HISTORICAL_EXPORT_COMPLETE', candidate_count=len(self.jobs),
                    quality_decision_finalized=False, released_jobs=0, eligible_for_motion=False)
