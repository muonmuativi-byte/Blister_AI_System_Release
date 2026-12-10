"""Explicit offline CLI: python -B -m vision.calibration --help."""
import argparse
import csv
import glob
import json
from pathlib import Path
import sys


def parser():
    root = argparse.ArgumentParser(description="CAM-CAL-01: saved images only; BOARD mm, never PLC commands")
    commands = root.add_subparsers(dest="command", required=True)
    for command in ("intrinsics", "plane"):
        p = commands.add_parser(command)
        p.add_argument("--cols", type=int, required=True, help="Inner corner columns, NOT square count")
        p.add_argument("--rows", type=int, required=True, help="Inner corner rows")
        dimensions = p.add_mutually_exclusive_group(required=True)
        dimensions.add_argument("--square-mm", type=float, help="Equal measured pitch on both axes only")
        dimensions.add_argument("--cell-width-mm", type=float, help="Measured pitch along corner columns (+BOARD X)")
        p.add_argument("--cell-height-mm", type=float, help="Required with cell-width-mm; pitch along rows (+BOARD Y)")
        p.add_argument("--image-size", type=int, nargs=2, required=True, metavar=("WIDTH", "HEIGHT"))
        p.add_argument("--source", choices=("REAL", "SIMULATION"), required=True)
        p.add_argument("--setup-id", required=True, help="Identity of camera/lens/focus/ROI/plane configuration")
        p.add_argument("--output", required=True)
        if command == "intrinsics":
            p.add_argument("--images", nargs="+", required=True, help="Paths or quoted glob patterns")
            p.add_argument("--max-rms-px", type=float, required=True)
            p.add_argument("--report", required=True, help="Per-image acceptance/rejection JSON")
        else:
            p.add_argument("--image", required=True)
            p.add_argument("--intrinsics", help="Optional; omission leaves distortion NOT_EVALUATED")
            p.add_argument("--frame-note", required=True)
            p.add_argument("--overlay", required=True, help="PNG with corner indices for frame review")
    p = commands.add_parser("collect-controls", help="Offline saved-image point picker; independently measured X/Y only")
    p.add_argument("--calibration", required=True)
    p.add_argument("--image", required=True, help="Separate original validation image; never opens a camera")
    p.add_argument("--image-size", type=int, nargs=2, required=True)
    p.add_argument("--setup-id", required=True)
    p.add_argument("--points", help="Optional six-row CSV template; blank measured coordinates stay blank")
    p.add_argument("--output", required=True, help="New folder for CSV and measurement-record.json")
    p = commands.add_parser("validate")
    p.add_argument("--calibration", required=True)
    p.add_argument("--image", required=True, help="Independent original-size validation image")
    p.add_argument("--points", required=True, help="CSV header: u,v,x_mm,y_mm")
    p.add_argument("--rms-limit-mm", type=float, required=True)
    p.add_argument("--max-error-mm", type=float, required=True)
    p.add_argument("--independent-note", required=True)
    p.add_argument("--frame-confirmed", action="store_true", required=True)
    p.add_argument("--output", required=True)
    p = commands.add_parser("predict")
    p.add_argument("--calibration", required=True)
    p.add_argument("--pixel", type=float, nargs=2, required=True, metavar=("U", "V"))
    p.add_argument("--image-size", type=int, nargs=2, required=True)
    p.add_argument("--setup-id", required=True)
    return root


def run(args, c):
    if args.command == "collect-controls":
        from .controls import launch
        return launch(args)
    # Reserve distinct new destinations; never overwrite inputs or prior outputs.
    destinations = [Path(getattr(args, key)).resolve() for key in ("output", "overlay", "report")
                    if getattr(args, key, None)]
    if len(set(destinations)) != len(destinations) or any(p.exists() for p in destinations):
        raise ValueError("Output paths must be distinct and must not already exist")
    if args.command in ("intrinsics", "plane"):
        width_mm, height_mm = c.cell_size(args.square_mm, cell_width_mm=args.cell_width_mm,
                                          cell_height_mm=args.cell_height_mm)
        board = c.grid(args.cols, args.rows, cell_width_mm=width_mm, cell_height_mm=height_mm)
        if args.command == "intrinsics":
            paths = sorted({p for pattern in args.images for p in (glob.glob(pattern) or [pattern])})
            records, accepted, hashes = [], [], set()
            for path in paths:
                record = dict(path=str(Path(path).resolve()), accepted=False)
                try:
                    record["sha256"] = c.digest(path)
                    if record["sha256"] in hashes:
                        raise ValueError("Duplicate image bytes")
                    corners = c.detect(c.read_image(path, args.image_size), args.cols, args.rows)
                    accepted.append(corners)
                    hashes.add(record["sha256"])
                    record.update(accepted=True, corner_count=len(corners))
                except (ValueError, OSError) as exc:
                    record["reason"] = str(exc)
                records.append(record)
            c.write_json(args.report, dict(source=args.source, images=records))
            model = c.fit_intrinsics(accepted, board, args.image_size, args.source, args.setup_id, args.max_rms_px)
            model["images"] = records
        else:
            image = c.read_image(args.image, args.image_size)
            corners = c.detect(image, args.cols, args.rows)
            lens = c.load_model(args.intrinsics, "intrinsics") if args.intrinsics else None
            model = c.fit_plane(corners, board, args.image_size, args.source, args.setup_id, args.frame_note, lens)
            model["reference_image"] = dict(path=str(Path(args.image).resolve()), sha256=c.digest(args.image))
            c.overlay(args.overlay, image, corners, args.cols, args.rows)
        model["checkerboard"] = dict(inner_cols=args.cols, inner_rows=args.rows,
                                     cell_width_mm=width_mm, cell_height_mm=height_mm,
                                     corner_grid_span_mm=[(args.cols-1)*width_mm, (args.rows-1)*height_mm])
        if args.square_mm is not None:
            model["checkerboard"]["square_mm"] = args.square_mm
        c.write_json(args.output, model)
        return dict(status=model["status"], output=args.output, calibration_valid=False, machine_ready=False), 0
    model = c.load_model(args.calibration, "plane")
    if args.command == "validate":
        c.read_image(args.image, model["image_size_px"])
        with Path(args.points).open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != ["u", "v", "x_mm", "y_mm"]:
                raise ValueError("CSV header must be u,v,x_mm,y_mm")
            rows = [[float(row[key]) for key in reader.fieldnames] for row in reader]
        model = c.validate_plane(model, [r[:2] for r in rows], [r[2:] for r in rows],
                                 rms_limit_mm=args.rms_limit_mm, max_error_mm=args.max_error_mm,
                                 independent_note=args.independent_note, frame_confirmed=args.frame_confirmed,
                                 validation_image_sha256=c.digest(args.image))
        model["validation"]["points_sha256"] = c.digest(args.points)
        c.write_json(args.output, model)
        return dict(status=model["status"], calibration_valid=model["calibration_valid"],
                    error_mm=model["validation"]["error_mm"], machine_ready=False), (0 if model["validation"]["passed"] else 2)
    result = c.predict(model, args.pixel, args.image_size, args.setup_id)
    return result, (0 if result["validity"] in ("VALID_BOARD_ONLY", "SIMULATION_VALID") else 2)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        from . import core
    except ImportError:
        print(json.dumps(dict(status="ERROR", reason="Use a Python environment with NumPy and OpenCV; see CAM_CAL_01.md")))
        return 2
    try:
        result, code = run(args, core)
    except (ValueError, OSError, KeyError, TypeError, core.cv2.error) as exc:
        result, code = dict(status="ERROR", reason=str(exc), calibration_valid=False, machine_ready=False), 2
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
