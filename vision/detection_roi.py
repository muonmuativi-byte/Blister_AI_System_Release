"""Versioned original-pixel observation window, independent of calibration/machine ROI."""
from copy import deepcopy
import json
from pathlib import Path


def validate_roi(value, setup_id, image_size=(1280, 960)):
    if (not isinstance(value, dict) or any(not isinstance(value.get(k), str) or not value[k].strip()
                                        for k in ("revision", "source", "setup_id"))
            or value.get("schema_version") != "detection-roi/v1"
            or value.get("setup_id") != setup_id or value.get("image_size_px") != list(image_size)
            or value.get("policy") != "CENTER_INCLUSIVE" or not value.get("source")
            or value.get("approval_status") not in ("PROPOSED", "OPERATOR_EDITED_NOT_ACCEPTED")):
        raise ValueError("Detection ROI schema/setup/image size/provenance mismatch")
    bounds = value.get("bounds_xyxy_px")
    if (not isinstance(bounds, list) or len(bounds) != 4 or any(type(v) is not int for v in bounds)
            or not 0 <= bounds[0] < bounds[2] <= image_size[0]
            or not 0 <= bounds[1] < bounds[3] <= image_size[1]):
        raise ValueError("ROI requires integer original-pixel bounds: 0<=left<right<=1280, 0<=top<bottom<=960")
    return deepcopy(value)


def load_roi(path, setup_id):
    return validate_roi(json.loads(Path(path).read_text(encoding="utf-8-sig")), setup_id)


def apply_roi(observations, roi):
    """Gate parent centers only; keep original parent indices for pocket association."""
    value = deepcopy(observations)
    left, top, right, bottom = roi["bounds_xyxy_px"]
    eligible, indices, excluded = [], [], []
    for d in value["blisters"] + value["unresolved_blisters"]:
        u, v = d["center_px"]
        x1, y1, x2, y2 = d["bbox_xyxy_px"]
        inside = left <= u <= right and top <= v <= bottom
        full = left <= x1 <= x2 <= right and top <= y1 <= y2 <= bottom
        d.update(detection_roi_status="PASS" if inside else "REJECT",
                 detection_roi_revision=roi["revision"], bbox_inside_detection_roi=full,
                 calibration_roi_status=d["roi_decision"],
                 board_position_valid=False,  # Provisional projections are not accepted positions.
                 reason=(["CENTER_IN_DETECTION_ROI"] if inside else ["CENTER_OUTSIDE_DETECTION_ROI"])
                 + ([] if full else ["BBOX_CROSSES_DETECTION_ROI"]) + d["roi_reasons"])
        # Existing tracker rule is retained: full calibration bbox and no edge contact.
        if not inside or d["roi_decision"] != "PASS":
            d["board_projection_mm"] = None
            d["projection_status"] = "UNAVAILABLE"
            prediction = d.get("calibration_prediction")
            if prediction:
                prediction.update(predicted_position_mm=None, validity="INVALID", calibration_valid=False)
                prediction["reasons"].append("V14_OBSERVATION_OR_FULL_BBOX_GUARD")
        d["board_projection_available"] = d["board_projection_mm"] is not None
    for d, index in zip(value["blisters"], value["parent_indices"]):
        if d["detection_roi_status"] == "PASS":
            eligible.append(d)
            indices.append(index)
        else:
            excluded.append(d)
    value.update(blisters=eligible, parent_indices=indices, detection_roi_excluded=excluded)
    return value


def attach_roi(snapshot, observations, roi):
    """Expose independent statuses without changing tracker association or guards."""
    by_track = {d["track_id"]: d["detection"] for d in snapshot["detections"] if d["track_id"]}
    for track in snapshot["active_tracks"]:
        d = by_track.get(track["track_id"])
        track.update(detection_roi_status=d["detection_roi_status"] if d else "NOT_OBSERVED",
                     calibration_roi_status=track["roi_decision"], board_position_valid=False,
                     board_projection_available=track["board_projection_mm"] is not None,
                     reason=d["reason"] if d else ["NO_CURRENT_ASSOCIATED_DETECTION"])
    snapshot.update(detection_roi=deepcopy(roi), detection_roi_excluded=observations["detection_roi_excluded"],
                    machine_pick_roi=None, machine_pick_roi_status="NOT_CONFIGURED")
