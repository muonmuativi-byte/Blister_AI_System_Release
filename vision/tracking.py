"""Session-local visual association. No camera, model, PLC, or product lifecycle ownership."""
from copy import deepcopy
from dataclasses import asdict, dataclass
from math import dist, isfinite
from statistics import median
from vision.model_profiles import BLISTER_CLASSES


def bbox_iou(a, b):
    area = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    return area / ((a[2]-a[0])*(a[3]-a[1])+(b[2]-b[0])*(b[3]-b[1])-area)


@dataclass(frozen=True)
class TrackingConfig:
    # Diagnostic image-space parameters, NOT measured conveyor/machine limits.
    gate_px: float = 100.0
    ambiguity_px: float = 8.0
    max_size_ratio: float = 2.0
    expiry_s: float = 0.6
    confirm_hits: int = 2
    robust_velocity: bool = True
    recovery_grace_s: float = 0.0  # Optional bounded LOST retention, with stricter geometry.
    # Bboxes clipped by the same image edge can change size abruptly while the
    # physical parent is still continuous.  This grace is separate and remains
    # disabled unless the caller explicitly enables it.
    edge_recovery_grace_s: float = 0.0
    edge_recovery_gate_ratio: float = 0.6

    def __post_init__(self):
        if (not all(isfinite(x) and x > 0 for x in
                    (self.gate_px, self.ambiguity_px, self.max_size_ratio, self.expiry_s))
                or self.ambiguity_px >= self.gate_px or self.max_size_ratio < 1
                or type(self.confirm_hits) is not int or self.confirm_hits < 1
                or not isfinite(self.recovery_grace_s) or self.recovery_grace_s < 0
                or not isfinite(self.edge_recovery_grace_s) or self.edge_recovery_grace_s < 0
                or not isfinite(self.edge_recovery_gate_ratio)
                or not 0 < self.edge_recovery_gate_ratio <= 1):
            raise ValueError("Invalid tracking configuration")


class MultiObjectTracker:
    """Consumes P3 map_result detections; returns detached snapshots for any future view.

    Constant velocity is only an association hint in pixels, never encoder feedback.
    Ambiguous candidates are deferred, not forced into IDs. Full occlusion/crossing,
    expiry/re-entry and unobserved rapid motion cannot guarantee physical identity.
    """
    def __init__(self, *, session_id, setup_id, calibration_id, config=None):
        if not all(isinstance(s, str) and s.strip() for s in (session_id, setup_id, calibration_id)):
            raise ValueError("Session/setup/calibration identifiers required")
        self.session_id, self.setup_id, self.calibration_id = session_id, setup_id, calibration_id
        self.config = config or TrackingConfig()
        self._tracks, self._frames = {}, set()
        self._last_time, self._clock = None, None
        self._next_id, self._count = 1, 0

    def resolve_parents(self, observations, timestamp_s):
        """Temporal duplicate hypothesis only; preserve both class/bbox evidences.

        Never fuse a new pair without one confirmed, unambiguous existing track.
        Near-coincident physical objects remain an unresolved visual limitation.
        """
        from vision.model_profiles import ambiguous_parents, group_pockets
        value = deepcopy(observations)
        if value.get('profile') == 'V0_BLISTER':
            return value
        parents = value.get('parent_candidates')
        if parents is None:
            return value
        used, resolved, audit = set(), [], []
        for i, a in enumerate(parents):
            if i in used:
                continue
            peers = [j for j, b in enumerate(parents) if j != i and bbox_iou(a['bbox_xyxy_px'], b['bbox_xyxy_px']) >= .85]
            if len(peers) != 1 or peers[0] in used:
                resolved.append(a);continue
            j = peers[0];b = parents[j]
            labels = {a['class_name'], b['class_name']}
            close = bbox_iou(a['bbox_xyxy_px'], b['bbox_xyxy_px']) >= .90
            owners = []
            for tid, tr in self._tracks.items():
                dt = timestamp_s-tr['seen']
                if not 0 < dt <= self.config.expiry_s:
                    continue
                box = [x+tr['velocity'][k % 2]*dt for k, x in enumerate(tr['d']['bbox_xyxy_px'])]
                if min(bbox_iou(box, d['bbox_xyxy_px']) for d in (a,b)) >= .60:
                    owners.append(tid)
            # A third overlapping parent prevents temporal fusion as well.
            third = any(k not in (i,j) and bbox_iou(b['bbox_xyxy_px'], d['bbox_xyxy_px']) >= .5
                        for k,d in enumerate(parents))
            if (labels == {'blister_full','blister_partial'} and close and len(owners)==1
                    and self._tracks[owners[0]]['confirmed'] and not third):
                rep = deepcopy(max((a,b), key=lambda d:d['confidence']))
                rep['parent_detection_evidence'] = [deepcopy(a),deepcopy(b)]
                rep['parent_resolution'] = 'TEMPORAL_DUPLICATE_HYPOTHESIS'
                rep['parent_resolution_track_id'] = owners[0]
                resolved.append(rep);used.update((i,j))
                audit.append(dict(indices=[i,j],track_id=owners[0],reason='TEMPORAL_DUPLICATE_HYPOTHESIS'))
            else:
                resolved.append(a)
        pockets = group_pockets(resolved, deepcopy(value['pockets']))
        blocked = ambiguous_parents(resolved)
        indices = [i for i in range(len(resolved)) if i not in blocked]
        value.update(blisters=[resolved[i] for i in indices], parent_indices=indices,
                     unresolved_blisters=[dict(resolved[i],tracking_status='AMBIGUOUS_PARENT_OVERLAP') for i in sorted(blocked)],
                     pockets=pockets, parent_resolution_diagnostics=audit)
        return value

    def update(self, detections, *, frame_id, timestamp_s, time_source, clock_id,
               image_size_px, setup_id, calibration_id):
        # Validate everything before mutating state. Inference/mtime are not capture clocks.
        if (not isinstance(frame_id, str) or not frame_id or frame_id in self._frames
                or type(timestamp_s) not in (int, float) or not isfinite(timestamp_s)
                or timestamp_s < 0 or (self._last_time is not None and timestamp_s <= self._last_time)
                or time_source not in ("CAPTURE_TIME", "SIMULATED_TIME")
                or not isinstance(clock_id, str) or not clock_id.strip()
                or (self._clock is not None and self._clock != (time_source, clock_id))):
            raise ValueError("Invalid/duplicate frame or missing/nonmonotonic/incompatible timestamp")
        if (list(image_size_px) != [1280, 960] or setup_id != self.setup_id
                or calibration_id != self.calibration_id):
            raise ValueError("Frame setup/calibration/image size mismatch")
        ds = deepcopy(detections)
        for d in ds:
            b = d["bbox_xyxy_px"]
            if (len(b) != 4 or not all(isfinite(v) for v in b)
                    or not (0 <= b[0] < b[2] <= 1280 and 0 <= b[1] < b[3] <= 960)
                    or d["class_name"] not in BLISTER_CLASSES or not isfinite(d["confidence"])
                    or not 0 <= d["confidence"] <= 1
                    or dist(d["center_px"], [(b[0]+b[2])/2, (b[1]+b[3])/2]) > 1e-6
                    or not all(isfinite(v) for v in d["center_px"])
                    or d["roi_decision"] not in ("PASS", "REJECT")):
                raise ValueError("Invalid normalized detection")
            mm = d.get("board_projection_mm")
            if mm is not None and (len(mm) != 2 or not all(isfinite(v) for v in mm)):
                raise ValueError("Invalid BOARD projection")

        expired, diagnostics = [], []
        for tid, track in list(self._tracks.items()):
            edge_grace = (self.config.edge_recovery_grace_s
                          if self._edge_recovery_track_ok(track) else 0)
            retention = self.config.expiry_s + (max(self.config.recovery_grace_s, edge_grace)
                                                if track['confirmed'] else 0)
            if timestamp_s - track["seen"] > retention:
                expired.append(self._snapshot(track, "EXPIRED", None))
                diagnostics.append(dict(track_id=tid, reason="EXPIRED_UNOBSERVED",
                                        unobserved_s=timestamp_s-track["seen"], expiry_s=retention))
                del self._tracks[tid]

        # Nearly coincident detections are not reliable evidence for two identities.
        blocked = set()
        for i, a in enumerate(ds):
            for j in range(i):
                if dist(a["center_px"], ds[j]["center_px"]) < self.config.ambiguity_px:
                    blocked.update((i, j))
        costs, nearest, recovery_modes = {}, {}, {}
        for tid, tr in self._tracks.items():
            dt = timestamp_s - tr["seen"]
            pred = [p + v * dt for p, v in zip(tr["d"]["center_px"], tr["velocity"])]
            old = tr["d"]["bbox_xyxy_px"]
            for i, d in enumerate(ds):
                if d.get('parent_resolution_track_id',tid) != tid:
                    continue
                b = d["bbox_xyxy_px"]
                ratios = [(b[2]-b[0])/(old[2]-old[0]), (b[3]-b[1])/(old[3]-old[1])]
                distance = dist(pred, d["center_px"])
                predicted_box = [x+tr['velocity'][k % 2]*dt for k,x in enumerate(old)]
                size_ratio_valid = self._size_ratio_ok(old, b, ratios)
                if tid not in nearest or distance < nearest[tid]["predicted_distance_px"]:
                    nearest[tid] = dict(detection_index=i, predicted_distance_px=distance,
                                        size_ratios=ratios, predicted_iou=bbox_iou(predicted_box,b),
                                        prediction_dt_s=dt, velocity_px_s=list(tr['velocity']),
                                        gate_failures=(['DISTANCE'] if distance>self.config.gate_px else [])+
                                        (['SIZE_RATIO'] if not size_ratio_valid else []))
                ordinary = dt <= self.config.expiry_s
                geometry_recovery = (dt <= self.config.expiry_s+self.config.recovery_grace_s
                    and bbox_iou(predicted_box,b) >= .60 and all(.75<=r<=1/.75 for r in ratios))
                shared_edges = self._edge_contacts(old) & self._edge_contacts(b)
                motion_continues = sum((d['center_px'][axis]-tr['d']['center_px'][axis])
                                       * tr['velocity'][axis] for axis in (0, 1)) > 0
                edge_recovery = (self._edge_recovery_track_ok(tr) and bool(shared_edges)
                    and dt <= self.config.expiry_s+self.config.edge_recovery_grace_s
                    and distance <= self.config.gate_px*self.config.edge_recovery_gate_ratio
                    and bbox_iou(predicted_box,b) >= .50 and motion_continues
                    and size_ratio_valid)
                grace_ok = ordinary or geometry_recovery or edge_recovery
                if not grace_ok and nearest[tid]['detection_index']==i:
                    nearest[tid]['gate_failures'].append('RECOVERY_GRACE_GEOMETRY')
                if grace_ok and distance <= self.config.gate_px and size_ratio_valid:
                    costs[tid, i] = distance
                    recovery_modes[tid,i] = ('ORDINARY' if ordinary else
                                             'GEOMETRY_RECOVERY' if geometry_recovery else
                                             'EDGE_CLIPPED_RECOVERY')
        matches = {}
        for tid in self._tracks:
            row = sorted((v, i) for (t, i), v in costs.items() if t == tid)
            if not row:
                continue
            value, i = row[0]
            col = sorted((v, t) for (t, j), v in costs.items() if j == i)
            if (i not in blocked and col[0][1] == tid
                    and (len(row) == 1 or row[1][0] - value >= self.config.ambiguity_px)
                    and (len(col) == 1 or col[1][0] - value >= self.config.ambiguity_px)):
                matches[tid] = i

        active, decisions = [], []
        for tid, tr in self._tracks.items():
            if tid not in matches:
                diagnostics.append(dict(track_id=tid,
                    reason="NO_DETECTIONS" if not ds else (
                        "GATED_ASSOCIATION_DEFERRED" if any(t == tid for t, _ in costs) else "NO_GATED_CANDIDATE"),
                    unobserved_s=timestamp_s-tr["seen"], gate_px=self.config.gate_px,
                    max_size_ratio=self.config.max_size_ratio, nearest_candidate=nearest.get(tid)))
                tr["streak"] = 0
                active.append(self._snapshot(tr, "LOST", None))
                continue
            d = ds[matches[tid]]
            dt = timestamp_s - tr["seen"]
            mode = recovery_modes[tid,matches[tid]]
            if mode == 'EDGE_CLIPPED_RECOVERY':
                b = d['bbox_xyxy_px']; old = tr['d']['bbox_xyxy_px']
                predicted_box = [x+tr['velocity'][k % 2]*dt for k,x in enumerate(old)]
                diagnostics.append(dict(track_id=tid, reason=mode, unobserved_s=dt,
                    predicted_distance_px=costs[tid,matches[tid]], predicted_iou=bbox_iou(predicted_box,b),
                    shared_edges=sorted(self._edge_contacts(old) & self._edge_contacts(b)),
                    old_bbox_xyxy_px=list(old), new_bbox_xyxy_px=list(b)))
            history = (tr['history']+[(timestamp_s,list(d['center_px']))])[-8:]
            if self.config.robust_velocity:
                # Median pairwise slopes reduce one-frame bbox/clipping jitter.
                pairs = [(a,b) for j,b in enumerate(history) for a in history[:j] if b[0]-a[0] >= .05]
                if pairs and len(history)>=3:
                    tr['velocity'] = [median((b[1][axis]-a[1][axis])/(b[0]-a[0]) for a,b in pairs) for axis in (0,1)]
            else:
                tr["velocity"] = [(p-q)/dt for p, q in zip(d["center_px"], tr["d"]["center_px"])]
            tr['history'] = history
            tr.update(d=d, seen=timestamp_s, streak=tr["streak"]+1)
            self._confirm(tr)
            active.append(self._snapshot(tr, "CONFIRMED" if tr["confirmed"] else "TENTATIVE", d))
        assigned = {i: tid for tid, i in matches.items()}
        for i, d in enumerate(ds):
            # A small new parent hypothesis contained in a larger current/recent
            # parent is ambiguous (e.g. a pocket misclassified as blister_full).
            # Do not attach it to that object, and never suppress an established
            # independent match. Raw detection evidence remains in decisions.
            nested_in = []
            if i not in assigned and d['class_name'] in ('blister_full','blister_partial'):
                b = d['bbox_xyxy_px']
                containers = [(f'detection:{j}',other['bbox_xyxy_px']) for j,other in enumerate(ds) if j!=i]
                for tid,tr in self._tracks.items():
                    dt=timestamp_s-tr['seen']
                    if tr['confirmed'] and 0<=dt<=self.config.expiry_s+self.config.recovery_grace_s:
                        containers.append((tid,[x+tr['velocity'][k%2]*dt for k,x in enumerate(tr['d']['bbox_xyxy_px'])]))
                for owner,a in containers:
                    area=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
                    if ((b[2]-b[0]) <= .5*(a[2]-a[0]) and (b[3]-b[1]) <= .5*(a[3]-a[1])
                            and area/((b[2]-b[0])*(b[3]-b[1])) >= .85):
                        nested_in.append(owner)
            if i in assigned:
                reason = "ASSOCIATED"
            elif nested_in:
                reason = 'NESTED_PARENT_HYPOTHESIS_DEFERRED'
                diagnostics.append(dict(detection_index=i,reason=reason,container_candidates=nested_in,
                                        action='NO_NEW_UID_NO_FORCED_ASSOCIATION'))
            elif i in blocked or any(j == i for _, j in costs) or d.get('parent_resolution_track_id'):
                reason = "AMBIGUOUS_DEFERRED"
            else:
                tid = f"T{self._next_id:05d}"
                self._next_id += 1
                tr = dict(id=tid, d=d, seen=timestamp_s, velocity=[0., 0.], streak=1, confirmed=False,
                          history=[(timestamp_s,list(d['center_px']))])
                self._confirm(tr)
                self._tracks[tid] = tr
                assigned[i] = tid
                active.append(self._snapshot(tr, "CONFIRMED" if tr["confirmed"] else "TENTATIVE", d))
                reason = "NEW_TRACK"
            decisions.append(dict(detection_index=i, track_id=assigned.get(i), reason=reason, detection=d))
        self._last_time, self._clock = timestamp_s, (time_source, clock_id)
        self._frames.add(frame_id)
        return deepcopy(dict(schema_version="visual-tracking/v1", session_id=self.session_id,
                             frame_id=frame_id, timestamp_s=timestamp_s, time_source=time_source,
                             clock_id=clock_id, capture_timestamp_s=timestamp_s if time_source == "CAPTURE_TIME" else None,
                             setup_id=self.setup_id, calibration_id=self.calibration_id, image_size_px=[1280, 960],
                             config=asdict(self.config), detections=decisions, active_tracks=active,
                             expired_tracks=expired, confirmed_tracks_total=self._count,
                             association_diagnostics=diagnostics,
                             count_semantics="SESSION_TRACKS_NOT_VERIFIED_PRODUCTS",
                             calibration_status="PROVISIONAL", calibration_valid=False, machine_ready=False,
                             quality_status="NOT_EVALUATED", product_id=None,
                             encoder_status="NOT_AVAILABLE", encoder_position_mm=None,
                             conveyor_speed_mm_s=None, pick_position=None))

    def _confirm(self, tr):
        if not tr["confirmed"] and tr["streak"] >= self.config.confirm_hits:
            tr["confirmed"] = True
            self._count += 1

    @staticmethod
    def _edge_contacts(box, tolerance_px=1.0):
        edges = set()
        if box[0] <= tolerance_px: edges.add('LEFT')
        if box[1] <= tolerance_px: edges.add('TOP')
        if box[2] >= 1280-tolerance_px: edges.add('RIGHT')
        if box[3] >= 960-tolerance_px: edges.add('BOTTOM')
        return edges

    def _size_ratio_ok(self, old_box, new_box, ratios):
        old_edges = self._edge_contacts(old_box)
        if not old_edges:
            return all(1/self.config.max_size_ratio <= r <= self.config.max_size_ratio for r in ratios)
        rx, ry = ratios
        x_ok = 1/self.config.max_size_ratio <= rx <= self.config.max_size_ratio
        y_ok = 1/self.config.max_size_ratio <= ry <= self.config.max_size_ratio
        # Objects entering from bottom/top edge expand along vertical axis (Y)
        if 'BOTTOM' in old_edges or 'TOP' in old_edges:
            if x_ok and 0.4 <= ry <= 5.0:
                return True
        # Objects entering from left/right edge expand along horizontal axis (X)
        if 'LEFT' in old_edges or 'RIGHT' in old_edges:
            if y_ok and 0.4 <= rx <= 5.0:
                return True
        return x_ok and y_ok

    def _edge_recovery_track_ok(self, track):
        # Robust velocity is only available from three observations. Requiring it
        # prevents a barely-confirmed edge detection from absorbing the next item.
        return (track['confirmed'] and len(track['history']) >= 3
                and sum(v*v for v in track['velocity']) > 1e-9
                and bool(self._edge_contacts(track['d']['bbox_xyxy_px'])))

    def _snapshot(self, tr, state, observed):
        # Never export extrapolated/stale coordinates as a current measured position.
        eligible = bool(observed and observed["roi_decision"] == "PASS"
                        and observed.get("center_in_calibration_roi") is True
                        and observed.get("bbox_fully_inside_calibration_roi") is True
                        and observed.get("image_clipping_status") == "NO_BBOX_EDGE_CONTACT")
        return dict(track_id=tr["id"], state=state, confirmed=tr["confirmed"], last_observed_s=tr["seen"],
                    class_name=observed["class_name"] if observed else None,
                    bbox_xyxy_px=observed["bbox_xyxy_px"] if observed else None,
                    center_px=observed["center_px"] if observed else None,
                    board_projection_mm=observed.get("board_projection_mm") if eligible else None,
                    roi_decision=observed["roi_decision"] if observed else "NOT_EVALUATED",
                    coordinate_status="PROVISIONAL" if eligible and observed.get("board_projection_mm") is not None else "UNAVAILABLE",
                    quality_status="NOT_EVALUATED", product_id=None, pick_position=None,
                    calibration_valid=False, machine_ready=False)
