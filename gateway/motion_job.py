"""Versioned Motion Job shadow contract and simulator-only lifecycle.

There is deliberately no PLC transport in this module.  Real Vision records
remain previews until calibration, encoder synchronization and the PLC AUTO
Executor contract are approved.  The lifecycle simulator accepts only an
explicit SIMULATED_TEST fixture and never creates a writer or motion command.
"""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import time
from uuid import NAMESPACE_URL, uuid5

from gateway.plc.auto_executor_v3 import (BUILD_ID, CLASS_MAPPING_REVISION,
                                          CONTRACT_VERSION, map_quality_to_executor)


SCHEMA_VERSION = "motion-job-shadow/v1"
LIFECYCLE_VERSION = "motion-job-lifecycle/v1"
STATES = ("CREATED", "VALIDATED", "REJECTED", "BLOCKED_NOT_READY", "RECEIVED",
          "ACCEPTED", "EXECUTING", "HOLD", "DONE", "FAULT", "TIMEOUT",
          "UNCERTAIN", "NEEDS_RECONCILIATION")
TRANSITIONS = {
    None: {"CREATED"},
    "CREATED": {"VALIDATED", "REJECTED"},
    "VALIDATED": {"RECEIVED", "BLOCKED_NOT_READY", "TIMEOUT", "UNCERTAIN"},
    "RECEIVED": {"ACCEPTED", "REJECTED", "TIMEOUT", "UNCERTAIN"},
    "ACCEPTED": {"EXECUTING", "HOLD", "FAULT", "TIMEOUT", "UNCERTAIN",
                 "NEEDS_RECONCILIATION"},
    "EXECUTING": {"HOLD", "DONE", "FAULT", "TIMEOUT", "UNCERTAIN",
                  "NEEDS_RECONCILIATION"},
    "HOLD": {"HOLD", "EXECUTING", "FAULT", "TIMEOUT", "UNCERTAIN",
             "NEEDS_RECONCILIATION"},
    "UNCERTAIN": {"UNCERTAIN", "NEEDS_RECONCILIATION", "ACCEPTED", "EXECUTING",
                  "DONE", "FAULT"},
    "NEEDS_RECONCILIATION": {"NEEDS_RECONCILIATION", "ACCEPTED", "EXECUTING",
                              "DONE", "FAULT"},
    "BLOCKED_NOT_READY": {"BLOCKED_NOT_READY"},
    "REJECTED": {"REJECTED"}, "DONE": {"DONE"}, "FAULT": {"FAULT"},
    "TIMEOUT": {"TIMEOUT"},
}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _utc():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _finite_point(value, length):
    if (not isinstance(value, (list, tuple)) or len(value) != length
            or any(type(item) not in (int, float) or not isfinite(item) for item in value)):
        return None
    return [float(item) for item in value]


def motion_job_id(candidate):
    candidate_id = (candidate or {}).get("job_id")
    if not isinstance(candidate_id, str) or not candidate_id:
        raise ValueError("Immutable Candidate job_id required")
    return str(uuid5(NAMESPACE_URL, SCHEMA_VERSION + "/" + candidate_id))


class MotionJobBuilder:
    """Build one immutable dry-run preview from existing normalized contracts."""

    def build(self, candidate, *, quality_result=None, pick_target=None,
              conveyor_shadow=None, plc=None, executor_contract=None,
              tcp_tool_revision=None, destination_box=None, deadline_utc=None,
              plc_identity=None, synthetic_fixture=False):
        candidate = deepcopy(candidate or {})
        quality = deepcopy(quality_result or {})
        target = deepcopy(pick_target or {})
        conveyor = deepcopy(conveyor_shadow or {})
        plc = deepcopy(plc or {})
        executor = deepcopy(executor_contract or {})
        route = map_quality_to_executor(quality)
        identity = {key: candidate.get(key) for key in
                    ("object_uid", "vision_session_id", "tracking_generation")}
        reasons = []
        if any(not isinstance(value, str) or not value for value in identity.values()):
            reasons.append("VISION_IDENTITY_INCOMPLETE")
        if candidate.get("source") not in ("REAL_LIVE", "REAL_REPLAY", "SIMULATED_TEST"):
            reasons.append("DETECTION_SOURCE_UNSUPPORTED")
        if quality.get("quality_valid") is not True or quality.get("class_code") not in (1, 2, 3, 4):
            reasons.append("QUALITY_NOT_VALID")
        if not route["valid"]:
            reasons.append(route["reason"])
        # Unknown/invalid quality must remain conservatively blocked by the
        # geometry and synchronization gates.  Only a valid v3 Class 1 mapping
        # is allowed to take the no-pick path.
        pick_required = (route.get("pick_required") is True
                         if route.get("valid") is True else True)
        if pick_required and target.get("target_valid") is not True:
            reasons.append("PICK_TARGET_NOT_VALID")
        if pick_required and target.get("calibration_valid") is not True:
            reasons.append("CALIBRATION_NOT_VALIDATED")
        xyz = _finite_point(target.get("robot_tcp_xyz_mm"), 3)
        coordinate_frame = target.get("world_coordinate_frame_id")
        if pick_required and (xyz is None or not isinstance(coordinate_frame, str) or not coordinate_frame):
            reasons.append("MACHINE_TCP_COORDINATES_UNAVAILABLE")
        if pick_required and target.get("track_fresh") is not True:
            reasons.append("TARGET_STALE_OR_FRESHNESS_UNKNOWN")
        if pick_required and conveyor.get("encoder_snapshot_valid") is not True:
            reasons.append("ENCODER_AT_CAPTURE_NOT_VALID")
        if plc.get("status") != "CONNECTED" or plc.get("readiness") != "READY":
            reasons.append("PLC_NOT_READY")
        if (executor.get("approved") is not True
                or executor.get("version") != CONTRACT_VERSION
                or executor.get("build_id") != BUILD_ID):
            reasons.append("PLC_EXECUTOR_CONTRACT_NOT_APPROVED")
        if executor.get("source2_approved") is not True:
            reasons.append("SOURCE2_PRODUCTION_BLOCKED")
        if pick_required and (not isinstance(tcp_tool_revision, str) or not tcp_tool_revision):
            reasons.append("TCP_TOOL_REVISION_UNAVAILABLE")
        if pick_required and destination_box != route.get("route"):
            reasons.append("DESTINATION_BOX_UNAVAILABLE")
        deadline_valid = False
        if isinstance(deadline_utc, str) and deadline_utc:
            try:
                deadline_valid = datetime.fromisoformat(deadline_utc.replace("Z", "+00:00")).tzinfo is not None
            except ValueError:
                deadline_valid = False
        if not deadline_valid:
            reasons.append("JOB_DEADLINE_UNAVAILABLE")
        plc_identity = deepcopy(plc_identity or {})
        for key in ("epoch", "lease", "sequence"):
            if type(plc_identity.get(key)) is not int or plc_identity[key] <= 0:
                reasons.append("PLC_" + key.upper() + "_UNAVAILABLE")

        # Synthetic coordinates may only come from an explicitly labeled test fixture.
        mode = "SHADOW_SIMULATION" if synthetic_fixture else "DRY_RUN_SHADOW"
        if synthetic_fixture and candidate.get("source") != "SIMULATED_TEST":
            reasons.append("SYNTHETIC_FIXTURE_SOURCE_MISMATCH")
        valid = not reasons
        core = dict(
            schema_version=SCHEMA_VERSION, mode=mode,
            motion_job_id=motion_job_id(candidate), candidate_job_id=candidate.get("job_id"),
            object_uid=identity["object_uid"], vision_session_id=identity["vision_session_id"],
            tracking_generation=identity["tracking_generation"], frame_id=candidate.get("frame_id"),
            capture_timestamp=deepcopy(candidate.get("capture_time")),
            detection_source=candidate.get("source"), raw_yolo_class=candidate.get("raw_yolo_class"),
            quality=dict(status=quality.get("quality_label", "NOT_EVALUATED"),
                         class_code=quality.get("class_code"),
                         valid=quality.get("quality_valid") is True,
                         recipe_revision=quality.get("recipe_revision"),
                         recipe_approval_status=quality.get("recipe_approval_status")),
            executor_route=deepcopy(route),
            calibration=dict(identity=target.get("calibration_id"),
                             version=target.get("calibration_version"),
                             status=target.get("calibration_status", "UNKNOWN"),
                             valid=target.get("calibration_valid") is True),
            target=dict(coordinate_frame_id=coordinate_frame, x_mm=xyz[0] if xyz else None,
                        y_mm=xyz[1] if xyz else None, z_mm=xyz[2] if xyz else None,
                        valid=target.get("target_valid") is True),
            tcp_tool_revision=tcp_tool_revision,
            destination_box=(route.get("route") if route.get("valid") else destination_box),
            deadline_utc=deadline_utc,
            encoder=dict(count_at_capture=conveyor.get("encoder_count_at_capture"),
                         epoch=conveyor.get("encoder_epoch"),
                         synchronized=conveyor.get("encoder_snapshot_valid") is True),
            plc=dict(epoch=plc_identity.get("epoch"), lease=plc_identity.get("lease"),
                     sequence=plc_identity.get("sequence"), readiness=plc.get("readiness"),
                     wire_crc32=plc_identity.get("crc32"),
                     wire_contract_status=("AVAILABLE" if plc_identity.get("crc32") is not None
                                           else "CONTRACT_PENDING"),
                     executor_contract_version=executor.get("version"),
                     executor_build_id=executor.get("build_id"),
                     class_mapping_revision=CLASS_MAPPING_REVISION),
            validation=dict(valid=valid, reasons=list(dict.fromkeys(reasons))),
            lifecycle_state="VALIDATED" if valid else "REJECTED",
            integration_state=("SHADOW_READY" if valid else "WAITING_FOR_PLC_EXECUTOR"
                               if "PLC_EXECUTOR_CONTRACT_NOT_APPROVED" in reasons
                               else "BLOCKED_VALIDATION"),
            receipt_ack_status="NOT_SENT", execution_status="NOT_STARTED",
            completion_status="UNKNOWN", pick_place_confirmed=False,
            plc_write_enabled=False, plc_write_performed=False,
            motion_command_created=False, motion_performed=False,
            production_dispatch_enabled=False, source2_enabled=False,
            automatic_resend=False,
            created_at_utc=(candidate.get("clock_provenance", {}).get("processing_timestamp_utc")
                            or _utc()))
        integrity = sha256(_canonical(core).encode()).hexdigest()
        core["payload_integrity"] = dict(algorithm="SHA256", digest=integrity,
                                          covers="MOTION_JOB_WITHOUT_PAYLOAD_INTEGRITY")
        return core


class MotionLifecycleLedger:
    """Append-only shadow lifecycle with restart/dedup and uncertain recovery."""

    def __init__(self, path, *, clock_ns=time.time_ns, persist=True):
        self.path, self.clock_ns, self.persist = Path(path), clock_ns, bool(persist)
        if self.persist:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.events, self.current, self.payloads = [], {}, {}
        previous = "0" * 64
        if self.persist and self.path.exists():
            for index, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError("Motion lifecycle ledger has a partial JSONL record") from exc
                digest = row.pop("event_hash", None)
                if (row.get("event_index") != index or row.get("previous_hash") != previous
                        or sha256(_canonical(row).encode()).hexdigest() != digest):
                    raise ValueError("Motion lifecycle ledger is truncated, reordered, or modified")
                row["event_hash"] = digest; self.events.append(row); previous = digest
                self.current[row["motion_job_id"]] = row["state"]
                if row["event"] == "MOTION_JOB_CREATED":
                    self.payloads[row["motion_job_id"]] = row["payload_sha256"]
        self._last_hash = previous

    def _append(self, job_id, state, event, **details):
        if state not in STATES or state not in TRANSITIONS.get(self.current.get(job_id), set()):
            raise ValueError(f"Invalid motion lifecycle transition {self.current.get(job_id)}->{state}")
        row = dict(schema_version=LIFECYCLE_VERSION, event_index=len(self.events) + 1,
                   timestamp_ns=self.clock_ns(), motion_job_id=job_id,
                   previous_state=self.current.get(job_id), state=state, event=event,
                   previous_hash=self._last_hash, **deepcopy(details))
        row["event_hash"] = sha256(_canonical(row).encode()).hexdigest()
        if self.persist:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(_canonical(row) + "\n"); stream.flush(); os.fsync(stream.fileno())
        self.events.append(row); self.current[job_id] = state; self._last_hash = row["event_hash"]
        return deepcopy(row)

    def register(self, job):
        if job.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("Unsupported Motion Job schema")
        job_id = job.get("motion_job_id")
        digest = sha256(_canonical(job).encode()).hexdigest()
        if job_id in self.payloads:
            if self.payloads[job_id] != digest:
                raise ValueError("Same Motion Job identity has conflicting immutable payload")
            return dict(status="DUPLICATE_MOTION_JOB", state=self.current[job_id])
        self._append(job_id, "CREATED", "MOTION_JOB_CREATED", payload_sha256=digest,
                     mode=job.get("mode"), source=job.get("detection_source"))
        self.payloads[job_id] = digest
        state = "VALIDATED" if job.get("validation", {}).get("valid") is True else "REJECTED"
        self._append(job_id, state, "SHADOW_VALIDATION_COMPLETED",
                     reasons=job.get("validation", {}).get("reasons", []),
                     plc_write_performed=False, motion_performed=False)
        return dict(status="MOTION_JOB_" + state, state=state)

    def record_simulated(self, job, state, *, evidence, event_name=None):
        if job.get("mode") != "SHADOW_SIMULATION" or job.get("detection_source") != "SIMULATED_TEST":
            raise PermissionError("Lifecycle simulation accepts SIMULATED_TEST fixtures only")
        job_id = job["motion_job_id"]
        if job_id not in self.payloads:
            self.register(job)
        if state in ("RECEIVED", "ACCEPTED", "EXECUTING", "HOLD", "DONE", "FAULT"):
            expected = job["plc"]
            actual = (evidence or {}).get("correlation", {})
            if any(actual.get(key) != expected.get(key) for key in ("epoch", "lease", "sequence")):
                raise ValueError("Lifecycle evidence does not correlate to Motion Job PLC identity")
        if state == "DONE":
            if ((evidence or {}).get("motion_done") is not True
                    or (evidence or {}).get("pick_place_confirmed") is not True):
                raise ValueError("DONE requires identity-bound motion and pick/place completion evidence")
        if state == "ACCEPTED" and (evidence or {}).get("ack_valid") is not True:
            raise ValueError("ACCEPTED requires a valid receipt ACK; it still is not DONE")
        return self._append(job_id, state, event_name or "SIMULATED_" + state,
                            evidence=deepcopy(evidence), automatic_resend=False,
                            plc_write_performed=False, motion_performed=False)

    def record_test_event(self, job, event, *, evidence=None):
        """Record v3 mock lifecycle labels without granting a production path."""
        mapping = {"ACCEPTED_TEST": "ACCEPTED", "EXECUTING_TEST": "EXECUTING",
                   "HOLD_TEST": "HOLD", "DONE_TEST": "DONE",
                   "FAULT_TEST": "FAULT", "UNCERTAIN_TEST": "UNCERTAIN"}
        if event not in mapping:
            raise ValueError("Unsupported AUTO Executor v3 test event")
        state = mapping[event]
        return self.record_simulated(job, state, evidence=evidence or {}, event_name=event)

    def record_boot_hold(self, job, executor_status):
        """Persist fail-closed restart handling without clearing or replaying a job."""
        job_id = job["motion_job_id"]
        if job_id not in self.payloads:
            self.register(job)
        if (executor_status or {}).get("recovery_action") != "NEEDS_RECONCILIATION":
            raise ValueError("Executor status does not prove PLC_BOOT_HOLD_310")
        current = self.current[job_id]
        state = ("BLOCKED_NOT_READY" if current == "VALIDATED"
                 else "NEEDS_RECONCILIATION"
                 if current in ("ACCEPTED", "EXECUTING", "HOLD", "UNCERTAIN")
                 else None)
        if state is None:
            raise ValueError(f"Boot hold cannot be applied from {current}")
        return self._append(job_id, state, "PLC_BOOT_HOLD_310",
            evidence=deepcopy(executor_status), automatic_resend=False,
            plc_write_performed=False, motion_performed=False)
