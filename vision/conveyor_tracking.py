"""Read-only conveyor shadow derived from canonical Vision and PLC telemetry.

This module does not own a camera or PLC connection.  It deliberately does not
associate a current D400 read with an earlier camera exposure.
"""
from copy import deepcopy
from math import isfinite


SCHEMA_VERSION = "conveyor-shadow/v1"
QD75_CONFIGURED_MM_PER_RAW = 0.0001


def signed32_from_words(words):
    if (not isinstance(words, list) or len(words) != 2
            or any(type(word) is not int or not 0 <= word <= 0xffff for word in words)):
        raise ValueError("D400/D401 must be two uint16 words")
    value = words[0] | (words[1] << 16)
    return value - (1 << 32) if value & 0x80000000 else value


def compute_conveyor_tracking(
    *,
    x_capture_mm: float,
    encoder_at_capture: int,
    current_encoder: int,
    mm_per_count: float,
    belt_speed_mm_s: float = 0.0,
    approach_time_s: float = 0.0,
) -> dict:
    """Exact conveyor tracking and Fly-pick intercept calculation.

    Args:
        x_capture_mm: Physical X position of blister at capture time (mm).
        encoder_at_capture: Belt encoder reading when frame was exposed (counts).
        current_encoder: Real-time belt encoder reading (counts).
        mm_per_count: Physical belt distance per encoder count (mm/count).
        belt_speed_mm_s: Measured or calculated belt speed (mm/s).
        approach_time_s: Estimated robot XYZ motion time to match belt speed (s).

    Returns:
        dict containing delta counts, displacement, current X and flypick intercept X.
    """
    delta_counts = current_encoder - encoder_at_capture
    displacement_mm = delta_counts * mm_per_count
    current_x = x_capture_mm + displacement_mm
    intercept_x = current_x + (belt_speed_mm_s * approach_time_s)
    return {
        "delta_encoder_counts": delta_counts,
        "displacement_mm": round(displacement_mm, 4),
        "current_x_mm": round(current_x, 4),
        "flypick_target_x_mm": round(intercept_x, 4),
    }


class ConveyorShadowTracker:
    """Maintain diagnostic deltas between unique current encoder polls."""

    def __init__(self, *, stale_after_seconds=3.0):
        if type(stale_after_seconds) not in (int, float) or not isfinite(stale_after_seconds) or stale_after_seconds <= 0:
            raise ValueError("positive stale_after_seconds required")
        self.stale_after_seconds = float(stale_after_seconds)
        self._last_sample = None
        self._last_rate = None

    def build(self, camera, plc, *, now_monotonic_ns):
        if type(now_monotonic_ns) is not int or now_monotonic_ns < 0:
            raise ValueError("now_monotonic_ns must be a non-negative integer")
        pick = (camera or {}).get("pick_target") or {}
        encoder = (plc or {}).get("axis4_encoder")
        reasons = []
        if not pick.get("object_uid"):
            reasons.append("TRACK_NOT_AVAILABLE")
        if pick.get("track_fresh") is not True:
            reasons.append("TRACK_STALE_OR_UNKNOWN")
        if pick.get("calibration_valid") is not True:
            reasons.append("CALIBRATION_PROVISIONAL_UNVALIDATED")
        if (plc or {}).get("status") != "CONNECTED":
            reasons.append("PLC_ENCODER_DISCONNECTED_OR_STALE")
            encoder = None
        if not isinstance(encoder, dict):
            reasons.append("CURRENT_ENCODER_SAMPLE_UNAVAILABLE")

        current = sample_ns = position = None
        delta = delta_position = rate = velocity_change = None
        direction = "UNKNOWN"
        if encoder is not None:
            current = encoder.get("raw_count_signed32")
            sample_ns = encoder.get("sample_monotonic_ns")
            position = encoder.get("module_position_mm_diagnostic")
            if (type(current) is not int or type(sample_ns) is not int
                    or sample_ns > now_monotonic_ns):
                reasons.append("ENCODER_SAMPLE_INVALID")
                current = sample_ns = position = None
            elif (now_monotonic_ns - sample_ns) / 1e9 > self.stale_after_seconds:
                reasons.append("ENCODER_SAMPLE_STALE")
                current = sample_ns = position = None
            else:
                key = (sample_ns, current)
                prior = self._last_sample
                if prior is not None and prior[0] != key:
                    dt = (sample_ns - prior[1]) / 1e9
                    raw_delta = current - prior[2]
                    if dt <= 0:
                        reasons.append("ENCODER_SAMPLE_NON_MONOTONIC")
                    elif abs(raw_delta) >= 2**31:
                        reasons.append("ENCODER_ROLLOVER_OR_RESET_UNRESOLVED")
                    else:
                        delta = raw_delta
                        delta_position = raw_delta * QD75_CONFIGURED_MM_PER_RAW
                        rate = delta_position / dt
                        direction = "POSITIVE" if delta > 0 else "NEGATIVE" if delta < 0 else "STATIONARY"
                        if self._last_rate is not None:
                            velocity_change = rate - self._last_rate
                        self._last_rate = rate
                elif prior is not None:
                    delta, delta_position, rate = prior[3], prior[4], prior[5]
                    direction = prior[6]
                    velocity_change = prior[7]
                self._last_sample = (key, sample_ns, current, delta, delta_position,
                                     rate, direction, velocity_change)

        reasons.extend(("ENCODER_AT_CAPTURE_NOT_AVAILABLE", "ENCODER_EPOCH_UNAVAILABLE",
                        "CAMERA_ENCODER_CLOCK_MAPPING_NOT_VERIFIED",
                        "BELT_MM_PER_COUNT_NOT_VALIDATED"))
        return dict(
            schema_version=SCHEMA_VERSION, mode="READ_ONLY_SHADOW",
            object_uid=pick.get("object_uid"),
            vision_session_id=pick.get("vision_session_id"),
            tracking_generation=pick.get("tracking_generation"),
            capture_frame_id=pick.get("frame_id"),
            capture_timestamp=deepcopy(pick.get("capture_timestamp")),
            pixel_pick_point_uv=deepcopy(pick.get("pixel_pick_point_uv")),
            diagnostic_board_xy_estimate=deepcopy(pick.get("diagnostic_board_xy_estimate")),
            encoder_source_device="D400-D401", encoder_count_current=current,
            encoder_sample_monotonic_ns=sample_ns, encoder_epoch=None,
            encoder_count_at_capture=None, encoder_delta_count=delta,
            configured_module_scale_mm_per_raw=QD75_CONFIGURED_MM_PER_RAW,
            module_position_mm_diagnostic=position,
            module_delta_mm_diagnostic=delta_position,
            module_rate_mm_s_diagnostic=rate,
            module_rate_change_mm_s_diagnostic=velocity_change,
            direction_diagnostic=direction,
            belt_scale_mm_per_count=None, estimated_displacement_mm=None,
            estimated_current_position_mm=None, timestamp_uncertainty_ms=None,
            encoder_snapshot_valid=False, shadow_valid=False,
            target_valid=False, eligible_for_motion=False,
            plc_write_enabled=False, production_dispatch_enabled=False,
            reason_codes=list(dict.fromkeys(reasons)))
