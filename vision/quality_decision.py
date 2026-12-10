"""Recipe-bound, offline quality decisions over normalized Vision observations.

The detector labels are evidence, not decisions.  A missing detection never means
an empty pocket.  Production use requires an explicitly approved recipe with
registered pocket slots and temporal/confidence policy.
"""
from copy import deepcopy
from datetime import datetime, timezone
import json
from math import hypot, isfinite
import numpy as np
from uuid import NAMESPACE_URL, uuid5


QUALITY_CODES = {'UNKNOWN': 0, 'OK': 1, 'MISSING': 2, 'BROKEN': 3, 'WRONG_MODEL': 4}
PARENT_CLASSES = {'blister_full', 'blister_partial'}
POCKET_CLASSES = {'pocket_empty', 'pocket_ok', 'pocket_wrong'}
RESULT_VERSION = 'vision-quality-result/v1'
GATE_VERSION = 'inspection-decision-gate/v1'


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be non-empty text')
    return value


class QualityRecipe:
    """Validated decision policy. Construct only from an operator-approved recipe."""
    def __init__(self, value, *, allow_unapproved=False):
        value = deepcopy(value)
        if value.get('schema_version') != 'vision-quality-recipe/v1':
            raise ValueError('Unsupported quality recipe schema')
        self.recipe_id = _text(value.get('recipe_id'), 'recipe_id')
        self.revision = _text(value.get('revision'), 'revision')
        self.approval_status = value.get('approval_status')
        if self.approval_status != 'APPROVED' and not allow_unapproved:
            raise ValueError('Quality recipe is not approved')
        if self.approval_status not in ('APPROVED', 'PROPOSED'):
            raise ValueError('Unknown quality recipe approval status')
        if value.get('model_profile') != 'V1_BLISTER_POCKET':
            raise ValueError('Recipe requires the verified five-class model profile')
        slots = value.get('pocket_slots')
        if not isinstance(slots, list) or not slots:
            raise ValueError('Registered pocket_slots required')
        self.slots = []
        names = set()
        for slot in slots:
            name = _text(slot.get('slot_id'), 'slot_id')
            center = slot.get('center_normalized')
            if (name in names or not isinstance(center, list) or len(center) != 2
                    or any(type(x) not in (int, float) or isinstance(x, bool) or not isfinite(x)
                           or not 0 <= x <= 1 for x in center)):
                raise ValueError('Unique slots with finite normalized centers required')
            names.add(name); self.slots.append((name, tuple(float(x) for x in center)))
        if value.get('expected_pocket_count') != len(self.slots):
            raise ValueError('expected_pocket_count must equal registered slot count')
        policy = value.get('decision_policy') or {}
        self.min_frames = policy.get('min_consistent_frames')
        self.min_confidence = policy.get('min_detection_confidence')
        self.slot_tolerance = policy.get('slot_match_tolerance_normalized')
        if type(self.min_frames) is not int or self.min_frames < 2:
            raise ValueError('At least two consistent frames required')
        for name, number in (('min_detection_confidence', self.min_confidence),
                             ('slot_match_tolerance_normalized', self.slot_tolerance)):
            if (type(number) not in (int, float) or isinstance(number, bool)
                    or not isfinite(number) or not 0 < number <= 1):
                raise ValueError(f'Invalid {name}')
        registration = value.get('slot_registration') or {
            'policy': 'FIXED_PARENT_NORMALIZED'
        }
        self.slot_registration = registration.get('policy')
        if self.slot_registration not in ('FIXED_PARENT_NORMALIZED',
                                           'PARENT_LOCAL_AFFINE_2X5'):
            raise ValueError('Unsupported slot registration policy')
        if self.slot_registration == 'PARENT_LOCAL_AFFINE_2X5':
            expected_names = {f'R{row}C{column}' for row in (1, 2)
                              for column in range(1, 6)}
            residual = registration.get('max_residual_normalized')
            if ({name for name, _ in self.slots} != expected_names
                    or len(self.slots) != 10
                    or registration.get('rows') != 2
                    or registration.get('columns') != 5
                    or registration.get('requires_exact_pocket_count') is not True
                    or type(residual) not in (int, float) or isinstance(residual, bool)
                    or not isfinite(residual) or not 0 < residual <= self.slot_tolerance):
                raise ValueError('Invalid constrained affine 2x5 slot registration')
            self.registration_residual = float(residual)
        else:
            self.registration_residual = self.slot_tolerance
        mapping = value.get('class_mapping')
        required = {'blister_full': 'EVIDENCE_ONLY', 'blister_partial': 'BROKEN',
                    'pocket_empty': 'MISSING', 'pocket_ok': 'OK'}
        if (not isinstance(mapping, dict)
                or any(mapping.get(name) != target for name, target in required.items())
                or mapping.get('pocket_wrong') not in ('EVIDENCE_ONLY', 'WRONG_MODEL')
                or set(mapping) != {*required, 'pocket_wrong'}):
            raise ValueError('Explicit five-class quality mapping does not match v1 contract')
        self.class_mapping = deepcopy(mapping)
        semantics = value.get('class_semantics') or {}
        self.pocket_wrong_semantics_approved = bool(
            self.approval_status == 'APPROVED'
            and mapping['pocket_wrong'] == 'WRONG_MODEL'
            and semantics.get('pocket_wrong') == 'WRONG_MODEL_OPERATOR_VALIDATED')
        if (self.approval_status == 'APPROVED' and mapping['pocket_wrong'] == 'WRONG_MODEL'
                and not self.pocket_wrong_semantics_approved):
            raise ValueError('Approved WRONG_MODEL mapping requires operator-validated class semantics')
        self.raw = value


def _identity(observation):
    values = tuple(observation.get(k) for k in
                   ('vision_session_id', 'tracking_generation', 'object_uid'))
    if any(not isinstance(v, str) or not v for v in values):
        raise ValueError('Session/generation/object UID required')
    return values


def _normalized_pocket(parent_bbox, pocket_bbox):
    if (not isinstance(parent_bbox, list) or len(parent_bbox) != 4
            or not isinstance(pocket_bbox, list) or len(pocket_bbox) != 4):
        raise ValueError('Parent and pocket bbox required')
    x1, y1, x2, y2 = parent_bbox
    if not x1 < x2 or not y1 < y2:
        raise ValueError('Invalid parent bbox')
    cx, cy = (pocket_bbox[0]+pocket_bbox[2])/2, (pocket_bbox[1]+pocket_bbox[3])/2
    return ((cx-x1)/(x2-x1), (cy-y1)/(y2-y1))


def _fixed_slot_registration(recipe, points):
    matches = {}
    diagnostics = dict(policy='FIXED_PARENT_NORMALIZED', assignments=[],
                       max_residual=None, rms_residual=None)
    for point, label, confidence in points:
        ranked = sorted((hypot(point[0]-center[0], point[1]-center[1]), name)
                        for name, center in recipe.slots)
        if not ranked or ranked[0][0] > recipe.slot_tolerance:
            return None, dict(diagnostics, reason='UNREGISTERED_SLOT_POSITION',
                              unmatched_point=list(point), nearest_distance=(ranked[0][0]
                              if ranked else None))
        distance, slot = ranked[0]
        if slot in matches:
            return None, dict(diagnostics, reason='DUPLICATE_SLOT', duplicate_slot=slot)
        matches[slot] = (label, confidence, distance)
        diagnostics['assignments'].append(dict(slot_id=slot, point=list(point),
            class_name=label, confidence=confidence, residual=distance))
    diagnostics['reason'] = 'PASS'
    if diagnostics['assignments']:
        residuals = [x['residual'] for x in diagnostics['assignments']]
        diagnostics['max_residual'] = max(residuals)
        diagnostics['rms_residual'] = (sum(x*x for x in residuals)/len(residuals))**.5
    return matches, diagnostics


def _affine_2x5_slot_registration(recipe, points):
    diagnostics = dict(policy='PARENT_LOCAL_AFFINE_2X5', assignments=[],
                       max_residual=None, rms_residual=None)
    if len(points) != 10:
        reason = ('INCOMPLETE_SLOT_VISIBILITY' if len(points) < 10
                  else 'EXTRA_OR_DUPLICATE_POCKET_DETECTIONS')
        return None, dict(diagnostics, reason=reason, detected_pockets=len(points),
                          expected_pockets=10)
    order_y = sorted(range(10), key=lambda index: points[index][0][1])
    upper, lower = order_y[:5], order_y[5:]
    row_gap = min(points[index][0][1] for index in lower) - max(
        points[index][0][1] for index in upper)
    if row_gap <= 0:
        return None, dict(diagnostics, reason='TWO_ROWS_NOT_SEPARABLE', row_gap=row_gap)
    observed_order = (sorted(upper, key=lambda index: points[index][0][0])
                      + sorted(lower, key=lambda index: points[index][0][0]))
    slots = []
    by_name = dict(recipe.slots)
    for row in (1, 2):
        for column in range(1, 6):
            name = f'R{row}C{column}'
            slots.append((name, by_name[name]))
    design = np.array([[center[0], center[1], 1.] for _, center in slots], dtype=float)
    observed = np.array([points[index][0] for index in observed_order], dtype=float)
    transform, _, rank, _ = np.linalg.lstsq(design, observed, rcond=None)
    if rank != 3:
        return None, dict(diagnostics, reason='SINGULAR_AFFINE_REGISTRATION')
    predicted = design @ transform
    residuals = np.sqrt(np.sum((predicted-observed)**2, axis=1))
    determinant = float(np.linalg.det(transform[:2, :].T))
    maximum, rms = float(np.max(residuals)), float(np.sqrt(np.mean(residuals**2)))
    diagnostics.update(row_gap=float(row_gap), determinant=determinant,
        transform=transform.tolist(), max_residual=maximum, rms_residual=rms)
    if determinant <= 0:
        return None, dict(diagnostics, reason='AFFINE_ORIENTATION_FLIPPED')
    if maximum > recipe.registration_residual:
        return None, dict(diagnostics, reason='AFFINE_RESIDUAL_TOO_HIGH')
    matches = {}
    for position, ((slot, _), point_index) in enumerate(zip(slots, observed_order)):
        point, label, confidence = points[point_index]
        residual = float(residuals[position])
        matches[slot] = (label, confidence, residual)
        diagnostics['assignments'].append(dict(slot_id=slot, point=list(point),
            class_name=label, confidence=confidence, residual=residual))
    diagnostics['reason'] = 'PASS'
    return matches, diagnostics


def _register_slots(recipe, points):
    if recipe.slot_registration == 'PARENT_LOCAL_AFFINE_2X5':
        return _affine_2x5_slot_registration(recipe, points)
    return _fixed_slot_registration(recipe, points)


class QualityDecisionEngine:
    """Accumulate temporal evidence and emit at most one final result per UID."""
    def __init__(self, recipe=None, *, diagnostic_only=False):
        self.recipe = recipe if isinstance(recipe, QualityRecipe) else (
            QualityRecipe(recipe) if recipe is not None else None)
        if self.recipe is not None and self.recipe.approval_status != 'APPROVED' and not diagnostic_only:
            raise ValueError('Unapproved recipe requires explicit diagnostic_only mode')
        self.diagnostic_only = bool(diagnostic_only)
        self._objects, self._final = {}, {}

    def consume(self, observation, *, frame_audit=None):
        key = _identity(observation)
        if key in self._final:
            return {'status': 'FINAL_ALREADY_COMMITTED', 'quality_result': deepcopy(self._final[key])}
        parent = observation.get('parent_class')
        if parent not in PARENT_CLASSES:
            raise ValueError('Unknown parent class')
        capture = observation.get('capture_time') or {}
        if not isinstance(capture.get('frame_id'), str) or not capture['frame_id']:
            raise ValueError('Capture frame identity required')
        state = self._objects.setdefault(key, dict(observations=0, accepted_frames=0,
            rejected_frames=0, parent_counts={name: 0 for name in PARENT_CLASSES},
            parent_confidence_min={name: None for name in PARENT_CLASSES},
            raw_parent_counts={name: 0 for name in PARENT_CLASSES},
            raw_parent_confidence_min=None, raw_parent_confidence_max=None,
            raw_pocket_counts={name: 0 for name in POCKET_CLASSES},
            raw_pocket_confidence_min=None, raw_pocket_confidence_max=None,
            raw_pocket_confidence_missing=0,
            ambiguous_or_unlinked_frames=0,
            slot_counts={}, slot_evidence={}, accepted_frame_evidence=[], rejected_frame_reasons={},
            registration_diagnostics=[], geometry_complete_frames=0,
            conflicts=[], first_capture=deepcopy(capture), last_capture=None,
            representative_frame=None, source=observation.get('metadata', {}).get('source'),
            model_sha256=None, calibration_revision=None, timing_counts={}))
        state['observations'] += 1
        state['last_capture'] = deepcopy(capture)
        timing = (observation.get('timing') or {}).get('status', 'TIMING_UNKNOWN')
        state['timing_counts'][timing] = state['timing_counts'].get(timing, 0)+1
        parent_conf = observation.get('parent_confidence')
        if (type(parent_conf) not in (int, float) or isinstance(parent_conf, bool)
                or not isfinite(parent_conf) or not 0 <= parent_conf <= 1):
            raise ValueError('Invalid parent confidence')
        state['raw_parent_counts'][parent] += 1
        state['raw_parent_confidence_min'] = min(parent_conf,
            state['raw_parent_confidence_min'] if state['raw_parent_confidence_min'] is not None else parent_conf)
        state['raw_parent_confidence_max'] = max(parent_conf,
            state['raw_parent_confidence_max'] if state['raw_parent_confidence_max'] is not None else parent_conf)
        for pocket in observation.get('pocket_evidence') or []:
            label, confidence = pocket.get('class_name'), pocket.get('confidence')
            if label not in POCKET_CLASSES:
                raise ValueError('Invalid raw pocket class')
            state['raw_pocket_counts'][label] += 1
            if (type(confidence) not in (int, float) or isinstance(confidence, bool)
                    or not isfinite(confidence) or not 0 <= confidence <= 1):
                state['raw_pocket_confidence_missing'] += 1
            else:
                state['raw_pocket_confidence_min'] = min(confidence,
                    state['raw_pocket_confidence_min'] if state['raw_pocket_confidence_min'] is not None else confidence)
                state['raw_pocket_confidence_max'] = max(confidence,
                    state['raw_pocket_confidence_max'] if state['raw_pocket_confidence_max'] is not None else confidence)
        audit = frame_audit or {}
        model_sha = (audit.get('model_info') or {}).get('sha256')
        calibration = observation.get('calibration_revision')
        if state['model_sha256'] is not None and model_sha != state['model_sha256']:
            raise ValueError('Model provenance changed within Object UID')
        if state['calibration_revision'] is not None and calibration != state['calibration_revision']:
            raise ValueError('Calibration provenance changed within Object UID')
        state['model_sha256'] = model_sha
        state['calibration_revision'] = calibration
        ambiguous = bool(audit.get('unresolved_blisters') or audit.get('unlinked_pockets', 0)
                         or (audit.get('pocket_ownership_counts') or {}).get('AMBIGUOUS', 0))
        state['ambiguous_or_unlinked_frames'] += int(ambiguous)
        def reject(status, reason):
            state['rejected_frames'] += 1
            state['rejected_frame_reasons'][reason] = state['rejected_frame_reasons'].get(reason, 0)+1
            return {'status': status, 'quality_result': None}
        if self.recipe is None:
            return reject('BLOCKED_NO_APPROVED_RECIPE', 'NO_APPROVED_RECIPE')
        if ambiguous:
            state['conflicts'].append(dict(frame_id=capture['frame_id'], reason='AMBIGUOUS_OR_UNLINKED_EVIDENCE'))
            return reject('FRAME_REJECTED_AMBIGUOUS', 'AMBIGUOUS_OR_UNLINKED_EVIDENCE')
        # CAL ROI is only a BOARD-projection guard. Quality uses parent-relative
        # slots and explicit visibility evidence from the independent Detection ROI.
        if (observation.get('detection_roi_status') != 'PASS'
                or observation.get('bbox_inside_detection_roi') is not True
                or observation.get('image_clipping_status') != 'NO_BBOX_EDGE_CONTACT'):
            return reject('FRAME_REJECTED_PARTIAL_VISIBILITY',
                          'PARENT_NOT_FULLY_VISIBLE_IN_DETECTION_ROI')
        if parent_conf < self.recipe.min_confidence:
            return reject('FRAME_REJECTED_LOW_PARENT_CONFIDENCE', 'LOW_PARENT_CONFIDENCE')
        # A physically partial parent is its own temporal defect evidence.  It
        # must not be forced through the intact product's complete 10-slot gate.
        # Pocket evidence is still audited below, but incomplete slots do not
        # erase a stable, fully-visible partial-parent observation.
        partial_parent_evidence = parent == 'blister_partial'
        if partial_parent_evidence:
            state['parent_counts'][parent] += 1
            state['parent_confidence_min'][parent] = min(parent_conf,
                state['parent_confidence_min'][parent]
                if state['parent_confidence_min'][parent] is not None else parent_conf)
        points = []
        for pocket in observation.get('pocket_evidence') or []:
            if (pocket.get('ownership_status') != 'ASSIGNED'
                    or pocket.get('parent_track_id') != observation.get('track_id')):
                return reject('FRAME_REJECTED_PARENT_POCKET_MISMATCH', 'PARENT_POCKET_MISMATCH')
            label, confidence = pocket.get('class_name'), pocket.get('confidence')
            if label not in POCKET_CLASSES or type(confidence) not in (int, float) or isinstance(confidence, bool):
                return reject('FRAME_REJECTED_INVALID_POCKET', 'INVALID_POCKET_EVIDENCE')
            point = _normalized_pocket(observation['bbox_xyxy'], pocket.get('bbox_xyxy_px'))
            points.append((point, label, float(confidence)))
        matches, registration = _register_slots(self.recipe, points)
        registration.update(frame_id=capture['frame_id'])
        state['registration_diagnostics'].append(registration)
        if matches is None:
            registration_reason = registration['reason']
            if registration_reason == 'INCOMPLETE_SLOT_VISIBILITY':
                return reject('FRAME_REJECTED_INCOMPLETE_SLOT_VISIBILITY', registration_reason)
            if registration_reason in ('EXTRA_OR_DUPLICATE_POCKET_DETECTIONS', 'DUPLICATE_SLOT'):
                return reject('FRAME_REJECTED_DUPLICATE_SLOT', registration_reason)
            return reject('FRAME_REJECTED_UNREGISTERED_POSITION', registration_reason)
        # Incomplete visibility is not MISSING. Explicit pocket_empty evidence is MISSING.
        if set(matches) != {name for name, _ in self.recipe.slots}:
            return reject('FRAME_REJECTED_INCOMPLETE_SLOT_VISIBILITY', 'INCOMPLETE_SLOT_VISIBILITY')
        state['geometry_complete_frames'] += 1
        if any(confidence < self.recipe.min_confidence
               for _, confidence, _ in matches.values()):
            return reject('FRAME_REJECTED_LOW_POCKET_CONFIDENCE', 'LOW_POCKET_CONFIDENCE')
        state['accepted_frames'] += 1
        if not partial_parent_evidence:
            state['parent_counts'][parent] += 1
            state['parent_confidence_min'][parent] = min(parent_conf,
                state['parent_confidence_min'][parent]
                if state['parent_confidence_min'][parent] is not None else parent_conf)
        for slot, (label, confidence, residual) in matches.items():
            counts = state['slot_counts'].setdefault(slot, {})
            row = counts.setdefault(label, {'frames': 0, 'confidence_min': confidence,
                                             'confidence_sum': 0.0})
            row['frames'] += 1
            row['confidence_min'] = min(row['confidence_min'], confidence)
            row['confidence_sum'] += confidence
            state['slot_evidence'].setdefault(slot, []).append(dict(
                frame_id=capture['frame_id'], capture_time=deepcopy(capture),
                class_name=label, confidence=confidence,
                registration_residual=residual))
        frame_confidence = min([parent_conf]+[confidence for _, confidence, _ in matches.values()])
        frame_evidence = dict(frame_id=capture['frame_id'], capture_time=deepcopy(capture),
            parent_class=parent, parent_confidence=parent_conf,
            slot_classes={slot: label for slot, (label, _, _) in matches.items()},
            slot_registration=deepcopy(registration),
            confidence_floor=frame_confidence,
            image_provenance=dict(status='FRAME_IMAGE_NOT_PERSISTED', frame_id=capture['frame_id'],
                camera_block_id=observation.get('camera_block_id'),
                raw_camera_ticks=capture.get('raw_camera_ticks')))
        state['accepted_frame_evidence'].append(frame_evidence)
        if (state['representative_frame'] is None
                or frame_confidence > state['representative_frame']['confidence_floor']):
            state['representative_frame'] = deepcopy(frame_evidence)
        return {'status': 'EVIDENCE_ACCEPTED', 'quality_result': None}

    def finalize(self, identity, *, decision_timestamp=None, finalization_context=None):
        key = tuple(identity)
        if key in self._final:
            if finalization_context is not None:
                requested = json.dumps(finalization_context, sort_keys=True, separators=(',', ':'), allow_nan=False)
                committed = json.dumps(self._final[key]['finalization']['context'], sort_keys=True,
                                       separators=(',', ':'), allow_nan=False)
                if requested != committed:
                    raise ValueError('QualityResult already finalized with different context')
            return deepcopy(self._final[key])
        state = self._objects.get(key)
        if state is None:
            raise ValueError('Unknown Object UID identity')
        label, reason, confidence = 'UNKNOWN', 'RECIPE_NOT_APPROVED', None
        if self.recipe is not None:
            support = []
            slot_conflict = False
            if state['parent_counts']['blister_partial'] >= self.recipe.min_frames:
                support.append(('BROKEN', state['parent_counts']['blister_partial'],
                                state['parent_confidence_min']['blister_partial']))
            slot_labels = {}
            for slot, counts in state['slot_counts'].items():
                stable = [(name, row) for name, row in counts.items()
                          if row['frames'] >= self.recipe.min_frames]
                if len(stable) == 1:
                    slot_labels[slot] = stable[0]
                elif len(stable) > 1:
                    slot_conflict = True
                    state['conflicts'].append(dict(slot_id=slot, reason='CONFLICTING_STABLE_CLASSES'))
            if len(slot_labels) == len(self.recipe.slots):
                labels = {name for name, _ in slot_labels.values()}
                if 'pocket_wrong' in labels and self.recipe.pocket_wrong_semantics_approved:
                    support.append(('WRONG_MODEL', sum(r['frames'] for n, r in slot_labels.values()
                                                       if n == 'pocket_wrong'),
                                    min(r['confidence_min'] for n, r in slot_labels.values()
                                        if n == 'pocket_wrong')))
                if 'pocket_empty' in labels:
                    support.append(('MISSING', sum(r['frames'] for n, r in slot_labels.values()
                                                  if n == 'pocket_empty'),
                                    min(r['confidence_min'] for n, r in slot_labels.values()
                                        if n == 'pocket_empty')))
                if labels == {'pocket_ok'} and not support:
                    support.append(('OK', sum(r['frames'] for _, r in slot_labels.values()),
                                    min(r['confidence_min'] for _, r in slot_labels.values())))
            kinds = {x[0] for x in support}
            if len(kinds) == 1:
                label = support[0][0]
                values = [x[2] for x in support if x[2] is not None]
                confidence = min(values) if values else None
                reason = 'APPROVED_RECIPE_TEMPORAL_EVIDENCE_SATISFIED'
            elif len(kinds) > 1:
                reason = 'CONFLICTING_QUALITY_EVIDENCE'
            elif slot_conflict:
                reason = 'CONFLICTING_QUALITY_EVIDENCE'
            elif ('pocket_wrong' in {name for name, _ in slot_labels.values()}
                  and not self.recipe.pocket_wrong_semantics_approved):
                reason = 'POCKET_WRONG_SEMANTICS_NOT_APPROVED'
            elif state['accepted_frames'] < self.recipe.min_frames:
                reason = 'INSUFFICIENT_COMPLETE_VISIBLE_FRAMES'
            else:
                reason = 'NO_STABLE_SLOT_DECISION'
        evaluated_label, evaluated_reason, evaluated_confidence = label, reason, confidence
        blocked_draft = bool(self.recipe is not None and self.recipe.approval_status != 'APPROVED')
        if blocked_draft:
            if evaluated_label != 'UNKNOWN':
                evaluated_reason = 'DRAFT_RECIPE_TEMPORAL_EVIDENCE_SATISFIED'
            label, reason, confidence = 'UNKNOWN', 'RECIPE_NOT_APPROVED_DIAGNOSTIC_ONLY', None
        context = deepcopy(finalization_context or dict(
            trigger='SESSION_ENDED_UNDECIDED', gate_id=None, candidate_id=None,
            position_anchor=None))
        trigger = context.get('trigger')
        if trigger not in ('DECISION_GATE_CROSSED', 'EXPIRED_UNDECIDED',
                           'SESSION_ENDED_UNDECIDED', 'OFFLINE_SIMULATOR'):
            raise ValueError('Explicit final inspection trigger required')
        final_key = str(uuid5(NAMESPACE_URL, json.dumps([
            RESULT_VERSION, *key, self.recipe.recipe_id if self.recipe else None,
            self.recipe.revision if self.recipe else None, context.get('gate_id')
        ], separators=(',', ':'))))
        slot_summary = {}
        for slot, counts in state['slot_counts'].items():
            slot_summary[slot] = {name: dict(frames=row['frames'],
                confidence_min=row['confidence_min'],
                confidence_average=row['confidence_sum']/row['frames'])
                for name, row in counts.items()}
        result = dict(schema_version=RESULT_VERSION, object_uid=key[2],
            vision_session_id=key[0], tracking_generation=key[1], class_code=QUALITY_CODES[label],
            quality_label=label, quality_valid=label != 'UNKNOWN' and not self.diagnostic_only, confidence=confidence,
            evidence=deepcopy(state), recipe_revision=self.recipe.revision if self.recipe else None,
            recipe_id=self.recipe.recipe_id if self.recipe else None,
            recipe_approval_status=self.recipe.approval_status if self.recipe else None,
            diagnostic=dict(enabled=self.diagnostic_only, proposed_label=evaluated_label,
                proposed_class_code=QUALITY_CODES[evaluated_label], confidence=evaluated_confidence,
                evidence_satisfied=evaluated_label != 'UNKNOWN', reason=evaluated_reason,
                production_release_allowed=False) if self.diagnostic_only else None,
            decision_timestamp=deepcopy(decision_timestamp or state['last_capture']),
            recorded_at_utc=datetime.now(timezone.utc).isoformat(), rejection_reason=None if label != 'UNKNOWN' else reason,
            evidence_frame_range=dict(first=deepcopy(state['first_capture']),
                                      last=deepcopy(state['last_capture'])),
            representative_frame=deepcopy(state['representative_frame']),
            position_anchor=deepcopy(context.get('position_anchor')),
            parent_class_summary=deepcopy(state['raw_parent_counts']),
            expected_slots=[name for name, _ in self.recipe.slots] if self.recipe else [],
            per_slot_summary=slot_summary,
            finalization=dict(identity=final_key, dedup_key=final_key,
                terminal_state='FINAL_DIAGNOSTIC' if self.diagnostic_only else 'FINAL',
                trigger=trigger, gate_id=context.get('gate_id'),
                candidate_id=context.get('candidate_id'), context=context),
            uncertainty=dict(status='UNKNOWN' if label == 'UNKNOWN' else 'BOUNDED_BY_RECIPE_POLICY',
                             confidence=confidence, ground_truth_validated=False),
            final=True, immutable=True, source=state['source'], eligible_for_motion=False,
            motion_gate_reasons=['MACHINE_TCP_NOT_ACCEPTED', 'ENCODER_SYNC_NOT_ACCEPTED',
                                 'SOURCE2_PROTOCOL_MIGRATION_NOT_APPROVED'])
        self._final[key] = result
        return deepcopy(result)

    def identities(self):
        return list(self._objects)


class InspectionDecisionGate:
    """Diagnostic pixel gate independent of Detection ROI and CAL ROI."""
    def __init__(self, config):
        value = deepcopy(config)
        if (value.get('schema_version') != GATE_VERSION
                or value.get('approval_status') not in ('PROPOSED', 'APPROVED')
                or value.get('axis') not in ('x', 'y') or value.get('direction') not in (-1, 1)
                or not isinstance(value.get('gate_id'), str) or not value['gate_id'].strip()):
            raise ValueError('Invalid inspection decision gate identity')
        for name in ('coordinate_px', 'hysteresis_px', 'max_gap_s'):
            number = value.get(name)
            if (type(number) not in (int, float) or isinstance(number, bool)
                    or not isfinite(number) or number <= 0):
                raise ValueError(f'Invalid inspection gate {name}')
        self.config = value
        self._last, self._armed, self._emitted = {}, set(), set()
        self._clock_ids, self._blocked = {}, {}

    def observe(self, observation):
        key = _identity(observation)
        if key in self._emitted:
            return None
        capture = observation.get('capture_time') or {}
        timestamp = capture.get('seconds')
        point = observation.get('center_px')
        timing = observation.get('timing') or {}
        if (type(timestamp) not in (int, float) or not isfinite(timestamp)
                or not isinstance(point, list) or len(point) != 2):
            raise ValueError('Gate requires capture time and pixel center')
        clock_id = capture.get('clock_id')
        if (capture.get('source') != 'CAPTURE_TIME'
                or not isinstance(clock_id, str) or not clock_id
                or type(capture.get('raw_camera_ticks')) is not int
                or capture['raw_camera_ticks'] <= 0
                or timing.get('status') != 'WITHIN_HOST_AGE_LIMIT'
                or timing.get('freshness_valid') is not True):
            self._blocked[key] = 'TIMING_NOT_TRUSTWORTHY'
            self._armed.discard(key)
            return None
        if (observation.get('detection_roi_status') != 'PASS'
                or observation.get('bbox_inside_detection_roi') is not True
                or observation.get('image_clipping_status') != 'NO_BBOX_EDGE_CONTACT'):
            self._blocked[key] = 'PARENT_NOT_FULLY_VISIBLE_AT_GATE'
            self._armed.discard(key)
            return None
        prior_clock = self._clock_ids.get(key)
        if prior_clock is not None and prior_clock != clock_id:
            self._blocked[key] = 'CAPTURE_CLOCK_CHANGED'
            self._armed.discard(key)
            return None
        self._clock_ids[key] = clock_id
        self._blocked.pop(key, None)
        prior = self._last.get(key)
        if prior and (timestamp <= prior[0] or timestamp-prior[0] > self.config['max_gap_s']):
            self._armed.discard(key)
        self._last[key] = (timestamp, deepcopy(capture))
        value = point[0 if self.config['axis'] == 'x' else 1]
        signed = (value-self.config['coordinate_px'])*self.config['direction']
        if signed <= -self.config['hysteresis_px']:
            self._armed.add(key)
            return None
        if signed >= self.config['hysteresis_px'] and key in self._armed:
            self._armed.remove(key); self._emitted.add(key)
            return dict(trigger='DECISION_GATE_CROSSED', gate_id=self.config['gate_id'],
                gate_schema_version=GATE_VERSION,
                gate_approval_status=self.config['approval_status'],
                decision_timestamp=deepcopy(capture),
                position_anchor=dict(frame_id=capture.get('frame_id'),
                    capture_time=deepcopy(capture), pixel_center=deepcopy(point),
                    semantics='TRACKED_PARENT_BBOX_CENTER_DIAGNOSTIC'))
        return None

    def emitted(self, identity):
        return tuple(identity) in self._emitted

    def blocked_reason(self, identity):
        return self._blocked.get(tuple(identity))
