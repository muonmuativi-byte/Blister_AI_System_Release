"""Read-only pick-target preview derived from one canonical Vision snapshot.

This module does not own a camera, write a PLC, create a motion job, or convert
BOARD coordinates into CONVEYOR/MACHINE/TCP coordinates.  Missing physical
registration remains explicit and fail-closed.
"""
from copy import deepcopy
from math import isfinite


SCHEMA_VERSION = "pick-target-preview/v1"


def _point(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(item) not in (int, float) or not isfinite(item) for item in value)):
        return None
    return [float(value[0]), float(value[1])]


class PickTargetPreviewBuilder:
    """Build an auditable BOARD-only preview while control eligibility stays false."""

    def __init__(self, *, max_track_age_ms=250.0, board_workspace_bounds_mm=None):
        if type(max_track_age_ms) not in (int, float) or not isfinite(max_track_age_ms) or max_track_age_ms <= 0:
            raise ValueError("max_track_age_ms must be finite and positive")
        self.max_track_age_ms = float(max_track_age_ms)
        self.workspace = None
        if board_workspace_bounds_mm is not None:
            if (not isinstance(board_workspace_bounds_mm, (list, tuple))
                    or len(board_workspace_bounds_mm) != 4
                    or any(type(v) not in (int, float) or not isfinite(v)
                           for v in board_workspace_bounds_mm)):
                raise ValueError("board workspace must be finite [xmin,ymin,xmax,ymax]")
            xmin, ymin, xmax, ymax = map(float, board_workspace_bounds_mm)
            if xmin >= xmax or ymin >= ymax:
                raise ValueError("board workspace bounds must have positive area")
            self.workspace = [xmin, ymin, xmax, ymax]

    def build(self, snapshot, obj):
        reasons = []
        pixel = _point((obj or {}).get("position", {}).get("pixel"))
        board = _point((obj or {}).get("position", {}).get("board_mm"))
        identity_ok = bool(obj and all(
            obj.get(key) == snapshot.get(key)
            for key in ("vision_session_id", "tracking_generation")
        ))
        if not identity_ok:
            reasons.append("OBJECT_IDENTITY_MISMATCH")
        if not obj or not obj.get("observed") or obj.get("track_state") != "CONFIRMED":
            reasons.append("TRACK_NOT_CURRENT_CONFIRMED")
        if pixel is None:
            reasons.append("PIXEL_PICK_POINT_UNAVAILABLE")

        image_size = snapshot.get("image_size_px")
        calibration_size = snapshot.get("calibration_image_size_px")
        if (not isinstance(image_size, list) or len(image_size) != 2
                or calibration_size != image_size):
            reasons.append("FRAME_RESOLUTION_MISMATCH")
        if obj and obj.get("calibration_id") != snapshot.get("calibration_id"):
            reasons.append("CALIBRATION_ID_MISMATCH")
        calibration_valid = bool(
            snapshot.get("calibration_valid") is True
            and snapshot.get("calibration_status") == "VALIDATED_BOARD_ONLY"
            and snapshot.get("calibration_frame_id") == "BOARD"
        )
        if not calibration_valid:
            reasons.append("CALIBRATION_NOT_VALIDATED")
        if obj and obj.get("calibration_roi_status") != "PASS":
            reasons.append("OUTSIDE_VALIDATED_CALIBRATION_REGION")
        if board is None:
            reasons.append("BOARD_COORDINATES_UNAVAILABLE")
        if board is not None and self.workspace is not None:
            xmin, ymin, xmax, ymax = self.workspace
            if not (xmin <= board[0] <= xmax and ymin <= board[1] <= ymax):
                reasons.append("OUTSIDE_CONFIGURED_BOARD_WORKSPACE")

        age = snapshot.get("host_acquisition_age_ms")
        age_known = type(age) in (int, float) and isfinite(age) and age >= 0
        track_fresh = bool(age_known and age <= self.max_track_age_ms)
        if not age_known:
            reasons.append("TRACK_AGE_UNKNOWN")
        elif not track_fresh:
            reasons.append("STALE_TRACK")

        geometry_blockers = {
            "OBJECT_IDENTITY_MISMATCH", "TRACK_NOT_CURRENT_CONFIRMED",
            "PIXEL_PICK_POINT_UNAVAILABLE", "FRAME_RESOLUTION_MISMATCH",
            "CALIBRATION_ID_MISMATCH", "CALIBRATION_NOT_VALIDATED",
            "OUTSIDE_VALIDATED_CALIBRATION_REGION", "BOARD_COORDINATES_UNAVAILABLE",
            "OUTSIDE_CONFIGURED_BOARD_WORKSPACE",
        }
        board_geometry_valid = not any(reason in geometry_blockers for reason in reasons)
        preview_valid = board_geometry_valid and track_fresh

        # Q4 demo-only projection.  This preserves the old calibration output
        # without representing it as validated BOARD/world/machine geometry.
        diagnostic_board = None
        diagnostic_compatible = bool(
            board is not None and identity_ok and pixel is not None
            and isinstance(image_size, list) and len(image_size) == 2
            and calibration_size == image_size
            and (not obj or obj.get("calibration_id") == snapshot.get("calibration_id"))
        )
        if diagnostic_compatible:
            diagnostic_board = dict(
                value_mm=board,
                coordinate_frame_id="BOARD",
                calibration_id=snapshot.get("calibration_id"),
                calibration_status=snapshot.get("calibration_status", "UNKNOWN"),
                validity="PROVISIONAL_UNVALIDATED" if not calibration_valid else "VALIDATED_BOARD_ONLY",
                source="EXISTING_VISION_BOARD_PROJECTION",
                frame_id=snapshot.get("frame_id"),
                pixel_point_semantics="PARENT_BBOX_CENTER_DIAGNOSTIC_NOT_TCP",
            )

        # These transformations/measurements do not exist in the current project.
        reasons.extend(("BOARD_TO_CONVEYOR_TRANSFORM_NOT_AVAILABLE",
                        "CAMERA_TO_TCP_TRANSFORM_NOT_AVAILABLE",
                        "ENCODER_AT_CAPTURE_NOT_AVAILABLE"))
        return dict(
            schema_version=SCHEMA_VERSION,
            mode="READ_ONLY_PREVIEW",
            source=snapshot.get("source"),
            vision_session_id=snapshot.get("vision_session_id"),
            tracking_generation=snapshot.get("tracking_generation"),
            object_uid=(obj or {}).get("object_uid"),
            frame_id=snapshot.get("frame_id"),
            capture_timestamp=deepcopy((obj or {}).get("capture_time")),
            processing_timestamp_utc=snapshot.get("processing_timestamp_utc"),
            pixel_pick_point_uv=pixel,
            pixel_point_semantics="PARENT_BBOX_CENTER_DIAGNOSTIC_NOT_TCP",
            board_xy_mm=board if board_geometry_valid else None,
            diagnostic_board_xy_estimate=diagnostic_board,
            board_coordinate_frame_id="BOARD" if board_geometry_valid else None,
            world_xy_mm=None,
            world_coordinate_frame_id=None,
            robot_tcp_xyz_mm=None,
            calibration_id=snapshot.get("calibration_id"),
            calibration_version=snapshot.get("calibration_schema_version"),
            calibration_status=snapshot.get("calibration_status", "UNKNOWN"),
            calibration_valid=calibration_valid,
            geometry_valid=board_geometry_valid,
            track_fresh=track_fresh,
            track_age_ms=float(age) if age_known else None,
            max_track_age_ms=self.max_track_age_ms,
            encoder_count_at_capture=None,
            encoder_snapshot_valid=False,
            preview_valid=preview_valid,
            target_valid=False,
            eligible_for_motion=False,
            plc_write_enabled=False,
            production_dispatch_enabled=False,
            reason_codes=list(dict.fromkeys(reasons)),
        )


def unavailable_preview(snapshot, reason="NO_CONFIRMED_OBJECT"):
    """Stable empty contract for frames that have no current confirmed object."""
    return dict(schema_version=SCHEMA_VERSION, mode="READ_ONLY_PREVIEW",
                source=snapshot.get("source"), vision_session_id=snapshot.get("vision_session_id"),
                tracking_generation=snapshot.get("tracking_generation"), object_uid=None,
                frame_id=snapshot.get("frame_id"), capture_timestamp=None,
                processing_timestamp_utc=snapshot.get("processing_timestamp_utc"),
                pixel_pick_point_uv=None, pixel_point_semantics="PARENT_BBOX_CENTER_DIAGNOSTIC_NOT_TCP",
                board_xy_mm=None, board_coordinate_frame_id=None, world_xy_mm=None,
                diagnostic_board_xy_estimate=None,
                world_coordinate_frame_id=None, robot_tcp_xyz_mm=None,
                calibration_id=snapshot.get("calibration_id"),
                calibration_version=snapshot.get("calibration_schema_version"),
                calibration_status=snapshot.get("calibration_status", "UNKNOWN"),
                calibration_valid=False, geometry_valid=False, track_fresh=False,
                track_age_ms=None, max_track_age_ms=None, encoder_count_at_capture=None,
                encoder_snapshot_valid=False, preview_valid=False, target_valid=False,
                eligible_for_motion=False, plc_write_enabled=False,
                production_dispatch_enabled=False, reason_codes=[reason])
