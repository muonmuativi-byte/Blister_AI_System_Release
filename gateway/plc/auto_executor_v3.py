"""Normalized, read-only contract for PLC AUTO Executor v3.

This module contains no MC transport and cannot write PLC devices.  It keeps
the existing QualityResult numeric code separate from the PLC executor class,
because their numeric meanings for BROKEN and WRONG_MODEL are different.
"""
from copy import deepcopy


CONTRACT_VERSION = "v3"
BUILD_ID = 20261105
CLASS_MAPPING_REVISION = "plc-auto-executor-class-map/v3-20261105"

_LABEL_TO_ROUTE = {
    "OK": (1, "PASS_THROUGH", False),
    "MISSING": (2, "BOX1", True),
    "WRONG_MODEL": (3, "BOX2", True),
    "BROKEN": (4, "BOX3", True),
}
_QUALITY_CODES = {"OK": 1, "MISSING": 2, "BROKEN": 3, "WRONG_MODEL": 4}


def map_quality_to_executor(quality_result):
    """Map an approved final quality label to the v3 PLC class contract."""
    quality = deepcopy(quality_result or {})
    label = quality.get("quality_label")
    valid = quality.get("quality_valid") is True
    approval = quality.get("recipe_approval_status")
    if not valid or label not in _LABEL_TO_ROUTE:
        return dict(mapping_revision=CLASS_MAPPING_REVISION,
                    quality_label=label or "UNKNOWN",
                    quality_class_code=quality.get("class_code"),
                    executor_class_code=None, route=None, pick_required=False,
                    valid=False, reason="QUALITY_UNKNOWN_OR_INVALID")
    if quality.get("class_code") != _QUALITY_CODES[label]:
        return dict(mapping_revision=CLASS_MAPPING_REVISION,
                    quality_label=label, quality_class_code=quality.get("class_code"),
                    executor_class_code=None, route=None, pick_required=False,
                    valid=False, reason="QUALITY_LABEL_CODE_CONFLICT")
    if approval not in ("APPROVED", "SIMULATED_TEST"):
        return dict(mapping_revision=CLASS_MAPPING_REVISION,
                    quality_label=label, quality_class_code=quality.get("class_code"),
                    executor_class_code=None, route=None, pick_required=False,
                    valid=False, reason="PRODUCT_RECIPE_NOT_APPROVED")
    executor_code, route, pick_required = _LABEL_TO_ROUTE[label]
    return dict(mapping_revision=CLASS_MAPPING_REVISION, quality_label=label,
                quality_class_code=quality.get("class_code"),
                executor_class_code=executor_code, route=route,
                pick_required=pick_required, valid=True, reason=None)


def unavailable_executor_status():
    return dict(schema_version="plc-auto-executor-status/v3",
                contract_version=CONTRACT_VERSION, build_id=BUILD_ID,
                source="CONTRACT_CONFIGURATION", telemetry_status="NOT_AVAILABLE",
                executor_state=None, executor_state_label="UNKNOWN",
                bridge_hold_primary=None, bridge_hold_secondary=None,
                restart_reason=None, restart_label="UNKNOWN", queue_depth=None,
                auto_ready=None, commissioning_bits=None, production_enabled=None,
                timeouts=None, readiness="UNVERIFIED", production_dispatch="BLOCKED",
                recovery_action="WAIT_FOR_IDENTITY_BOUND_RECONCILIATION",
                automatic_resend=False, plc_write_performed=False,
                motion_performed=False, reason_codes=["EXECUTOR_V3_TELEMETRY_NOT_POLLED"])


def normalize_executor_snapshot(*, d3703, d3180, d3181, d3182, d3184,
                                m1302, m1305_m1309, m1319, d3910_d3914,
                                source="SIMULATED_TEST"):
    """Decode an already acquired snapshot; does not read PLC devices."""
    words = (d3703, d3180, d3181, d3182, d3184)
    bits = (m1302, m1319)
    if any(type(value) is not int or not 0 <= value <= 0xffff for value in words):
        raise ValueError("AUTO Executor D values require U16 integers")
    if any(value not in (0, 1, False, True) for value in bits):
        raise ValueError("AUTO Executor M values require boolean values")
    if (not isinstance(m1305_m1309, (list, tuple)) or len(m1305_m1309) != 5
            or any(value not in (0, 1, False, True) for value in m1305_m1309)):
        raise ValueError("M1305..M1309 requires five boolean values")
    if (not isinstance(d3910_d3914, (list, tuple)) or len(d3910_d3914) != 5
            or any(type(value) is not int or not 0 <= value <= 0xffff
                   for value in d3910_d3914)):
        raise ValueError("D3910..D3914 requires five U16 words")
    boot_hold = d3182 == 310 and d3180 == 900 and d3181 == 900 and not bool(m1302)
    reasons = []
    if boot_hold:
        reasons.append("PLC_BOOT_HOLD_310")
    if not bool(m1302):
        reasons.append("AUTO_NOT_READY")
    if not all(bool(value) for value in m1305_m1309):
        reasons.append("COMMISSIONING_NOT_ACCEPTED")
    if not bool(m1319):
        reasons.append("PRODUCTION_DISABLED")
    if any(value == 0 for value in d3910_d3914):
        reasons.append("EXECUTOR_TIMEOUTS_UNCONFIGURED")
    ready = not reasons
    return dict(schema_version="plc-auto-executor-status/v3",
                contract_version=CONTRACT_VERSION, build_id=BUILD_ID, source=source,
                telemetry_status="AVAILABLE", executor_state=d3703,
                executor_state_label="IDLE" if d3703 == 0 else "NON_IDLE",
                bridge_hold_primary=d3180, bridge_hold_secondary=d3181,
                restart_reason=d3182,
                restart_label="COLD_RESTART" if d3182 == 310 else "OTHER",
                queue_depth=d3184, auto_ready=bool(m1302),
                commissioning_bits=[bool(value) for value in m1305_m1309],
                production_enabled=bool(m1319), timeouts=list(d3910_d3914),
                readiness="READY" if ready else "AUTO_NOT_READY",
                production_dispatch="READY" if ready else "BLOCKED",
                recovery_action=("NEEDS_RECONCILIATION" if boot_hold
                                 else "NONE" if ready else "WAIT_FOR_COMMISSIONING"),
                automatic_resend=False, plc_write_performed=False,
                motion_performed=False, reason_codes=reasons)


def decode_build_words(low_word, high_word):
    """Decode the GX ``DMOV K20261105 D3701`` little-word representation."""
    if any(type(value) is not int or not 0 <= value <= 0xffff
           for value in (low_word, high_word)):
        raise ValueError("Build words require two U16 integers")
    return low_word | (high_word << 16)


def decode_status_words(words, *, source="PLC_READ", captured_at_utc=None):
    """Decode D3700..D3783 without turning a read into dispatch permission.

    The caller must obtain a coherent image.  D3716 is accepted only when it is
    equal before/after the block read and even; this function validates the
    in-image value and full accepted identity.  Build telemetry is always the
    value read from D3701/D3702, never the configured target constant.
    """
    if (not isinstance(words, (list, tuple)) or len(words) != 84
            or any(type(value) is not int or not 0 <= value <= 0xffff
                   for value in words)):
        raise ValueError("D3700..D3783 requires exactly 84 U16 words")
    build = decode_build_words(words[1], words[2])
    seqlock = words[16]
    identity = list(words[20:84])
    active = dict(class_code=words[7], sequence=words[8] | words[9] << 16,
                  epoch=words[10] | words[11] << 16,
                  lease=words[12] | words[13] << 16,
                  crc32=words[14] | words[15] << 16)
    reasons = []
    if words[0] != 3:
        reasons.append("EXECUTOR_CONTRACT_VERSION_MISMATCH")
    if build != BUILD_ID:
        reasons.append("EXECUTOR_BUILD_MISMATCH")
    if seqlock & 1:
        reasons.append("EXECUTOR_SNAPSHOT_UPDATE_IN_PROGRESS")
    if words[3] != 0 and any(value == 0 for value in
                             (active["sequence"], active["epoch"], active["lease"], active["crc32"])):
        reasons.append("EXECUTOR_ACTIVE_IDENTITY_INVALID")
    if words[3] != 0 and not any(identity):
        reasons.append("EXECUTOR_ACTIVE_FRAME_MISSING")
    state_label = ({0: "IDLE", 125: "MOTION_ONLY_HOLD_125", 130: "PHYSICAL_DONE_WAIT_RELEASE",
                    800: "STOPPED", 900: "FAULT_HOLD"}.get(words[3], "EXECUTING"))
    return dict(schema_version="plc-auto-executor-status/v3", source=source,
                captured_at_utc=captured_at_utc, contract_version=words[0], build_id=build,
                expected_build_id=BUILD_ID, executor_state=words[3],
                executor_state_label=state_label, reason_code=words[4], flags=words[5],
                terminal_category=words[6], active=active, seqlock=seqlock,
                accepted_identity_words=identity, telemetry_status="AVAILABLE",
                snapshot_valid=not reasons, production_dispatch="BLOCKED",
                plc_write_performed=False, motion_performed=False,
                reason_codes=reasons or ["WRITE_AUTHORITY_NOT_EVALUATED"])


def correlate_terminal_snapshot(status, terminal_words, *, seqlock_before, seqlock_after):
    """Classify terminal evidence; ACK and state 125 can never become DONE."""
    if (not isinstance(terminal_words, (list, tuple)) or len(terminal_words) != 70
            or any(type(value) is not int or not 0 <= value <= 0xffff
                   for value in terminal_words)):
        raise ValueError("D4000..D4069 requires exactly 70 U16 words")
    if (type(seqlock_before) is not int or type(seqlock_after) is not int
            or seqlock_before != seqlock_after or seqlock_before & 1):
        return dict(state="UNCERTAIN", physical_done=False,
                    reason="TERMINAL_SEQLOCK_INVALID")
    state = status.get("executor_state")
    if state == 125:
        return dict(state="MOTION_ONLY_HOLD_125", physical_done=False,
                    reason="MOTION_ONLY_IS_NOT_JOB_DONE")
    active_identity = status.get("accepted_identity_words")
    correlated = terminal_words[:64] == active_identity
    physical = state == 130 and terminal_words[64] == 1 and correlated
    return dict(state="PHYSICAL_DONE" if physical else "UNCERTAIN",
                physical_done=physical, identity_correlated=correlated,
                reason=None if physical else "NO_CORRELATED_PHYSICAL_DONE_EVIDENCE")




def classify_job_telemetry(*, sent, ack_correlated, executor_status=None,
                           terminal_result=None, transport_uncertain=False):
    """Keep transport, executor, motion-only and physical completion distinct."""
    if transport_uncertain:
        return "UNCERTAIN"
    status = executor_status or {}
    state = status.get("executor_state")
    terminal = terminal_result or {}
    if terminal.get("physical_done") is True:
        return "PHYSICAL_DONE"
    if state == 125:
        return "MOTION_ONLY_HOLD_125"
    if state in (800, 900):
        return "FAULT"
    if isinstance(state, int) and state not in (0, 10):
        return "EXECUTING"
    if state == 10:
        return "ACCEPTED"
    if ack_correlated:
        return "ACKNOWLEDGED"
    if sent:
        return "SENT"
    return "NOT_SENT"
