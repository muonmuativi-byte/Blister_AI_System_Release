"""Saved-image calibration in a local BOARD frame, never a machine target.

Requires NumPy and OpenCV in the interpreter used to run this module.
All image coordinates refer to original, unrotated, uncropped images.
"""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

import cv2
import numpy as np

SCHEMA = "cam-cal-01/v1"


def positive(value, name):
    value = float(value)
    if not np.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return value


def image_size(size):
    if len(size) != 2 or any(type(v) is not int or not 1 <= v <= 16384 for v in size):
        raise ValueError("image_size must be [width, height], integer 1..16384")
    return tuple(size)


def points(value, minimum=1):
    result = np.asarray(value, dtype=np.float64)
    if result.ndim != 2 or result.shape[1] != 2 or len(result) < minimum or not np.isfinite(result).all():
        raise ValueError(f"Expected >= {minimum} finite 2D points")
    return result


def in_image(value, size):
    p = points(value)
    w, h = image_size(size)
    if np.any(p < 0) or np.any(p[:, 0] > w - 1) or np.any(p[:, 1] > h - 1):
        raise ValueError("Pixel outside original image")
    return p


def cell_size(square_mm=None, *, cell_width_mm=None, cell_height_mm=None):
    """Require either an explicit square size or both measured rectangular pitches."""
    if square_mm is not None:
        if cell_width_mm is not None or cell_height_mm is not None:
            raise ValueError("Use square_mm OR cell_width_mm + cell_height_mm, never both")
        size = positive(square_mm, "square_mm")
        return size, size
    if cell_width_mm is None or cell_height_mm is None:
        raise ValueError("Both cell_width_mm and cell_height_mm are required for rectangular cells")
    return positive(cell_width_mm, "cell_width_mm"), positive(cell_height_mm, "cell_height_mm")


def grid(cols, rows, square_mm=None, *, cell_width_mm=None, cell_height_mm=None):
    if any(type(n) is not int or not 3 <= n <= 100 for n in (cols, rows)):
        raise ValueError("Inner corner columns/rows must be integers 3..100")
    pitch = cell_size(square_mm, cell_width_mm=cell_width_mm, cell_height_mm=cell_height_mm)
    return np.mgrid[0:cols, 0:rows].T.reshape(-1, 2).astype(np.float64) * pitch


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_image(path, size):
    # imdecode handles Unicode Windows paths without a camera SDK.
    image = cv2.imdecode(np.frombuffer(Path(path).read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Unreadable image: {path}")
    if (image.shape[1], image.shape[0]) != image_size(size):
        raise ValueError(f"Image size mismatch: {path}; no automatic resizing")
    return image


def detect(image, cols, rows):
    grid(cols, rows, 1)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    found, corners = cv2.findChessboardCornersSB(
        gray, (cols, rows), flags=cv2.CALIB_CB_NORMALIZE_IMAGE | cv2.CALIB_CB_EXHAUSTIVE | cv2.CALIB_CB_ACCURACY)
    if not found or corners is None or len(corners) != cols * rows:
        found, corners = cv2.findChessboardCorners(
            gray, (cols, rows), flags=cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE)
        if found and corners is not None and len(corners) == cols * rows:
            corners = cv2.cornerSubPix(gray, corners, (5, 5), (-1, -1),
                                      (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 50, .001))
    if not found or corners is None or len(corners) != cols * rows:
        raise ValueError("INCOMPLETE_GRID: wrong count, occlusion, crop, blur or contrast; cause unconfirmed")
    return points(corners.reshape(-1, 2), cols * rows)


def write_json(path, value):
    # Fail rather than overwrite a user's previous measurement/artifact.
    content = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(content + "\n")


def overlay(path, image, corners, cols, rows):
    result = image.copy()
    cv2.drawChessboardCorners(result, (cols, rows), corners.astype(np.float32).reshape(-1, 1, 2), True)
    for i, (u, v) in enumerate(corners):
        cv2.putText(result, str(i), (round(u) + 3, round(v) - 4), cv2.FONT_HERSHEY_SIMPLEX,
                    0.4, (0, 0, 255), 1, cv2.LINE_AA)
    ok, data = cv2.imencode(".png", result)
    if not ok:
        raise ValueError("Cannot encode overlay")
    with Path(path).open("xb") as stream:
        stream.write(data.tobytes())


def base(kind, size, source, setup_id):
    if source not in ("SIMULATION", "REAL") or not str(setup_id).strip():
        raise ValueError("Explicit source and nonempty setup_id required")
    return dict(schema_version=SCHEMA, kind=kind, calibration_id=str(uuid.uuid4()),
                created_at=datetime.now(timezone.utc).isoformat(), source=source,
                setup_id=setup_id, image_size_px=list(image_size(size)),
                opencv_version=cv2.__version__, calibration_valid=False, machine_ready=False)


def hull(value):
    p = points(value, 3)
    poly = cv2.convexHull(p.astype(np.float32)).reshape(-1, 2)
    if len(poly) < 3 or cv2.contourArea(poly) <= 1e-6:
        raise ValueError("Degenerate/collinear points")
    return poly


def inside(value, polygon):
    poly = hull(polygon)
    return np.array([cv2.pointPolygonTest(poly, (float(x), float(y)), True) >= -1e-5
                     for x, y in points(value)])


def lens_arrays(lens):
    k = np.asarray(lens["camera_matrix"], dtype=np.float64)
    d = np.asarray(lens["distortion_coefficients"], dtype=np.float64).reshape(-1)
    if (k.shape != (3, 3) or d.shape != (5,) or not np.isfinite(k).all()
            or not np.isfinite(d).all() or k[0, 0] <= 0 or k[1, 1] <= 0
            or not np.allclose(k[2], [0, 0, 1]) or abs(k[0, 1]) > 1e-9 or abs(k[1, 0]) > 1e-9):
        raise ValueError("Invalid pinhole K / five-coefficient distortion model")
    return k, d


def undistort(value, lens):
    p = points(value)
    if lens is None:
        return p.copy()
    k, d = lens_arrays(lens)
    criteria = (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 50, 1e-10)
    if hasattr(cv2, "undistortPointsIter"):  # OpenCV 4.x
        corrected = cv2.undistortPointsIter(p.reshape(-1, 1, 2), k, d, None, k, criteria)
    else:  # OpenCV 5 merges the iterative overload into undistortPoints.
        corrected = cv2.undistortPoints(p.reshape(-1, 1, 2), k, d, P=k, criteria=criteria)
    corrected = points(corrected.reshape(-1, 2))
    normalized = (corrected - k[:2, 2]) / [k[0, 0], k[1, 1]]
    xyz = np.column_stack((normalized, np.ones(len(normalized))))
    redistorted = cv2.projectPoints(xyz, np.zeros(3), np.zeros(3), k, d)[0].reshape(-1, 2)
    if not np.isfinite(redistorted).all() or np.max(np.linalg.norm(redistorted - p, axis=1)) > .01:
        raise ValueError("Lens inverse did not converge within 0.01 px; reject this model/region")
    return corrected


def project(value, transform):
    p = points(value)
    h = np.asarray(transform, dtype=np.float64)
    if h.shape != (3, 3) or not np.isfinite(h).all() or np.linalg.matrix_rank(h) != 3:
        raise ValueError("Invalid/singular homography")
    q = np.column_stack((p, np.ones(len(p)))) @ h.T
    if np.any(np.abs(q[:, 2]) < 1e-10):
        raise ValueError("Homography horizon/zero denominator")
    return points(q[:, :2] / q[:, 2, None])


def errors(predicted, expected):
    delta = points(predicted) - points(expected)
    distance = np.linalg.norm(delta, axis=1)
    return dict(count=len(delta), rms=float(np.sqrt(np.mean(distance ** 2))),
                maximum=float(distance.max()), mean=float(distance.mean()),
                rms_xy=np.sqrt(np.mean(delta ** 2, axis=0)).tolist(),
                maximum_abs_xy=np.max(np.abs(delta), axis=0).tolist(),
                bias_xy=delta.mean(axis=0).tolist(), residual_xy=delta.tolist(),
                per_point=distance.tolist())


def fit_intrinsics(corner_sets, board, size, source, setup_id, max_rms_px):
    """Multi-view pinhole candidate. RMS is a fit metric, not independent accuracy."""
    limit = positive(max_rms_px, "max_rms_px")
    size = image_size(size)
    board = points(board, 9)
    if len(corner_sets) < 8:
        raise ValueError("At least 8 accepted distinct views required; prefer 15-25 diverse views")
    images = [in_image(p, size).astype(np.float32) for p in corner_sets]
    if any(len(p) != len(board) for p in images):
        raise ValueError("Incomplete intrinsic view")
    # Reject repeated detections; this does not prove sufficient pose diversity.
    for i, p in enumerate(images):
        if any(np.sqrt(np.mean((p - q) ** 2)) < 0.1 for q in images[:i]):
            raise ValueError("Duplicate/near-identical intrinsic views")
    obj = np.column_stack((board, np.zeros(len(board)))).astype(np.float32)
    rms, k, d, rv, tv = cv2.calibrateCamera([obj] * len(images), images, size, None, None)
    per_view = [errors(cv2.projectPoints(obj, r, t, k, d)[0].reshape(-1, 2), p)["rms"]
                for r, t, p in zip(rv, tv, images)]
    model = base("intrinsics", size, source, setup_id)
    model.update(camera_matrix=k.tolist(), distortion_coefficients=d.reshape(-1).tolist(),
                 fit_rms_px=float(rms), per_view_rms_px=per_view, max_rms_px=limit,
                 status="INTRINSICS_CANDIDATE", independent_validation=None)
    lens_arrays(model)
    if not np.isfinite(rms) or max([rms] + per_view) > limit:
        raise ValueError("Intrinsic reprojection RMS exceeds supplied limit; inspect all views")
    return model


def fit_plane(corners, board, size, source, setup_id, frame_note, lens=None):
    if not str(frame_note).strip():
        raise ValueError("frame_note must describe origin, +X, +Y and reference plane")
    model = base("plane", size, source, setup_id)
    raw, mm = in_image(corners, size), points(board, 9)
    if len(raw) != len(mm):
        raise ValueError("Corner and board point counts differ")
    if lens is not None:
        check_model(lens, "intrinsics")
        if any(lens[key] != model[key] for key in ("source", "setup_id", "image_size_px")):
            raise ValueError("Intrinsics source/setup/image size mismatch")
    corrected = undistort(raw, lens)
    hull(corrected)
    hull(mm)
    h, _ = cv2.findHomography(corrected, mm, method=0)
    fitted = project(corrected, h)
    region = hull(corrected)
    # A horizon crossing the fitted convex region cannot be a usable planar map.
    denominator = np.column_stack((region, np.ones(len(region)))) @ h[2]
    if np.min(denominator) * np.max(denominator) <= 0:
        raise ValueError("Homography horizon crosses reference region")
    model.update(frame_id="BOARD", frame_note=frame_note, units="mm",
                 coordinate_convention="Origin=index 0; +X=index 1; +Y=index cols; Z=reference plane",
                 lens=deepcopy(lens), distortion_status="CORRECTED" if lens else "NOT_EVALUATED",
                 homography_undistorted_px_to_board_mm=h.tolist(),
                 reference_pixels=raw.tolist(), reference_mm=mm.tolist(),
                 roi_undistorted_px=region.tolist(), fit_error_mm=errors(fitted, mm),
                 validation=None, status="UNVALIDATED")
    return model


def check_model(model, kind):
    if not isinstance(model, dict):
        raise ValueError("Calibration artifact must be a JSON object")
    if (model["schema_version"] != SCHEMA or model["kind"] != kind
            or model["source"] not in ("SIMULATION", "REAL") or not model["setup_id"]):
        raise ValueError("Unsupported/malformed calibration artifact")
    image_size(model["image_size_px"])
    if kind == "intrinsics":
        lens_arrays(model)
    else:
        statuses = {"UNVALIDATED", "VALIDATED_BOARD_ONLY", "VALIDATION_FAILED",
                    "SIMULATION_ONLY", "DISTORTION_NOT_EVALUATED"}
        if model.get("status") not in statuses:
            raise ValueError("Unsupported/missing plane calibration status")
        if type(model.get("calibration_valid")) is not bool or model.get("machine_ready") is not False:
            raise ValueError("Invalid calibration validity flags; machine_ready must be false")
        if model["calibration_valid"] != (model["status"] == "VALIDATED_BOARD_ONLY"):
            raise ValueError("Calibration status and validity flag disagree")
        if model["calibration_valid"] and (model["source"] != "REAL" or model.get("lens") is None
                                         or not isinstance(model.get("validation"), dict)
                                         or model["validation"].get("passed") is not True):
            raise ValueError("Valid status requires REAL lens and passed independent validation")
        if model["frame_id"] != "BOARD" or model["units"] != "mm":
            raise ValueError("Unsupported coordinate frame")
        project([[0, 0]], model["homography_undistorted_px_to_board_mm"])
        region = hull(model["roi_undistorted_px"])
        project(region, model["homography_undistorted_px_to_board_mm"])
        denominator = np.column_stack((region, np.ones(len(region)))) @ np.asarray(
            model["homography_undistorted_px_to_board_mm"])[2]
        if denominator.min() * denominator.max() <= 0:
            raise ValueError("Homography horizon crosses calibration ROI")
        if model["lens"] is not None:
            check_model(model["lens"], "intrinsics")
            if any(model[k] != model["lens"][k] for k in ("source", "setup_id", "image_size_px")):
                raise ValueError("Embedded intrinsics mismatch")


def load_model(path, kind):
    model = json.loads(Path(path).read_text(encoding="utf-8"))
    check_model(model, kind)
    return model


def geometry_fingerprint(model):
    """Bind validation to its exact geometry/provenance; not a security signature."""
    keys = ("schema_version", "source", "setup_id", "image_size_px", "frame_id", "frame_note",
            "units", "lens", "homography_undistorted_px_to_board_mm", "reference_pixels",
            "reference_mm", "roi_undistorted_px", "reference_image", "checkerboard")
    payload = json.dumps({key: model.get(key) for key in keys}, sort_keys=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_plane(model, pixels, measured_mm, *, rms_limit_mm, max_error_mm,
                   independent_note, frame_confirmed, validation_image_sha256):
    check_model(model, "plane")
    if not independent_note.strip() or not frame_confirmed:
        raise ValueError("Independent measurement note and reviewed BOARD frame required")
    used_hashes = [model.get("reference_image", {}).get("sha256")]
    if model["lens"]:
        used_hashes += [v.get("sha256") for v in model["lens"].get("images", [])]
    if not validation_image_sha256 or validation_image_sha256 in used_hashes:
        raise ValueError("Use a separate validation image, not an image used for fitting")
    raw, mm = in_image(pixels, model["image_size_px"]), points(measured_mm, 6)
    if len(raw) != len(mm) or len(np.unique(raw, axis=0)) != len(raw) or len(np.unique(mm, axis=0)) != len(mm):
        raise ValueError("Validation requires >=6 distinct corresponding points")
    # Do not present the fit grid itself as independent control measurements.
    reference = points(model["reference_mm"])
    if np.any(np.min(np.linalg.norm(mm[:, None] - reference[None, :], axis=2), axis=1) < 1e-6):
        raise ValueError("Validation controls must differ from fitted grid points")
    corrected = undistort(raw, model["lens"])
    region = hull(corrected)
    hull(mm)
    if not inside(corrected, model["roi_undistorted_px"]).all():
        raise ValueError("Validation control outside fitted region")
    coverage = cv2.contourArea(region) / cv2.contourArea(hull(model["roi_undistorted_px"]))
    if coverage < 0.5:
        raise ValueError("Validation controls cover <50% of fitted region; spread controls out")
    predicted = project(corrected, model["homography_undistorted_px_to_board_mm"])
    stats = errors(predicted, mm)
    center = (reference.min(axis=0) + reference.max(axis=0)) / 2
    regions = []
    for x_high in (False, True):
        for y_high in (False, True):
            mask = ((mm[:, 0] >= center[0]) == x_high) & ((mm[:, 1] >= center[1]) == y_high)
            regions.append(dict(region=f"X_{'high' if x_high else 'low'}_Y_{'high' if y_high else 'low'}",
                                count=int(mask.sum()), error_mm=errors(predicted[mask], mm[mask]) if mask.any() else None))
    rms_limit = positive(rms_limit_mm, "rms_limit_mm")
    max_limit = positive(max_error_mm, "max_error_mm")
    passed = stats["rms"] <= rms_limit and stats["maximum"] <= max_limit
    result = deepcopy(model)
    result["parent_calibration_id"] = model["calibration_id"]
    result["calibration_id"] = str(uuid.uuid4())
    result["validation"] = dict(passed=passed, error_mm=stats, pixels=raw.tolist(),
                                evidence_kind="INDEPENDENT_PHYSICAL_CONTROLS" if model["source"] == "REAL" else "SIMULATION_CONTROLS",
                                regions=regions, region_split_board_mm=center.tolist(),
                                measured_mm=mm.tolist(), predicted_mm=predicted.tolist(),
                                rms_limit_mm=rms_limit, max_error_mm=max_limit,
                                independent_note=independent_note, frame_confirmed=True,
                                image_sha256=validation_image_sha256, coverage_fraction=coverage,
                                roi_undistorted_px=region.tolist(),
                                validated_at=datetime.now(timezone.utc).isoformat(),
                                geometry_sha256=geometry_fingerprint(model))
    result["calibration_valid"] = bool(passed and model["lens"] is not None and model["source"] == "REAL")
    result["status"] = ("VALIDATED_BOARD_ONLY" if result["calibration_valid"] else
                        "VALIDATION_FAILED" if not passed else
                        "SIMULATION_ONLY" if model["source"] == "SIMULATION" else "DISTORTION_NOT_EVALUATED")
    return result


def predict(model, pixel, size, setup_id):
    check_model(model, "plane")
    result = dict(source=model["source"], frame_id="BOARD", units="mm", calibration_id=model["calibration_id"],
                  predicted_position_mm=None, validity="INVALID", reasons=[], calibration_valid=False,
                  machine_ready=False)
    if list(image_size(size)) != model["image_size_px"] or setup_id != model["setup_id"]:
        result["reasons"] = ["IMAGE_SIZE_OR_SETUP_MISMATCH"]
        return result
    raw = in_image([pixel], size)
    corrected = undistort(raw, model["lens"])
    if not inside(corrected, model["roi_undistorted_px"])[0]:
        result["reasons"] = ["OUTSIDE_FITTED_REGION"]
        return result
    result["predicted_position_mm"] = project(corrected, model["homography_undistorted_px_to_board_mm"])[0].tolist()
    validation = model["validation"]
    if not validation or not validation["passed"]:
        result["reasons"].append("INDEPENDENT_VALIDATION_MISSING_OR_FAILED")
    elif validation.get("geometry_sha256") != geometry_fingerprint(model):
        result["reasons"].append("GEOMETRY_CHANGED_SINCE_VALIDATION")
    elif not inside(corrected, validation["roi_undistorted_px"])[0]:
        result["reasons"].append("OUTSIDE_VALIDATED_REGION")
    if model["lens"] is None:
        result["reasons"].append("DISTORTION_NOT_EVALUATED")
    if model["source"] == "SIMULATION":
        result["reasons"].append("SIMULATION_ONLY")
    result["calibration_valid"] = bool(model["calibration_valid"] and not result["reasons"])
    if result["calibration_valid"]:
        result["validity"] = "VALID_BOARD_ONLY"
    elif result["reasons"] == ["SIMULATION_ONLY"]:
        result["validity"] = "SIMULATION_VALID"
    return result
