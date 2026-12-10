"""One saved BMP -> existing V0 YOLO/bridge -> existing BOARD projection. No devices."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from vision.basler_bridge import extract_detections
from vision.calibration import core as c
from vision.model_profiles import BLISTER_CLASSES, profile_for, group_pockets, ambiguous_parents


class MemoryObservation:
    """Local bridge destination; deliberately no publisher thread or network."""
    def submit(self, value, **ignored_preview):
        self.value = value


def map_result(frame, result, calibration, setup_id):
    return analyze_result(frame, result, calibration, setup_id)["blisters"]


def analyze_result(frame, result, calibration, setup_id):
    size = [frame.shape[1], frame.shape[0]]
    c.check_model(calibration, "plane")
    if size != [1280, 960] or size != calibration["image_size_px"] or setup_id != calibration["setup_id"]:
        raise ValueError("IMAGE_SIZE_OR_SETUP_MISMATCH")
    if calibration["source"] != "REAL" or calibration["lens"] is not None:
        raise ValueError("This demo requires a REAL direct homography without lens correction")
    if tuple(result.orig_shape) != frame.shape[:2] or not c.np.array_equal(result.orig_img, frame):
        raise ValueError("Detection does not belong to the supplied original frame")
    profile = profile_for(result.names)
    raw = extract_detections(frame, result, result.names, set(result.names.values()),
                             max_detections=300 if profile == "V1_BLISTER_POCKET" else 100)
    detections = [dict(d) for d in raw if d["class_name"] in BLISTER_CLASSES]
    pockets = [dict(d) for d in raw if d["class_name"] not in BLISTER_CLASSES]
    if profile == "V1_BLISTER_POCKET":
        ids = {name: i for i, name in result.names.items()}
        for d in raw + detections + pockets:
            d["class_id"] = ids[d["class_name"]]
        group_pockets(detections, pockets)
    for detection in detections:
        prediction = c.predict(calibration, detection["center_px"], size, setup_id)
        x1, y1, x2, y2 = detection["bbox_xyxy_px"]
        # Direct H only: its ROI is convex, so all four corners suffice for the full bbox.
        roi = calibration["roi_undistorted_px"]
        center_inside = bool(c.inside([detection["center_px"]], roi)[0])
        bbox_inside = bool(c.inside([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], roi).all())
        # YOLO clips boxes to the image; an edge contact cannot prove actual object truncation.
        near_edge = min(x1, y1, size[0] - x2, size[1] - y2) <= 1.0
        reasons = []
        if not center_inside:
            reasons.append("CENTER_OUTSIDE_CALIBRATION_ROI")
        if not bbox_inside:
            reasons.append("BBOX_EXTENDS_OUTSIDE_CALIBRATION_ROI")
        if near_edge:
            reasons.append("POSSIBLE_IMAGE_CLIPPING")
        detection.update(bbox_in_image_bounds=True,  # Already enforced by BaslerBridge.
                         center_in_calibration_roi=center_inside,
                         bbox_fully_inside_calibration_roi=bbox_inside,
                         image_clipped=None,
                         image_clipping_status="POSSIBLE_AT_IMAGE_EDGE" if near_edge else "NO_BBOX_EDGE_CONTACT",
                         roi_decision="REJECT" if reasons else "PASS",
                         roi_reasons=reasons or ["FULL_BBOX_INSIDE_ROI_NO_IMAGE_EDGE_CONTACT"],
                         calibration_status="PROVISIONAL")
        detection.update(board_projection_mm=prediction["predicted_position_mm"],
                         projection_status="PROVISIONAL" if prediction["predicted_position_mm"] is not None else "REJECTED",
                         calibration_prediction=prediction, quality_status="NOT_EVALUATED",
                         position_semantics="BBOX_CENTER_PROJECTED_ON_REFERENCE_PLANE_NOT_PICK_OR_TCP")
    blocked = ambiguous_parents(detections) if profile == "V1_BLISTER_POCKET" else set()
    indices = [i for i in range(len(detections)) if i not in blocked]
    unresolved = [dict(detections[i], tracking_status="AMBIGUOUS_PARENT_OVERLAP") for i in sorted(blocked)]
    return dict(blisters=[detections[i] for i in indices], pockets=pockets, raw_detections=raw,
                profile=profile, parent_indices=indices, unresolved_blisters=unresolved,
                parent_candidates=detections)


def overlay(frame, calibration, detections, setup_confirmed=False):
    image = frame.copy()
    c.cv2.polylines(image, [c.np.rint(c.hull(calibration["reference_pixels"])).astype(c.np.int32)], True, (255, 200, 0), 2)
    lines = ["P3 ROI OFFLINE | PROVISIONAL BOARD projection | NOT PICK/TCP",
             "calibration_valid=false | machine_ready=false | quality=NOT_EVALUATED",
             f"Setup {'OPERATOR_CONFIRMED' if setup_confirmed else 'UNVERIFIED'} | cyan = calibration ROI | PICK ROI NOT_DEFINED"]
    for d in detections:
        x1, y1, x2, y2 = map(round, d["bbox_xyxy_px"])
        u, v = d["center_px"]
        color = (0, 220, 0) if d["roi_decision"] == "PASS" else (0, 0, 255)
        c.cv2.rectangle(image, (x1, y1), (x2, y2), color, 2)
        c.cv2.drawMarker(image, (round(u), round(v)), (0, 0, 255), c.cv2.MARKER_CROSS, 22, 2)
        mm = d["board_projection_mm"]
        lines.append(f"Blister {d['confidence']:.4f} | pixel ({u:.3f}, {v:.3f})")
        lines.append(f"PROVISIONAL BOARD ({mm[0]:.4f}, {mm[1]:.4f}) mm" if mm is not None else "BOARD REJECTED: outside calibration ROI")
        lines.append(f"ROI {d['roi_decision']}: {'; '.join(d['roi_reasons'])}")
    if not detections:
        lines.append("NOT_DETECTED; no BOARD coordinates")
    # Separate the legend and results to keep the reference ROI visible on the test BMP.
    for top, section in [(0, lines[:3]), (max(86, image.shape[0] - 26 * (len(lines) - 3) - 8), lines[3:])]:
        c.cv2.rectangle(image, (0, top), (image.shape[1] - 1, top + 26 * len(section) + 8), (25, 25, 25), -1)
        for i, line in enumerate(section):
            c.cv2.putText(image, line, (12, top + 25 + 26 * i), c.cv2.FONT_HERSHEY_SIMPLEX, .57, (0, 255, 255), 1)
    return image


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("image", "model", "calibration", "setup-id", "output-root"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--setup-confirmed", action="store_true", help="Operator confirms this saved image uses the stated setup")
    args = parser.parse_args(argv)
    image_path, weights, model_path = map(Path, (args.image, args.model, args.calibration))
    if image_path.suffix.lower() != ".bmp" or not weights.is_file():
        raise ValueError("Require an existing original BMP and local V0 weights; no downloads")
    calibration = c.load_model(model_path, "plane")
    if calibration["image_size_px"] != [1280, 960] or calibration["setup_id"] != args.setup_id:
        raise ValueError("IMAGE_SIZE_OR_SETUP_MISMATCH")
    frame = c.read_image(image_path, (1280, 960))
    hashes = {str(p.resolve()): c.digest(p) for p in (image_path, weights, model_path)}
    from ultralytics import YOLO, __version__ as ultralytics_version
    model = YOLO(str(weights))
    if model.names != {0: "Blister"}:
        raise ValueError("Expected single-class Blister V0")
    # Same imgsz/conf as V0; CPU makes this a portable offline invocation.
    results = model.predict(source=frame, imgsz=640, conf=.40, device="cpu", verbose=False, save=False)
    if len(results) != 1:
        raise ValueError("Expected exactly one result for one BMP")
    detections = map_result(frame, results[0], calibration, args.setup_id)
    if any(c.digest(path) != sha for path, sha in hashes.items()):
        raise ValueError("Input bytes changed during inference")
    out = Path(args.output_root) / datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S%fZ")
    out.mkdir(parents=True, exist_ok=False)
    report = dict(schema_version="p2-offline-board/v2", stage="P3_ROI_OFFLINE", source="REAL_SAVED_IMAGE", diagnostic_only=True,
                  roi_policy=dict(scope="OFFLINE_BBOX_GEOMETRY_ONLY", image_edge_warning_margin_px=1.0,
                                  calibration_roi_px=calibration["roi_undistorted_px"],
                                  roi_source="CALIBRATION_FIT_CONVEX_HULL_NOT_ACCURACY_ACCEPTANCE",
                                  future_pick_roi_status="NOT_DEFINED", future_pick_roi=None),
                  calibration_status="PROVISIONAL", artifact_status=calibration["status"],
                  calibration_id=calibration["calibration_id"], setup_id=args.setup_id,
                  calibration_valid=False, machine_ready=False, frame_id="BOARD", units="mm",
                  image_path=str(image_path.resolve()), image_sha256=hashes[str(image_path.resolve())],
                  image_size_px=[1280, 960], input_sha256=hashes,
                  image_setup_operator_confirmed=args.setup_confirmed, object_on_reference_plane_verified=False,
                  quality_status="NOT_EVALUATED", model_stage="DETECTION_ONLY", product_id=None,
                  detection_status="DETECTED" if detections else "NOT_DETECTED", detections=detections,
                  inference=dict(ultralytics=ultralytics_version, imgsz=640, confidence=.40, device="cpu",
                                 boxes_coordinates="Ultralytics xyxy in ORIGINAL pixels; no second scaling",
                                 result_orig_shape=list(results[0].orig_shape), original_pixels_match=True))
    ok, encoded = c.cv2.imencode(".png", overlay(frame, calibration, detections, args.setup_confirmed))
    if not ok:
        raise ValueError("Overlay encoding failed")
    (out / "overlay.png").write_bytes(encoded.tobytes())
    report["overlay_sha256"] = c.digest(out / "overlay.png")
    c.write_json(out / "result.json", report)
    print(json.dumps(dict(output=str(out.resolve()), detections=detections,
                          calibration_valid=False, machine_ready=False), ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
