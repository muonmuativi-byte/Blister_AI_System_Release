"""Offline sequence runner. Reuses V0 YOLO and P2/P3 mapping; never opens devices."""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path

from vision.calibration import core as c
from vision.offline_board_demo import map_result
from vision.tracking import MultiObjectTracker, TrackingConfig


def synthetic_frames():
    """Explicit simulated detections/time, NOT duplicated camera frames or real-size blisters."""
    from ultralytics.engine.results import Results
    import torch
    for i in range(36):
        frame = c.np.full((960, 1280, 3), 35, dtype=c.np.uint8)
        boxes = []
        for present, x, y, w, h in [
                (i < 25 and i not in (9, 10), 210+23*i, 320, 160, 100),
                (i < 20, 370+23*i, 530, 160, 100),
                (i < 5, 40+4*i, 210, 60, 40)]:
            if present:
                box = [x-w/2, y-h/2, x+w/2, y+h/2, .9, 0]
                boxes.append(box)
                c.cv2.rectangle(frame, (int(box[0]), int(box[1])), (int(box[2]), int(box[3])), (95, 95, 95), -1)
        result = Results(frame, path=f"SIMULATED-{i}", names={0: "Blister"},
                         boxes=torch.tensor(boxes, dtype=torch.float32).reshape(-1, 6))
        yield dict(frame_id=f"sim-{i:03d}", timestamp_s=i/10), frame, result


def load_sequence(path, setup_id, calibration_id):
    """Manifest declares seconds on one capture clock or an explicitly simulated clock."""
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if (data.get("setup_id") != setup_id or data.get("calibration_id") != calibration_id
            or data.get("image_size_px") != [1280, 960]
            or data.get("setup_operator_confirmed") is not True
            or data.get("sequence_operator_confirmed") is not True
            or data.get("timestamp_unit") != "seconds"
            or data.get("time_source") not in ("CAPTURE_TIME", "SIMULATED_TIME")
            or not data.get("clock_id") or not data.get("time_description")):
        raise ValueError("Sequence setup, provenance, time source/unit and operator confirmations required")
    frames = data["frames"]
    if len(frames) < 2:
        raise ValueError("A single BMP is not temporal tracking evidence")
    ids, paths, previous = set(), set(), None
    for item in frames:
        image = (Path(path).resolve().parent / item["path"]).resolve()
        t, fid = item.get("timestamp_s"), item.get("frame_id")
        if (image.suffix.lower() != ".bmp" or not image.is_file() or image in paths
                or not isinstance(fid, str) or not fid or fid in ids
                or type(t) not in (int, float) or not c.np.isfinite(t) or t < 0
                or (previous is not None and t <= previous)):
            raise ValueError("Invalid sequence frame/path/timestamp; do not use mtime/inference time")
        item["path"] = str(image)
        previous = t
        ids.add(fid)
        paths.add(image)
    return data


# RGB for Tk/Pillow; OpenCV conversion is explicit at the drawing boundary.
CLASS_COLORS = {
    "pocket_ok": "#20C65A", "pocket_empty": "#FFC107", "pocket_wrong": "#FF453A",
    "blister_full": "#00D9FF", "blister_partial": "#FF8A24",
}
POCKET_LABELS = {"pocket_ok": "OK", "pocket_empty": "EMPTY", "pocket_wrong": "WRONG"}
ROI_COLOR = "#AD8BFA"
DETECTION_ROI_COLOR = "#FFFFFF"


def bgr_color(hex_rgb):
    return tuple(int(hex_rgb[i:i+2], 16) for i in (5, 3, 1))


def draw_pockets(image, snapshot, scale=1.):
    """Presentation only; draw original-pixel detections on an already scaled BGR image."""
    thickness = max(2, round(3*scale))
    font = max(.32, .43*scale)
    height, width = image.shape[:2]
    for pocket in snapshot.get("pockets", []):
        color = bgr_color(CLASS_COLORS[pocket["class_name"]])
        x1, y1, x2, y2 = (round(x*scale) for x in pocket["bbox_xyxy_px"])
        c.cv2.rectangle(image, (x1, y1), (x2, y2), (12, 12, 12), thickness+2)
        c.cv2.rectangle(image, (x1, y1), (x2, y2), color, thickness)
        label = POCKET_LABELS[pocket["class_name"]]
        if not pocket.get("parent_track_id"):
            label += "?"  # Ownership unavailable; class color does not imply a parent.
        (tw, th), baseline = c.cv2.getTextSize(label, c.cv2.FONT_HERSHEY_SIMPLEX, font, 1)
        left = max(0, min(x1, width-tw-5))
        top = max(0, min(y1, height-th-baseline-5))
        c.cv2.rectangle(image, (left, top), (left+tw+4, top+th+baseline+4), (12, 12, 12), -1)
        c.cv2.putText(image, label, (left+2, top+th+2), c.cv2.FONT_HERSHEY_SIMPLEX,
                      font, color, 1, c.cv2.LINE_AA)
    return image


def render_overlay(frame, calibration, snapshot, source, *, include_pockets=True):
    image = frame.copy()
    c.cv2.polylines(image, [c.np.rint(c.hull(calibration["reference_pixels"])).astype(c.np.int32)], True, bgr_color(ROI_COLOR), 1)
    roi = snapshot.get("detection_roi")
    if roi:
        left, top, right, bottom = roi["bounds_xyxy_px"]
        c.cv2.rectangle(image, (left, top), (min(right, 1279), min(bottom, 959)), (10, 10, 10), 5)
        c.cv2.rectangle(image, (left, top), (min(right, 1279), min(bottom, 959)), bgr_color(DETECTION_ROI_COLOR), 2)
        c.cv2.putText(image, "DETECTION ROI - PROPOSED / CENTER GATE", (left+5, max(125, top+20)),
                      c.cv2.FONT_HERSHEY_SIMPLEX, .5, bgr_color(DETECTION_ROI_COLOR), 1)
    for d in snapshot.get("detection_roi_excluded", []):
        x1, y1, x2, y2 = map(round, d["bbox_xyxy_px"])
        c.cv2.rectangle(image, (x1, y1), (x2, y2), (150, 150, 150), 2)
        c.cv2.putText(image, "DETECTION ROI REJECT - NOT TRACKED", (max(0, x1), max(135, y1)),
                      c.cv2.FONT_HERSHEY_SIMPLEX, .45, (200, 200, 200), 1)
    tracks = {t["track_id"]: t for t in snapshot["active_tracks"]}
    for item in snapshot["detections"]:
        d, tid = item["detection"], item["track_id"]
        color = (60, 220, 60) if d["roi_decision"] == "PASS" and tid else (50, 80, 255)
        color = bgr_color(CLASS_COLORS[d["class_name"]]) if d["class_name"] in CLASS_COLORS else color
        x1, y1, x2, y2 = map(round, d["bbox_xyxy_px"])
        u, v = map(round, d["center_px"])
        c.cv2.rectangle(image, (x1, y1), (x2, y2), color, 3)
        c.cv2.drawMarker(image, (u, v), color, c.cv2.MARKER_CROSS, 15, 2)
        tr = tracks.get(tid)
        mm = tr["board_projection_mm"] if tr else None
        labels = [f"Vi {tid or 'Chua gan'} • {d['class_name']} (Conf {d['confidence']:.2f})",
                  f"Toa do: ({u}, {v}) px • Trang thai: {tr['state'] if tr else item['reason']}"]
        top = max(45, min(y1-45, 880))
        left = max(2, min(x1, 870))
        c.cv2.rectangle(image, (left, top-16), (left+380, top+26), (16, 20, 26), -1)
        for j, label in enumerate(labels):
            c.cv2.putText(image, label, (left+4, top+16*j), c.cv2.FONT_HERSHEY_SIMPLEX, .48, color, 1, c.cv2.LINE_AA)
    if include_pockets:
        draw_pockets(image, snapshot)
    for d in snapshot.get("unresolved_blisters", []):
        x1, y1, x2, y2 = map(round, d["bbox_xyxy_px"])
        color = bgr_color(CLASS_COLORS.get(d["class_name"], "#FF8A24"))
        c.cv2.rectangle(image, (x1, y1), (x2, y2), color, 3)
        c.cv2.putText(image, "AMBIGUOUS PARENT - NO ID", (x1, max(45, y1)), c.cv2.FONT_HERSHEY_SIMPLEX, .45, color, 1)
    c.cv2.rectangle(image, (0, 0), (1279, 32), (18, 22, 28), -1)
    header_text = f"BASLER LIVE  |  Frame: {snapshot.get('frame_id', '—')}  |  Vi dang bam vet: {len(snapshot.get('active_tracks', []))} vi"
    c.cv2.putText(image, header_text, (12, 22), c.cv2.FONT_HERSHEY_SIMPLEX, .55, (220, 240, 255), 1, c.cv2.LINE_AA)
    return image


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--simulate", action="store_true")
    inputs.add_argument("--manifest")
    parser.add_argument("--model", help="Existing local best.pt, required only for real BMP sequence")
    for name in ("calibration", "setup-id", "output-root"):
        parser.add_argument("--"+name, required=True)
    parser.add_argument("--gate-px", type=float, default=100.)
    parser.add_argument("--expiry-s", type=float, default=.6)
    args = parser.parse_args(argv)
    cal = c.load_model(args.calibration, "plane")
    if (cal["image_size_px"] != [1280, 960] or cal["setup_id"] != args.setup_id
            or cal["source"] != "REAL" or cal["lens"] is not None):
        raise ValueError("Requires matching REAL direct-H setup at 1280x960")
    config = TrackingConfig(gate_px=args.gate_px, expiry_s=args.expiry_s)
    hashes = {str(Path(args.calibration).resolve()): c.digest(args.calibration)}
    if args.simulate:
        source, time_source, clock_id = "SIMULATED_DETECTIONS", "SIMULATED_TIME", "synthetic-10fps"
        sequence = synthetic_frames()
        provenance = {"time_description": "frame_index / 10; not camera/conveyor time", "model_executed": False}
    else:
        manifest = load_sequence(args.manifest, args.setup_id, cal["calibration_id"])
        if not args.model or not Path(args.model).is_file():
            raise ValueError("An existing local V0 model is required; no downloads")
        hashes.update({str(Path(p).resolve()): c.digest(p) for p in
                       [args.manifest, args.model] + [x["path"] for x in manifest["frames"]]})
        from ultralytics import YOLO
        model = YOLO(args.model)
        if model.names != {0: "Blister"}:
            raise ValueError("Expected existing Blister-only V0 model")
        def real_frames():
            for item in manifest["frames"]:
                frame = c.read_image(item["path"], (1280, 960))
                result = model.predict(source=frame, imgsz=640, conf=.40, device="cpu", verbose=False, save=False)[0]
                yield item, frame, result
        sequence = real_frames()
        source, time_source, clock_id = "REAL_SAVED_IMAGES", manifest["time_source"], manifest["clock_id"]
        provenance = dict(manifest=manifest, model_executed=True)
    out = Path(args.output_root) / datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S%fZ")
    out.mkdir(parents=True, exist_ok=False)
    tracker = MultiObjectTracker(session_id=out.name, setup_id=args.setup_id,
                                 calibration_id=cal["calibration_id"], config=config)
    history, output_hashes = [], {}
    for index, (item, frame, result) in enumerate(sequence):
        # Uses original image identity, bbox geometry, ROI, and P1 guards unchanged.
        detections = map_result(frame, result, cal, args.setup_id)
        snapshot = tracker.update(detections, frame_id=item["frame_id"], timestamp_s=item["timestamp_s"],
                                  time_source=time_source, clock_id=clock_id, image_size_px=[1280, 960],
                                  setup_id=args.setup_id, calibration_id=cal["calibration_id"])
        snapshot.update(source=source, image_path=item.get("path"))
        history.append(snapshot)
        overlay = out / f"frame-{index:04d}.png"
        ok, encoded = c.cv2.imencode(".png", render_overlay(frame, cal, snapshot, source))
        if not ok:
            raise ValueError("Overlay encoding failed")
        overlay.write_bytes(encoded.tobytes())
        output_hashes[overlay.name] = c.digest(overlay)
    if any(c.digest(p) != sha for p, sha in hashes.items()):
        raise ValueError("Input bytes changed during replay")
    with (out / "track-history.csv").open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["source", "time_source", "frame_id", "timestamp_s", "track_id", "state", "roi_decision",
                         "u_px", "v_px", "board_x_mm_provisional", "board_y_mm_provisional", "machine_ready"])
        for snap in history:
            for tr in snap["active_tracks"] + snap["expired_tracks"]:
                writer.writerow([source, time_source, snap["frame_id"], snap["timestamp_s"], tr["track_id"],
                                 tr["state"], tr["roi_decision"], *(tr["center_px"] or [None, None]),
                                 *(tr["board_projection_mm"] or [None, None]), False])
    output_hashes["track-history.csv"] = c.digest(out / "track-history.csv")
    report = dict(schema_version="p4-offline-tracking/v1", source=source, provenance=provenance,
                  status="SIMULATED_VERIFICATION_ONLY" if args.simulate else "REAL_SEQUENCE_REVIEW_REQUIRED",
                  real_tracking_accepted=False, calibration_valid=False, machine_ready=False,
                  input_sha256=hashes, output_sha256=output_hashes, frames=history)
    c.write_json(out / "track-history.json", report)
    print(json.dumps(dict(output=str(out.resolve()), frames=len(history), source=source,
                          confirmed_tracks=history[-1]["confirmed_tracks_total"], status=report["status"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
