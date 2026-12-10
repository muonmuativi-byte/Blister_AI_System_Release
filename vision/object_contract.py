"""Offline per-track evidence ledger and blocked handoff drafts. No routing/PLC transport.

Positive labels are vocabulary only until recipe, slot registration, temporal policy,
class mapping and acceptance are approved. Track identity is not physical Product_ID.
"""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
from uuid import NAMESPACE_URL, uuid5

QUALITY_LABELS = ("OK", "MISSING", "BROKEN", "WRONG_MODEL", "UNKNOWN")
LIFECYCLE_STATES = ("OBSERVING", "EVIDENCE_READY", "DECISION_PENDING", "DECISION_COMMITTED",
                    "HANDOFF_PENDING", "ACKED", "EXPIRED")


class DiagnosticCrossing:
    """One directed, hysteretic crossing per session/generation/UID, never PICK.

    Explicit original-pixel horizontal line within Detection ROI. No default line.
    Sparse, tentative, clipped or ambiguous observations cannot emit valid crossings.
    """
    def __init__(self, *, y_px, direction, roi_bounds, hysteresis_px=8., max_gap_s=.35):
        if (direction not in (-1,1) or not isfinite(y_px)
                or not roi_bounds[1] < y_px < roi_bounds[3]
                or not isfinite(hysteresis_px) or hysteresis_px<=0
                or not isfinite(max_gap_s) or max_gap_s<=0):
            raise ValueError('Explicit diagnostic crossing configuration required')
        self.y,self.direction,self.margin,self.gap=y_px,direction,hysteresis_px,max_gap_s
        self.left,self.right=roi_bounds[0],roi_bounds[2]
        self._last,self._armed,self._emitted={},set(),set()

    def update(self, objects):
        events=[]
        for obj in objects:
            key=(obj['vision_session_id'],obj['tracking_generation'],obj['object_uid'])
            if key in self._emitted:
                continue
            capture=obj.get('capture_time') or {}
            point=obj.get('position',{}).get('pixel')
            if (not obj.get('observed') or obj.get('track_state')!='CONFIRMED' or point is None
                    or obj.get('detection_roi_status')!='PASS'
                    or 'POSSIBLE_IMAGE_CLIPPING' in obj.get('reasons',[])):
                continue
            t=capture.get('seconds');clock=(capture.get('source'),capture.get('clock_id'))
            if (type(t) not in (int,float) or not isfinite(t) or
                    clock[0] not in ('CAPTURE_TIME','SIMULATED_TIME') or not clock[1]):
                continue
            previous=self._last.get(key)
            if previous and (clock!=previous[1] or t<=previous[0] or t-previous[0]>self.gap):
                self._armed.discard(key)
                if t<=previous[0] or clock!=previous[1]:
                    continue
            self._last[key]=(t,clock)
            signed=(point[1]-self.y)*self.direction
            if not self.left<=point[0]<=self.right:
                self._armed.discard(key);continue
            if signed<=-self.margin:
                self._armed.add(key)
            elif signed>=self.margin and key in self._armed:
                self._emitted.add(key);self._armed.discard(key)
                events.append(dict(event_type='DIAGNOSTIC_CROSSING',event_id='/'.join(key)+'/crossing',
                    vision_session_id=key[0],tracking_generation=key[1],object_uid=key[2],
                    capture_time=deepcopy(capture),line_y_px=self.y,direction=self.direction,
                    timing_semantics='FIRST_CONFIRMED_OBSERVATION_BEYOND_HYSTERESIS_NOT_INTERPOLATED',
                    source=clock[0],configuration_status='PROPOSED_OPERATOR_REVIEW',
                    diagnostic_only=True,quality_status='NOT_EVALUATED',machine_ready=False,
                    pick_target=None,plc_handoff_valid=False))
        return events


def candidate_review(label):
    """Review vocabulary, NOT a class-to-quality rule or a way to commit a decision."""
    if label not in QUALITY_LABELS:
        raise ValueError("Unknown proposed quality label")
    return dict(proposed_label=label, quality_candidate="UNKNOWN", quality_final=None,
                quality_status="UNKNOWN", confidence=None, decision_status="BLOCKED",
                result_code=None, reason="RECIPE_SLOT_MAPPING_AND_TEMPORAL_POLICY_NOT_APPROVED")


class ObjectLedger:
    def __init__(self, vision_session_id, tracking_generation, model_id, calibration_id):
        if not all(isinstance(s, str) and s.strip() for s in
                   (vision_session_id, tracking_generation, model_id, calibration_id)):
            raise ValueError("Session/generation/model/calibration identity required")
        self.session, self.generation = vision_session_id, tracking_generation
        self.model_id, self.calibration_id = model_id, calibration_id
        self._objects, self._last, self._clock = {}, None, None
        self.sequence, self.closed = 0, False

    def _event(self, obj, capture, reason):
        self.sequence += 1
        event = deepcopy(obj)
        event.update(schema_version="vision-object-contract/v1", event_sequence_id=self.sequence,
                     sequence_id=self.sequence, event_reason=reason,
                     event_id=f"{self.session}/{self.generation}/{self.sequence}",
                     capture_time=deepcopy(capture), decision_time=None,
                     recorded_at_utc=datetime.now(timezone.utc).isoformat(),
                     encoder_at_capture=None, encoder_status="NOT_AVAILABLE",
                     model_id=self.model_id, calibration_id=self.calibration_id,
                     calibration_valid=False, machine_ready=False,
                     quality_candidate="UNKNOWN", quality_final=None, quality_status="UNKNOWN",
                     confidence=None, result_code=None, decision_status="BLOCKED",
                     expiry=dict(deadline=None, clock_id=None, status="TBD_NOT_APPROVED"),
                     ack_status="NOT_SENT", transport_status="DISABLED_OFFLINE", handoff_valid=False,
                     diagnostic_only=True, machine_pick_roi_status="NOT_CONFIGURED",
                     data_validity=dict(observation="CURRENT" if obj["observed"] else "NOT_CURRENT",
                                        quality="UNVERIFIED", calibration="PROVISIONAL",
                                        encoder="MISSING", clock_sync="UNKNOWN", deadline="UNKNOWN"))
        return event

    def update(self, snapshot):
        if self.closed:
            raise ValueError("Ledger closed; create a new generation")
        if (snapshot.get("vision_session_id") != self.session
                or snapshot.get("tracking_generation") != self.generation
                or snapshot.get("calibration_id") != self.calibration_id
                or snapshot.get("model_info", {}).get("sha256") != self.model_id):
            raise ValueError("Object contract identity mismatch")
        timestamp, frame = snapshot.get("timestamp_s"), snapshot.get("frame_id")
        clock = (snapshot.get("time_source"), snapshot.get("clock_id"))
        if (type(timestamp) not in (int, float) or not isfinite(timestamp) or timestamp < 0
                or not isinstance(frame, str) or not frame
                or clock[0] not in ("CAPTURE_TIME", "SIMULATED_TIME")
                or not isinstance(clock[1], str) or not clock[1].strip()
                or (self._clock is not None and self._clock != clock)):
            raise ValueError("Missing/invalid capture timestamp or changed clock")
        fingerprint = sha256(json.dumps(snapshot, sort_keys=True, allow_nan=False).encode()).hexdigest()
        if self._last and frame == self._last[0] and fingerprint == self._last[2]:
            return dict(events=[], objects=[], ingest_status="DUPLICATE_IGNORED")
        if self._last and (timestamp <= self._last[1] or frame == self._last[0]):
            raise ValueError("Stale/nonmonotonic or conflicting duplicate event; no state changed")
        capture = dict(seconds=timestamp, clock_id=clock[1], source=clock[0], frame_id=frame,
                       is_utc=False, host_acquisition_age_ms=snapshot.get("host_acquisition_age_ms"),
                       raw_camera_ticks=snapshot.get("acquisition", {}).get("raw_camera_ticks"),
                       freshness="UNKNOWN_NO_APPROVED_TTL")
        events = []
        decisions = {d["track_id"]: d["detection"] for d in snapshot["detections"] if d["track_id"]}
        for track in snapshot["active_tracks"]:
            tid = track["track_id"]
            if tid not in self._objects:
                identity = json.dumps([self.session, self.generation, tid])
                self._objects[tid] = dict(object_uid=str(uuid5(NAMESPACE_URL, identity)),
                    vision_session_id=self.session, tracking_generation=self.generation, track_id=tid,
                    setup_id=snapshot["setup_id"], source=snapshot.get("source", clock[0]),
                    detection_roi_revision=snapshot.get("detection_roi", {}).get("revision"),
                    product_id=None, state="OBSERVING", observed=False,
                    evidence=dict(observed_frames=0, first_capture_s=timestamp, last_capture_s=None,
                                  parent_classes=[], confidence_min=None, confidence_max=None,
                                  latest_counts=None, counts_min={}, counts_max={}, latest_pockets=[],
                                  unique_pocket_positions=None, expected_pockets=None, recipe_id=None,
                                  slots_complete=False, evidence_ready=False))
            obj = self._objects[tid]
            evidence = obj["evidence"]
            observed = track["state"] != "LOST" and tid in decisions
            obj["observed"] = observed
            obj["track_state"] = track["state"]
            reasons = ["RECIPE_NOT_APPROVED", "POCKET_SLOTS_NOT_REGISTERED", "CLASS_MAPPING_NOT_APPROVED",
                       "TEMPORAL_POLICY_NOT_APPROVED", "ENCODER_NOT_AVAILABLE", "DEADLINE_NOT_APPROVED"]
            if observed:
                detection = decisions[tid]
                evidence["observed_frames"] += 1
                evidence["last_capture_s"] = timestamp
                evidence["latest_counts"] = deepcopy(track.get("pocket_counts"))
                evidence["latest_pockets"] = deepcopy(track.get("pockets", []))
                name, conf = detection["class_name"], detection["confidence"]
                names = {e['class_name'] for e in detection.get('parent_detection_evidence',[])} | {name}
                evidence["parent_classes"] = sorted(set(evidence["parent_classes"]) | names)
                evidence["confidence_min"] = min(conf, evidence["confidence_min"] if evidence["confidence_min"] is not None else conf)
                evidence["confidence_max"] = max(conf, evidence["confidence_max"] if evidence["confidence_max"] is not None else conf)
                for name, count in (evidence["latest_counts"] or {}).items():
                    evidence["counts_min"][name] = min(count, evidence["counts_min"].get(name, count))
                    evidence["counts_max"][name] = max(count, evidence["counts_max"].get(name, count))
            else:
                evidence["latest_counts"], evidence["latest_pockets"] = None, []
                reasons.append("DETECTION_LOST")
            if len(evidence["parent_classes"]) > 1:
                reasons.append("PARENT_CLASS_CONFLICT")
            if track["roi_decision"] != "PASS":
                reasons.append("CALIBRATION_ROI_NOT_PASS")
            if observed and decisions[tid].get("image_clipping_status") != "NO_BBOX_EDGE_CONTACT":
                reasons.append("POSSIBLE_IMAGE_CLIPPING")
            if observed and decisions[tid].get("bbox_inside_detection_roi") is False:
                reasons.append("PARTIAL_DETECTION_ROI_VISIBILITY")
            obj.update(state="OBSERVING" if observed and evidence["observed_frames"] == 1 else "DECISION_PENDING",
                       reasons=reasons, detection_roi_status=track.get("detection_roi_status", "NOT_CONFIGURED"),
                       calibration_roi_status=track["roi_decision"],
                       position=dict(pixel=track["center_px"] if observed else None,
                                     board_mm=track["board_projection_mm"] if observed else None,
                                     coordinate_frame="BOARD", units="mm", semantics="BBOX_CENTER_NOT_PICK_TCP",
                                     validity="PROVISIONAL" if observed and track["board_projection_mm"] is not None else "UNAVAILABLE",
                                     board_position_valid=False, machine_mm=None, pick_position=None))
            events.append(self._event(obj, capture, "OBSERVATION" if observed else "LOST"))
        for track in snapshot["expired_tracks"]:
            obj = self._objects.pop(track["track_id"], None)
            if obj:
                events.append(self._expire(obj, capture, "TRACK_EXPIRED"))
        self._last, self._clock = (frame, timestamp, fingerprint), clock
        return dict(events=events, objects=[e for e in events if e["state"] != "EXPIRED"], ingest_status="ACCEPTED")

    def _expire(self, obj, capture, reason):
        obj.update(state="EXPIRED", track_state="EXPIRED", observed=False, reasons=obj["reasons"]+[reason],
                   detection_roi_status="NOT_OBSERVED", calibration_roi_status="NOT_EVALUATED")
        obj["evidence"].update(latest_counts=None, latest_pockets=[])
        obj["position"].update(pixel=None, board_mm=None, validity="UNAVAILABLE")
        return self._event(obj, capture, reason)

    def close(self, reason):
        """End-of-replay/Stop/error invalidates pending objects; old history stays immutable."""
        events = [self._expire(obj, None, reason) for obj in self._objects.values()]
        self._objects.clear()
        self.closed = True
        return events
