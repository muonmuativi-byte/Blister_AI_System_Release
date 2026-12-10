"""Local authenticated operator boundary for one-job production authority.

These endpoints change only the PC-side authority record.  They never open an
MC socket and never write a PLC device.  The sole writer must independently
consume and revalidate this record immediately before any transaction.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from backend.auth import require_manager, require_user
from core.settings import ROOT
from database.auth import Session
from gateway.job_gateway import (CommissioningBitOwner, MailboxWriterOwner,
                                 OneJobProductionSender)
from gateway.plc.mc_udp import MCReadError, MCMailboxUDPExchange
from gateway.plc.production_authority import (AuthorityAudit, LOCAL_WRITE_MODE,
    allocate_epoch_bootstrap_identity, epoch_bootstrap_audit_state,
    evaluate_authority, journal_head, legacy_sequence1_evidence,
    read_reconciliation_snapshot, reconcile_empty, reconcile_partial_bootstrap,
    reconcile_receiver_rejection, recovery_audit_state,
    rejected_static_recovery_audit, rejected_static_withdrawal_resume_audit,
    reserve_production_sequence, static_state125_closure_audit,
    validate_static_state125_snapshot)
from gateway.plc.result_mailbox import encode_production_record


RUNTIME = ROOT / ".runtime"
LAUNCHER_STATE = RUNTIME / "system_launcher" / "active.json"
CANONICAL_STATUS = RUNTIME / "canonical_runtime" / "active_status.json"
CONTROL_STATE = RUNTIME / "production_control" / "authority.json"
AUDIT_PATH = RUNTIME / "production_control" / "authority_audit.jsonl"
WRITER_LOCK = RUNTIME / "production_control" / "mailbox_writer.lock"
LEGACY_SEQUENCE1 = RUNTIME / "mailbox_v2_test" / "one_real_transaction_ledger.jsonl"
PLC_ENDPOINT = ("192.168.0.10", 5040)
router = APIRouter(prefix="/production-control")


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _write_atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _bootstrap_live_readback(launcher, bootstrap, *, now=None):
    """Correlate a durable commit with the current canonical PLC session."""
    status = _read(CANONICAL_STATUS) or {}
    plc = status.get("plc") or {}
    snapshot = plc.get("reconciliation") or {}
    generated = None
    try:
        generated = datetime.fromisoformat(str(status.get("generated_at_utc", ""))
                                            .replace("Z", "+00:00"))
    except (TypeError, ValueError):
        pass
    now = now or datetime.now(timezone.utc)
    age_s = ((now - generated.astimezone(timezone.utc)).total_seconds()
             if generated is not None else None)
    bits = snapshot.get("commissioning_bits") or {}
    reasons = []
    if launcher.get("status") != "RUNNING" or launcher.get("reason") != "AUTHORITATIVE_HEALTH_READY":
        reasons.append("LAUNCHER_NOT_AUTHORITATIVE_RUNNING")
    if (not launcher.get("canonical_runtime_session_id")
            or status.get("runtime_session_id") != launcher.get("canonical_runtime_session_id")):
        reasons.append("CANONICAL_SESSION_MISMATCH")
    if status.get("state") != "RUNNING" or plc.get("status") != "CONNECTED":
        reasons.append("CANONICAL_OR_PLC_NOT_RUNNING")
    if age_s is None or age_s < 0 or age_s > 5:
        reasons.append("PLC_READBACK_STALE")
    if snapshot.get("coherent") is not True or snapshot.get("stale") is True:
        reasons.append("PLC_SNAPSHOT_NOT_COHERENT_FRESH")
    if (bootstrap.get("state") != "COMMITTED"
            or snapshot.get("epoch") != bootstrap.get("epoch")
            or snapshot.get("lease") in (None, 0, 0xffffffff)):
        reasons.append("DURABLE_BOOTSTRAP_NOT_CURRENT_PLC_IDENTITY")
    if snapshot.get("bridge_words", [])[:3] != [0, 0, 0] or bits.get("m896") is not False:
        reasons.append("PLC_BOOT_HOLD_ACTIVE")
    if any(snapshot.get(key) for key in
           ("active_identity", "queue_identity", "quarantine_identity", "terminal_identity")):
        reasons.append("PLC_IDENTITY_NOT_EMPTY")
    common_current = (launcher.get("status") == "RUNNING"
        and launcher.get("reason") == "AUTHORITATIVE_HEALTH_READY"
        and launcher.get("canonical_runtime_session_id")
        and status.get("runtime_session_id") == launcher.get("canonical_runtime_session_id")
        and status.get("state") == "RUNNING" and plc.get("status") == "CONNECTED"
        and age_s is not None and 0 <= age_s <= 5
        and snapshot.get("coherent") is True and snapshot.get("stale") is not True)
    executor = snapshot.get("executor") or {}
    bridge_timeouts = snapshot.get("bridge_timeouts") or []
    resume_candidate = bool(common_current
        and bootstrap.get("state") in ("NOT_ATTEMPTED", "COMMITTED")
        and snapshot.get("lease") == 0
        and snapshot.get("bridge_words", [])[:7] == [900, 900, 310, 0, 0, 0, 1]
        and bits.get("m896") is True and bits.get("m892") is False
        and bits.get("m897") is False and bits.get("m410") is False
        and snapshot.get("d200") == 10 and snapshot.get("d270") == 0
        and executor.get("snapshot_valid") is True
        and executor.get("executor_state") == 0
        and len(bridge_timeouts) >= 2
        and all(isinstance(value, int) and value > 0
                for value in bridge_timeouts[:2])
        and snapshot.get("accepted_count") == 0
        and snapshot.get("history_high_water") == 0
        and snapshot.get("ack_words") == [0] * 16
        and not any(snapshot.get(key) for key in
            ("active_identity", "queue_identity", "quarantine_identity", "terminal_identity"))
        and ((snapshot.get("epoch") == 0 and bootstrap.get("state") == "NOT_ATTEMPTED")
             or (bootstrap.get("state") == "COMMITTED"
                 and snapshot.get("epoch") == bootstrap.get("epoch")
                 and snapshot.get("epoch") not in (None, 0, 0xffffffff))))
    return dict(verified=not reasons, reasons=reasons, age_seconds=age_s,
                resume_candidate=resume_candidate,
                epoch=snapshot.get("epoch"), lease=snapshot.get("lease"),
                runtime_session_id=status.get("runtime_session_id"))


def _unresolved_static_jobs(grant, audit):
    """Return durable transaction identities that still block Epoch bootstrap."""
    if not isinstance(grant, dict) or grant.get("authority_kind") != "STATIC_COMMISSIONING":
        return ()
    job_id = grant.get("job_id") or "STATIC_JOB_ID_MISSING"
    expected_identity = (grant.get("outcome") or {}).get("transaction_identity")
    marker = expected_identity or job_id
    active_attempt = (grant.get("attempt_started") is True
        or grant.get("consumed") is True
        or grant.get("revoked") is not True)
    if not isinstance(audit, AuthorityAudit):
        return (marker,) if active_attempt else ()
    pending = set()
    matching_terminal = []
    for row in audit.rows:
        details = row.get("details") or {}
        identity = details.get("transaction_identity")
        if row.get("event") == "PRODUCTION_TX_PREPARED" and identity:
            pending.add(identity)
        if row.get("event") == "PRODUCTION_TX_RECONCILED_REJECTED" and identity:
            pending.discard(identity)
            if identity == expected_identity:
                matching_terminal.append(row)
    reconciliation = grant.get("reconciliation") or {}
    expected_from_grant = (f"{grant.get('epoch')}:{grant.get('lease')}:"
                           f"{grant.get('sequence')}:{job_id}")
    terminal_valid = (grant.get("consumed") is True
        and grant.get("reconciled") is True and grant.get("revoked") is True
        and isinstance(expected_identity, str) and expected_identity == expected_from_grant
        and len(matching_terminal) == 1
        and matching_terminal[0].get("event_hash") == grant.get("reconciliation_event_hash")
        and (matching_terminal[0].get("details") or {}).get("transaction_identity")
            == expected_identity
        and (matching_terminal[0].get("details") or {}).get("sequence")
            == grant.get("sequence")
        and (matching_terminal[0].get("details") or {}).get("epoch") == grant.get("epoch")
        and (matching_terminal[0].get("details") or {}).get("lease") == grant.get("lease")
        and (matching_terminal[0].get("details") or {}).get("state")
            == "REJECTED_BY_PLC_RECEIVER"
        and (matching_terminal[0].get("details") or {}).get("allowed") is True
        and all((matching_terminal[0].get("details") or {}).get(name) == "NOT_CLAIMED"
                for name in ("physical_done", "motion_done", "job_done"))
        and reconciliation.get("transaction_identity") == expected_identity
        and reconciliation.get("state") == "REJECTED_BY_PLC_RECEIVER"
        and reconciliation.get("allowed") is True
        and all(reconciliation.get(name) == "NOT_CLAIMED"
                for name in ("physical_done", "motion_done", "job_done")))
    if active_attempt and not terminal_valid:
        pending.add(marker)
    return tuple(sorted(pending))


def _local(request):
    host = request.client.host if request.client else None
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "Production control is local-console only")


def status_value():
    launcher = _read(LAUNCHER_STATE) or {}
    grant = _read(CONTROL_STATE) or {}
    capable = (launcher.get("status") == "RUNNING"
               and launcher.get("reason") == "AUTHORITATIVE_HEALTH_READY"
               and launcher.get("mode") == LOCAL_WRITE_MODE
               and launcher.get("local_only") is True
               and (launcher.get("safety") or {}).get("production_authority_capable") is True)
    expires = None
    try:
        expires = datetime.fromisoformat(str(grant.get("expires_at_utc", "")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        pass
    grant_valid = bool(grant.get("grant_id") and grant.get("job_id")
        and grant.get("operator_session_id") and grant.get("launcher_session_id")
        and grant.get("launcher_session_id") == launcher.get("session_id")
        and grant.get("revoked") in (True, False)
        and grant.get("consumed") in (True, False)
        and expires is not None and expires > datetime.now(timezone.utc))
    visible_grant = grant if capable and grant_valid else None
    last_event = None
    recovery = dict(state="AUDIT_UNAVAILABLE", retry_prohibited=True)
    bootstrap = dict(state="AUDIT_UNAVAILABLE", retry_prohibited=True)
    rejected_recovery = dict(state="AUDIT_UNAVAILABLE", available=False)
    terminal_closure = dict(state="AUDIT_UNAVAILABLE", available=False)
    try:
        rows = AuthorityAudit(AUDIT_PATH).rows
        recovery = recovery_audit_state(rows)
        bootstrap = epoch_bootstrap_audit_state(rows)
        if grant.get("authority_kind") == "STATIC_COMMISSIONING" and grant.get("consumed") is True:
            proof = rejected_static_recovery_audit(rows, grant)
            resume = rejected_static_withdrawal_resume_audit(rows, grant)
            state = ("RECONCILED" if grant.get("reconciled") is True
                else "AVAILABLE" if proof["eligible"]
                else "RESUME_AVAILABLE" if resume["eligible"] else "BLOCKED")
            rejected_recovery = dict(state=state,
                available=bool(capable and proof["eligible"]),
                resume_available=bool(capable and resume["eligible"]),
                job_id=grant.get("job_id"), sequence=grant.get("sequence"),
                physical_done="NOT_CLAIMED",
                conflicts=(resume["conflicts"] if state == "BLOCKED" else []))
            closure = static_state125_closure_audit(rows, grant)
            same_launcher = (grant.get("launcher_session_id")
                             == launcher.get("session_id"))
            closure_conflicts = list(closure["conflicts"])
            if closure["eligible"] and not capable:
                closure_conflicts.append("LAUNCHER_NOT_AUTHORITATIVE_READY")
            terminal_closure = dict(
                state=("RECONCILED" if grant.get("reconciled") is True
                       else "AVAILABLE" if closure["eligible"] and capable
                       else "BLOCKED"),
                available=bool(capable and closure["eligible"]),
                job_id=grant.get("job_id"), sequence=grant.get("sequence"),
                cross_launcher=not same_launcher,
                historical_launcher_session_id=grant.get("launcher_session_id"),
                current_launcher_session_id=launcher.get("session_id"),
                expired=bool(expires is not None
                             and expires <= datetime.now(timezone.utc)),
                physical_done="NOT_CLAIMED",
                conflicts=closure_conflicts)
        if isinstance(rows, list) and rows:
            last_event = {key: rows[-1].get(key)
                          for key in ("event", "timestamp_utc", "event_index")}
    except (OSError, ValueError, json.JSONDecodeError):
        last_event = dict(event="AUDIT_INTEGRITY_ERROR")
    bootstrap_live = _bootstrap_live_readback(launcher, bootstrap)
    return dict(schema_version="production-control-status/v1",
                launcher_mode=launcher.get("mode", "NOT_RUNNING"),
                machine_id=launcher.get("machine_id"), local_only=launcher.get("local_only"),
                authority_capable=capable, grant=visible_grant,
                rejected_static_recovery=rejected_recovery,
                static_terminal_closure=terminal_closure,
                recovery_owner="IMPLEMENTED_FAIL_CLOSED",
                recovery_state=recovery["state"],
                recovery_retry_prohibited=recovery["retry_prohibited"],
                epoch_bootstrap_state=bootstrap["state"],
                epoch_bootstrap_retry_prohibited=bootstrap["retry_prohibited"],
                epoch_bootstrap_live_verified=bootstrap_live["verified"],
                epoch_bootstrap_resume_candidate=bootstrap_live["resume_candidate"],
                epoch_bootstrap_live_reasons=bootstrap_live["reasons"],
                last_commissioning_event=last_event,
                read=True, write_authorized=False, motion_permitted=False,
                reason=("STATIC_STATE125_CLOSURE_REQUIRED"
                        if terminal_closure.get("available") is True
                        else "STATIC_STATE125_CLOSURE_LAUNCHER_NOT_READY"
                        if (terminal_closure.get("job_id")
                            and terminal_closure.get("conflicts")
                            == ["LAUNCHER_NOT_AUTHORITATIVE_READY"])
                        else "REJECTED_STATIC_WITHDRAWAL_RESUME_REQUIRED"
                        if rejected_recovery.get("resume_available") is True
                        else "REJECTED_STATIC_RECONCILIATION_REQUIRED"
                        if rejected_recovery.get("available") is True
                        else "EPOCH_BOOTSTRAP_COMMITTED" if bootstrap_live["verified"]
                        else "EPOCH_BOOTSTRAP_AUDIT_COMMITTED_READBACK_REQUIRED"
                        if bootstrap["state"] == "COMMITTED"
                        else "EPOCH_BOOTSTRAP_" + bootstrap["state"]
                        if bootstrap["state"] not in ("NOT_ATTEMPTED", "AUDIT_UNAVAILABLE")
                        else "RECOVERY_" + recovery["state"] if recovery["retry_prohibited"]
                        else "INVALID_OR_EXPIRED_GRANT" if capable and grant and not grant_valid
                        else "AWAITING_SINGLE_WRITER_REVALIDATION" if capable and visible_grant
                        else "NO_ACTIVE_OPERATOR_GRANT" if capable
                        else "LAUNCHER_NOT_LOCAL_WRITE_CAPABLE"))


class GrantRequest(BaseModel):
    machine_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    job_id: UUID
    motion_permitted: bool
    confirmation: str = Field(min_length=1, max_length=80)


class BootRecoveryRequest(BaseModel):
    machine_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    confirmation: str = Field(min_length=1, max_length=80)
    legacy_attestation: str = Field(min_length=1, max_length=100)


class EpochBootstrapRequest(BaseModel):
    machine_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    confirmation: str = Field(min_length=1, max_length=100)


class StaticAuthorizeRequest(BaseModel):
    machine_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    confirmation: str = Field(min_length=1, max_length=80)
    physical_confirmation: str = Field(min_length=1, max_length=100)
    qd75_confirmation: str = Field(min_length=1, max_length=100)
    safety_confirmation: str = Field(min_length=1, max_length=100)
    static_route_confirmation: str = Field(min_length=1, max_length=100)


class StaticActionRequest(BaseModel):
    confirmation: str = Field(min_length=1, max_length=100)


class StaticCancelRequest(BaseModel):
    machine_id: str = Field(min_length=3, max_length=64,
                            pattern=r"^[A-Za-z0-9_.-]+$")
    job_id: UUID
    confirmation: str = Field(min_length=1, max_length=100)


class RejectedStaticRecoveryRequest(BaseModel):
    machine_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    job_id: UUID
    confirmation: str = Field(min_length=1, max_length=100)


@router.get("/status", dependencies=[Depends(require_user)])
def production_status():
    return status_value()


@router.post("/authorize")
def authorize_one_job(data: GrantRequest, request: Request,
                      session: Annotated[Session, Depends(require_manager)]):
    _local(request)
    launcher = _read(LAUNCHER_STATE) or {}
    if (launcher.get("mode") != LOCAL_WRITE_MODE or launcher.get("local_only") is not True
            or (launcher.get("safety") or {}).get("production_authority_capable") is not True):
        raise HTTPException(409, "Launcher lacks local one-job capability")
    if launcher.get("machine_id") != data.machine_id:
        raise HTTPException(409, "Machine identity mismatch")
    if data.confirmation != "AUTHORIZE ONE PRODUCTION JOB":
        raise HTTPException(422, "Exact one-job confirmation required")
    current = _read(CONTROL_STATE)
    if current and current.get("revoked") is False and current.get("consumed") is False:
        raise HTTPException(409, "An unconsumed one-job grant already exists")
    if (current and current.get("authority_kind") == "STATIC_COMMISSIONING"
            and current.get("consumed") is True and current.get("reconciled") is not True):
        raise HTTPException(409, "Prior static Job still requires State125 reconciliation")
    grant = dict(schema_version="plc-production-grant/v1", grant_id=str(uuid4()),
                 machine_id=data.machine_id, job_id=str(data.job_id), one_job=True,
                 motion_permitted=data.motion_permitted, operator_id=str(session.user_id),
                 operator_name=session.username, operator_role=session.role,
                 operator_session_id=str(session.id),
                 launcher_session_id=launcher.get("session_id"),
                 issued_at_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                 expires_at_utc=min(datetime.now(timezone.utc) + timedelta(minutes=10),
                                    session.expires_at.astimezone(timezone.utc)).isoformat().replace("+00:00", "Z"),
                 revoked=False, consumed=False)
    row = AuthorityAudit(AUDIT_PATH).append("ONE_JOB_AUTHORIZED",
        actor_id=str(session.user_id), actor_name=session.username,
        details={key: grant[key] for key in ("grant_id", "machine_id", "job_id",
                                             "motion_permitted")})
    grant["audit_event_hash"] = row["event_hash"]
    _write_atomic(CONTROL_STATE, grant)
    return {**status_value(), "grant": grant}


def _require_capable_launcher(machine_id=None):
    launcher = _read(LAUNCHER_STATE) or {}
    if (launcher.get("status") != "RUNNING"
            or launcher.get("reason") != "AUTHORITATIVE_HEALTH_READY"
            or launcher.get("mode") != LOCAL_WRITE_MODE or launcher.get("local_only") is not True
            or (launcher.get("safety") or {}).get("production_authority_capable") is not True):
        raise HTTPException(409, "Launcher lacks local one-job capability")
    if machine_id is not None and launcher.get("machine_id") != machine_id:
        raise HTTPException(409, "Machine identity mismatch")
    return launcher


def _operator_grant(session, launcher, *, job_id, authority_kind, expires_minutes=10):
    return dict(schema_version="plc-production-grant/v1", grant_id=str(uuid4()),
        machine_id=launcher.get("machine_id"), job_id=str(job_id), one_job=True,
        authority_kind=authority_kind, motion_permitted=True,
        operator_id=str(session.user_id), operator_name=session.username,
        operator_role=session.role, operator_session_id=str(session.id),
        launcher_session_id=launcher.get("session_id"),
        issued_at_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        expires_at_utc=min(datetime.now(timezone.utc) + timedelta(minutes=expires_minutes),
                           session.expires_at.astimezone(timezone.utc)).isoformat().replace("+00:00", "Z"),
        revoked=False, consumed=False)


def _exchange():
    return MCMailboxUDPExchange(*PLC_ENDPOINT, timeout_seconds=1.0)


@router.post("/recover-boot-hold")
def recover_boot_hold(data: BootRecoveryRequest, request: Request,
                      session: Annotated[Session, Depends(require_manager)]):
    """One bounded EMPTY_RECONCILED request; never retries an uncertain write."""
    _local(request)
    launcher = _require_capable_launcher(data.machine_id)
    if data.confirmation != "RECOVER BOOT HOLD 310 EMPTY":
        raise HTTPException(422, "Exact recovery confirmation required")
    if data.legacy_attestation != "SEQUENCE 1 ACCEPTED TEST NO PHYSICAL DONE":
        raise HTTPException(422, "Exact legacy TEST attestation required")
    audit = AuthorityAudit(AUDIT_PATH)
    recovery = recovery_audit_state(audit.rows)
    if recovery["retry_prohibited"]:
        raise HTTPException(409, "Recovery retry prohibited: " + recovery["state"])
    legacy = legacy_sequence1_evidence(LEGACY_SEQUENCE1)
    if legacy.get("valid") is not True:
        raise HTTPException(409, "Legacy Sequence 1 evidence is invalid")
    current = _read(CONTROL_STATE)
    if current and current.get("revoked") is False and current.get("consumed") is False:
        raise HTTPException(409, "Revoke the unconsumed one-job grant before recovery")
    grant = _operator_grant(session, launcher, job_id="BOOT-HOLD-310",
                            authority_kind="BOOT_HOLD_RECOVERY", expires_minutes=2)
    audit.append("LEGACY_TEST_EVIDENCE_LINKED", actor_id=grant["operator_id"],
        actor_name=grant["operator_name"], details=legacy)
    audit.append("LEGACY_TEST_RECONCILIATION_ATTESTED", actor_id=grant["operator_id"],
        actor_name=grant["operator_name"], details=dict(sequence=1,
            decision="ACCEPTED_TEST_NO_PHYSICAL_DONE", legacy_sha256=legacy["legacy_sha256"]))
    proof = journal_head(AUDIT_PATH)
    exchange = _exchange()
    snapshot = read_reconciliation_snapshot(exchange)
    preflight = reconcile_empty(plc_snapshot=snapshot,
        lifecycle_states=["LEGACY_ACCEPTED_TEST_RECONCILED"], journal_proof=proof,
        operator=dict(role=session.role, id=str(session.user_id)))
    if preflight.get("allowed") is not True:
        audit.append("RECOVERY_BLOCKED_PREFLIGHT", actor_id=grant["operator_id"],
            actor_name=grant["operator_name"], details=dict(conflicts=preflight["conflicts"]))
        raise HTTPException(409, "Recovery preflight blocked: " + ",".join(preflight["conflicts"]))
    with MailboxWriterOwner(WRITER_LOCK) as owner:
        result = CommissioningBitOwner(exchange, owner, audit).recover_boot_hold(preflight, grant)
    return dict(status=result, preflight=preflight,
                plc_write_performed=result.get("state") == "RECOVERY_COMMITTED")


@router.post("/epoch-bootstrap-resume")
def epoch_bootstrap_resume(data: EpochBootstrapRequest, request: Request,
        session: Annotated[Session, Depends(require_manager)]):
    """One bounded resume transaction for the observed partial recovery state."""
    _local(request)
    launcher = _require_capable_launcher(data.machine_id)
    if data.confirmation != "RESUME EPOCH BOOTSTRAP ONCE":
        raise HTTPException(422, "Exact Epoch bootstrap confirmation required")
    audit = AuthorityAudit(AUDIT_PATH)
    recovery = recovery_audit_state(audit.rows)
    if recovery["state"] != "PARTIAL_UNRESOLVED":
        raise HTTPException(409, "Epoch bootstrap requires RECOVERY_PARTIAL_OBSERVED")
    bootstrap = epoch_bootstrap_audit_state(audit.rows)
    if bootstrap["state"] not in ("NOT_ATTEMPTED", "COMMITTED"):
        raise HTTPException(409, "Epoch bootstrap retry prohibited: " + bootstrap["state"])
    legacy = legacy_sequence1_evidence(LEGACY_SEQUENCE1)
    if legacy.get("valid") is not True:
        raise HTTPException(409, "Legacy Sequence 1 evidence is invalid")
    current = _read(CONTROL_STATE)
    if current and current.get("revoked") is False and current.get("consumed") is False:
        raise HTTPException(409, "Revoke the unconsumed one-job grant before Epoch bootstrap")
    grant = _operator_grant(session, launcher, job_id="EPOCH-BOOTSTRAP-RESUME",
                            authority_kind="EPOCH_BOOTSTRAP_RESUME", expires_minutes=2)
    exchange = _exchange()
    with MailboxWriterOwner(WRITER_LOCK) as owner:
        try:
            snapshot = read_reconciliation_snapshot(exchange)
        except (MCReadError, OSError, ValueError, KeyError, TypeError) as exc:
            details = dict(code="EPOCH_BOOTSTRAP_PREFLIGHT_READ_FAILED",
                message=str(exc), error_type=type(exc).__name__,
                plc_write_attempted=False, identity_allocated=False,
                automatic_retry=False)
            audit.append("EPOCH_BOOTSTRAP_BLOCKED_PREFLIGHT",
                actor_id=grant["operator_id"], actor_name=grant["operator_name"],
                details=details)
            raise HTTPException(status_code=503, detail=details) from exc
        preflight = reconcile_partial_bootstrap(plc_snapshot=snapshot,
            recovery_state=recovery["state"], journal_proof=journal_head(AUDIT_PATH),
            operator=dict(role=session.role, id=str(session.user_id)),
            previous_bootstrap=bootstrap,
            unresolved_jobs=_unresolved_static_jobs(current, audit))
        if preflight.get("allowed") is not True:
            audit.append("EPOCH_BOOTSTRAP_BLOCKED_PREFLIGHT",
                actor_id=grant["operator_id"], actor_name=grant["operator_name"],
                details=dict(conflicts=preflight["conflicts"]))
            raise HTTPException(409, "Epoch bootstrap preflight blocked: " +
                                ",".join(preflight["conflicts"]))
        identity = allocate_epoch_bootstrap_identity(audit, grant,
            retired_epochs=(legacy.get("epoch"), bootstrap.get("epoch")),
            predecessor_epoch=preflight["evidence"]["predecessor_epoch"])
        result = CommissioningBitOwner(exchange, owner, audit).bootstrap_epoch_resume(
            preflight, grant, identity)
    return dict(status=result, preflight=preflight,
                plc_write_attempted=int(result.get("write_attempt_count") or 0) > 0,
                bootstrap_committed=result.get("state") == "EPOCH_BOOTSTRAP_COMMITTED",
                automatic_retry=False)


@router.post("/static-authorize")
def authorize_static_commissioning(data: StaticAuthorizeRequest, request: Request,
        session: Annotated[Session, Depends(require_manager)]):
    """Create one truthful taught-point identity; this endpoint performs no PLC I/O."""
    _local(request)
    launcher = _require_capable_launcher(data.machine_id)
    if data.confirmation != "AUTHORIZE ONE STATIC MOTION JOB":
        raise HTTPException(422, "Exact static one-job confirmation required")
    if data.physical_confirmation != "NO BLISTER UNDER TOOL AND AREA CLEAR":
        raise HTTPException(422, "Exact physical-area confirmation required")
    if data.qd75_confirmation != "QD75 NATIVE INTERFACE APPROVED":
        raise HTTPException(422, "Exact QD75 commissioning confirmation required")
    if data.safety_confirmation != "AUTO SAFETY HANDSHAKE APPROVED":
        raise HTTPException(422, "Exact AUTO safety confirmation required")
    if data.static_route_confirmation != "STATIC CLASS 2 DATA 5 6 5 APPROVED":
        raise HTTPException(422, "Exact Static Class 2 route confirmation required")
    audit_rows = AuthorityAudit(AUDIT_PATH).rows
    recovery = recovery_audit_state(audit_rows)
    bootstrap = epoch_bootstrap_audit_state(audit_rows)
    live_bootstrap = _bootstrap_live_readback(launcher, bootstrap)
    if bootstrap["state"] != "COMMITTED" or live_bootstrap["verified"] is not True:
        raise HTTPException(409, "Static commissioning blocked: recovery " +
                            recovery["state"] + ", Epoch bootstrap " + bootstrap["state"] +
                            ", live readback " + ",".join(live_bootstrap["reasons"]))
    current = _read(CONTROL_STATE)
    if current and current.get("revoked") is False and current.get("consumed") is False:
        raise HTTPException(409, "An unconsumed one-job grant already exists")
    if (current and current.get("authority_kind") == "STATIC_COMMISSIONING"
            and current.get("consumed") is True and current.get("reconciled") is not True):
        raise HTTPException(409, "Prior static Job still requires State125 reconciliation")
    job_id = uuid4()
    grant = _operator_grant(session, launcher, job_id=job_id,
                            authority_kind="STATIC_COMMISSIONING")
    record = dict(job_id=str(job_id), source_mode="STATIC_COMMISSIONING",
        commissioning_mode="MOTION_ONLY_TAUGHT_POINT", production_mode=True,
        quality_valid=False, recipe_approval_status="NOT_REQUIRED",
        source2_contract_approved=True, static_contract_approved=True,
        executor_class_code=2, reason_code=1105, encoder_at_capture=None,
        commissioning_session_id=str(uuid4()), commissioning_generation=str(uuid4()),
        commissioning_job_uid=str(uuid4()), handoff_timestamp_ns=0,
        pocket_ok=None, pocket_empty=None, pocket_wrong=None, validity_flags=0,
        board_x_micrometre=None, board_y_micrometre=None,
        machine_x_micrometre=None, machine_y_micrometre=None,
        calibration_status_code=0, time_sync_status_code=0)
    # Pure validation before durable authorization; no socket is opened.
    encode_production_record(record, 2, 1, 1)
    grant["commissioning_record"] = record
    grant["commissioning_attestations"] = dict(
        qd75_interface=data.qd75_confirmation,
        auto_safety=data.safety_confirmation,
        static_route=data.static_route_confirmation,
        production_recipe="NOT_APPROVED_NOT_REQUIRED_FOR_STATIC")
    row = AuthorityAudit(AUDIT_PATH).append("STATIC_ONE_JOB_AUTHORIZED",
        actor_id=grant["operator_id"], actor_name=grant["operator_name"],
        details=dict(grant_id=grant["grant_id"], job_id=str(job_id),
                     class_code=2, route="QD75_DATA_5_6_5",
                     physical_confirmation=data.physical_confirmation,
                     qd75_confirmation=data.qd75_confirmation,
                     safety_confirmation=data.safety_confirmation,
                     static_route_confirmation=data.static_route_confirmation,
                     production_recipe="NOT_APPROVED"))
    grant["audit_event_hash"] = row["event_hash"]
    _write_atomic(CONTROL_STATE, grant)
    return {**status_value(), "grant": grant}


@router.post("/static-dispatch")
def dispatch_static_commissioning(data: StaticActionRequest, request: Request,
        session: Annotated[Session, Depends(require_manager)]):
    _local(request)
    launcher = _require_capable_launcher()
    if data.confirmation != "DISPATCH ONE STATIC MOTION JOB":
        raise HTTPException(422, "Exact dispatch confirmation required")
    grant = _read(CONTROL_STATE) or {}
    expires = None
    try:
        expires = datetime.fromisoformat(str(grant.get("expires_at_utc", "")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        pass
    if (grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("operator_session_id") != str(session.id)
            or grant.get("launcher_session_id") != launcher.get("session_id")
            or expires is None or expires <= datetime.now(timezone.utc)
            or grant.get("consumed") is not False or grant.get("revoked") is not False
            or grant.get("attempt_started") is True):
        raise HTTPException(409, "No matching active static one-job grant")
    record = grant.get("commissioning_record") or {}
    exchange, audit = _exchange(), AuthorityAudit(AUDIT_PATH)
    with MailboxWriterOwner(WRITER_LOCK) as owner:
        snapshot = read_reconciliation_snapshot(exchange)
        bits = snapshot.get("commissioning_bits") or {}
        if any(bits.get(key) is not False for key in
               ("m1305", "m1306", "m1307", "m1314", "m1319", "m1339")):
            raise HTTPException(409, "Static approval preflight requires all approval bits OFF")
        permit = CommissioningBitOwner(exchange, owner, audit)
        approval = permit.set_static_commissioning_approvals(
            True, grant, expected_job_id=record["job_id"])
        if approval.get("state") != "STATIC_APPROVAL_COMMITTED":
            grant.update(consumed=True, outcome=approval)
            _write_atomic(CONTROL_STATE, grant)
            return dict(status=approval, write_outcome="UNCERTAIN",
                        automatic_retry=False)
        snapshot = read_reconciliation_snapshot(exchange)
        bits = snapshot.get("commissioning_bits") or {}
        if (bits.get("m1302") is not True or bits.get("m1305") is not True
                or bits.get("m1307") is not True or bits.get("m1314") is not True
                or bits.get("m1306") is not False or bits.get("m1319") is not False):
            withdrawn = permit.set_static_commissioning_approvals(
                False, grant, expected_job_id=record["job_id"])
            grant.update(consumed=True, outcome=dict(state="STATIC_AUTO_READY_BLOCKED",
                observed=bits, withdrawal=withdrawn))
            _write_atomic(CONTROL_STATE, grant)
            return dict(status=grant["outcome"], write_outcome="NOT_SENT",
                        automatic_retry=False)
        bootstrap_committed = epoch_bootstrap_audit_state(audit.rows)["state"] == "COMMITTED"
        timeout_match = (snapshot.get("bridge_timeouts") == [20, 200]
                         and (snapshot.get("executor_timeouts") or [None] * 5)[0] == 10
                         and (snapshot.get("executor_timeouts") or [None] * 5)[1] == 30
                         and (snapshot.get("executor_timeouts") or [None] * 5)[4] == 10)
        eligibility = dict(source_mode="STATIC_COMMISSIONING", job_id=record.get("job_id"),
            static_contract_approved=True, motion_only_approved=bits.get("m1314") is True,
            taught_points_approved=timeout_match and bits.get("m1302") is True
                and bootstrap_committed and snapshot.get("d270") == 0,
            source2_approved=True, executor_class_code=2)
        plc = dict(status="CONNECTED", snapshot_fresh=snapshot.get("coherent") is True,
            d200=snapshot.get("d200"), hold_primary=snapshot.get("bridge_words", [None])[0],
            hold_secondary=snapshot.get("bridge_words", [None, None])[1],
            restart_reason=snapshot.get("bridge_words", [None, None, None])[2],
            epoch=snapshot.get("epoch"), lease=snapshot.get("lease"))
        authority = lambda: evaluate_authority(launcher=launcher, grant=grant,
            executor=snapshot.get("executor"), plc=plc, eligibility=eligibility,
            unresolved_jobs=(),
            retired_epochs=tuple(value for value in
                [(legacy_sequence1_evidence(LEGACY_SEQUENCE1) or {}).get("epoch")]
                if isinstance(value, int)), writer_owned=owner.active)
        evaluated = authority()
        if evaluated.get("motion_permitted") is not True or bits.get("m1339") is not False:
            withdrawn = permit.set_static_commissioning_approvals(
                False, grant, expected_job_id=record["job_id"])
            grant.update(consumed=True, outcome=dict(state="STATIC_AUTHORITY_BLOCKED",
                reason_codes=evaluated.get("reason_codes") or ["M1339_NOT_OFF"],
                withdrawal=withdrawn))
            _write_atomic(CONTROL_STATE, grant)
            return dict(status=grant["outcome"], write_outcome="NOT_SENT",
                        automatic_retry=False)
        sequence_reservation = reserve_production_sequence(audit, grant,
            plc_high_water=int(snapshot.get("history_high_water") or 0),
            additional_sequences=tuple(value for value in (grant.get("sequence"), 1, 2)
                                       if type(value) is int))
        sequence = sequence_reservation["sequence"]
        grant["sequence_reservation"] = sequence_reservation
        _write_atomic(CONTROL_STATE, grant)
        armed = permit.set_motion_only_permit(True, grant, expected_job_id=record["job_id"])
        if armed.get("state") != "PERMIT_WRITE_ACKNOWLEDGED":
            grant["consumed"] = True; grant["outcome"] = armed
            _write_atomic(CONTROL_STATE, grant)
            return dict(status=armed, write_outcome="UNCERTAIN", automatic_retry=False)
        grant["attempt_started"] = True
        grant["attempt_started_at_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        _write_atomic(CONTROL_STATE, grant)
        try:
            result = OneJobProductionSender(exchange, owner, audit).send_one(record, sequence,
                snapshot["epoch"], snapshot["lease"], authority_evaluator=authority, grant=grant)
        finally:
            permit_off = permit.set_motion_only_permit(False, grant,
                                                       expected_job_id=record["job_id"])
        grant.update(consumed=True, consumed_at_utc=datetime.now(timezone.utc).isoformat()
                     .replace("+00:00", "Z"), sequence=sequence,
                     epoch=snapshot["epoch"], lease=snapshot["lease"],
                     wire_words=encode_production_record(record, sequence,
                                                         snapshot["epoch"], snapshot["lease"]),
                     outcome=result, permit_withdrawal=permit_off)
        _write_atomic(CONTROL_STATE, grant)
    return dict(status=result, permit_withdrawal=permit_off,
                job_done="UNKNOWN", physical_done="NOT_CLAIMED", automatic_retry=False)


@router.post("/static-cancel")
def cancel_static_commissioning(data: StaticCancelRequest, request: Request,
        session: Annotated[Session, Depends(require_manager)]):
    _local(request)
    launcher = _require_capable_launcher(data.machine_id)
    if data.confirmation != "CANCEL MOTION ONLY HOLD AS NOT DONE":
        raise HTTPException(422, "Exact cancellation confirmation required")
    now = datetime.now(timezone.utc)
    session_expires = session.expires_at
    if session_expires.tzinfo is None:
        session_expires = session_expires.replace(tzinfo=timezone.utc)
    if session.role != "MANAGER" or session_expires.astimezone(timezone.utc) <= now:
        raise HTTPException(403, "Current authenticated MANAGER session is required")
    grant = _read(CONTROL_STATE) or {}
    if (grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("machine_id") != data.machine_id
            or grant.get("job_id") != str(data.job_id)
            or grant.get("operator_id") != str(session.user_id)
            or grant.get("consumed") is not True
            or grant.get("reconciled") is True or grant.get("revoked") is True
            or not grant.get("wire_words")):
        raise HTTPException(409, "No matching consumed static Job")
    audit = AuthorityAudit(AUDIT_PATH)
    proof = static_state125_closure_audit(audit.rows, grant)
    if proof.get("eligible") is not True:
        raise HTTPException(409, {"reason":"STATE125_CLOSURE_AUDIT_BLOCKED",
                                  "conflicts":proof.get("conflicts") or []})
    cross_launcher = grant.get("launcher_session_id") != launcher.get("session_id")
    recovery_authorization = None
    if cross_launcher:
        expected_identity = (grant.get("outcome") or {}).get("transaction_identity")
        existing_auth = [row for row in audit.rows
                         if row.get("event") == "STATE125_CROSS_LAUNCHER_CLOSURE_AUTHORIZED"
                         and ((row.get("details") or {}).get("transaction_identity") == expected_identity
                              or (row.get("details") or {}).get("job_id") == grant.get("job_id"))]
        if existing_auth:
            recovery_authorization = existing_auth[-1]
        else:
            try:
                grant_expires = datetime.fromisoformat(
                    str(grant.get("expires_at_utc", "")).replace("Z", "+00:00"))
                grant_expired = grant_expires.astimezone(timezone.utc) <= now
            except (TypeError, ValueError):
                grant_expired = None
            recovery_authorization = audit.append(
                "STATE125_CROSS_LAUNCHER_CLOSURE_AUTHORIZED",
                actor_id=str(session.user_id), actor_name=session.username,
                details=dict(machine_id=data.machine_id, job_id=grant.get("job_id"),
                    sequence=grant.get("sequence"), epoch=grant.get("epoch"),
                    lease=grant.get("lease"),
                    transaction_identity=(grant.get("outcome") or {}).get(
                        "transaction_identity"),
                    historical_launcher_session_id=grant.get("launcher_session_id"),
                    recovery_launcher_session_id=launcher.get("session_id"),
                    current_operator_session_id=str(session.id),
                    grant_expired=grant_expired, dispatch_authority_restored=False,
                    motion_permit_granted=False, automatic_retry=False,
                    physical_done="NOT_CLAIMED"))
    closure_grant = dict(grant, operator_id=str(session.user_id),
                         operator_name=session.username,
                         operator_role=session.role,
                         operator_session_id=str(session.id))
    exchange = _exchange()
    with MailboxWriterOwner(WRITER_LOCK) as owner:
        snapshot = read_reconciliation_snapshot(exchange)
        preflight = validate_static_state125_snapshot(snapshot, grant)
        if preflight.get("allowed") is not True:
            raise HTTPException(409, preflight)
        bit_owner = CommissioningBitOwner(exchange, owner, audit)
        attestation = bit_owner.attest_motion_only_hold(
            snapshot, closure_grant, expected_identity=grant["wire_words"])
        if attestation.get("state") != "MOTION_ONLY_ATTESTED":
            return dict(status=attestation, physical_done="NOT_CLAIMED",
                        automatic_retry=False)
        snapshot = read_reconciliation_snapshot(exchange)
        pre_cancel = validate_static_state125_snapshot(snapshot, grant)
        if pre_cancel.get("allowed") is not True:
            event = audit.append("MOTION_ONLY_CANCELLATION_BLOCKED_PREFLIGHT",
                actor_id=str(session.user_id), actor_name=session.username,
                details=dict(job_id=grant.get("job_id"),
                    transaction_identity=(grant.get("outcome") or {}).get(
                        "transaction_identity"), conflicts=pre_cancel.get("conflicts") or [],
                    physical_done="NOT_CLAIMED", automatic_retry=False))
            return dict(status=dict(state="STATE125_CLOSURE_PRE_CANCEL_BLOCKED",
                                    conflicts=pre_cancel.get("conflicts") or [],
                                    audit_event_hash=event["event_hash"],
                                    physical_done="NOT_CLAIMED", automatic_retry=False),
                        attestation=attestation, approval_withdrawal=None,
                        physical_done="NOT_CLAIMED", automatic_retry=False)
        result = bit_owner.cancel_motion_only_hold(
            snapshot, closure_grant, expected_identity=grant["wire_words"])
        approval_withdrawal = (bit_owner.set_static_commissioning_approvals(
            False, closure_grant,
            expected_job_id=grant["commissioning_record"]["job_id"])
            if result.get("state") == "MOTION_ONLY_CANCELLED_COMMITTED" else None)
    fully_closed = (result.get("state") == "MOTION_ONLY_CANCELLED_COMMITTED"
                    and (approval_withdrawal or {}).get("state")
                    == "STATIC_APPROVAL_WITHDRAWN")
    if fully_closed:
        event = audit.append("PRODUCTION_TX_RECONCILED_STATE125_CANCELLED",
            actor_id=str(session.user_id), actor_name=session.username,
            details=dict(job_id=grant.get("job_id"), sequence=grant.get("sequence"),
                epoch=grant.get("epoch"), lease=grant.get("lease"),
                transaction_identity=(grant.get("outcome") or {}).get(
                    "transaction_identity"), current_operator_session_id=str(session.id),
                historical_operator_session_id=grant.get("operator_session_id"),
                historical_launcher_session_id=grant.get("launcher_session_id"),
                recovery_launcher_session_id=launcher.get("session_id"),
                recovery_authorization_event_hash=(recovery_authorization or {}).get(
                    "event_hash"),
                physical_done="NOT_CLAIMED", motion_done="NOT_CLAIMED",
                job_done="NOT_CLAIMED", automatic_retry=False))
        grant.update(reconciled=True, reconciliation=result, revoked=True,
                     approval_withdrawal=approval_withdrawal,
                     reconciliation_event_hash=event["event_hash"],
                     physical_done="NOT_CLAIMED", motion_done="NOT_CLAIMED",
                     job_done="NOT_CLAIMED")
        _write_atomic(CONTROL_STATE, grant)
    status = (result if result.get("state") != "MOTION_ONLY_CANCELLED_COMMITTED"
              else dict(state="STATE125_CLOSURE_COMMITTED", automatic_retry=False,
                        physical_done="NOT_CLAIMED") if fully_closed
              else dict(state="STATE125_CLOSURE_APPROVAL_WITHDRAWAL_UNCERTAIN",
                        automatic_retry=False, physical_done="NOT_CLAIMED"))
    return dict(status=status, attestation=attestation,
                approval_withdrawal=approval_withdrawal,
                recovery_authorization=(dict(
                    event_hash=recovery_authorization.get("event_hash"),
                    cross_launcher=True, dispatch_authority_restored=False,
                    motion_permit_granted=False)
                    if recovery_authorization else None),
                physical_done="NOT_CLAIMED", automatic_retry=False)


@router.post("/static-reconcile-rejected")
def reconcile_rejected_static_commissioning(data: RejectedStaticRecoveryRequest,
        request: Request, session: Annotated[Session, Depends(require_manager)]):
    """Withdraw approvals for one proven receiver-rejected historical Job.

    This recovery intentionally ignores the historical grant's launcher session,
    operator session and expiry.  They remain immutable evidence.  The current
    manager/session is independently authenticated and audited and receives no
    dispatch authority from the old grant.
    """
    _local(request)
    launcher = _require_capable_launcher(data.machine_id)
    if data.confirmation != "RECONCILE REJECTED STATIC JOB WITHOUT DONE":
        raise HTTPException(422, "Exact rejected-Job reconciliation confirmation required")
    now = datetime.now(timezone.utc)
    expires = session.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if session.role != "MANAGER" or expires.astimezone(timezone.utc) <= now:
        raise HTTPException(403, "Current authenticated MANAGER session is required")
    grant = _read(CONTROL_STATE) or {}
    if (grant.get("machine_id") != data.machine_id
            or launcher.get("machine_id") != grant.get("machine_id")
            or grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("job_id") != str(data.job_id)
            or grant.get("consumed") is not True
            or grant.get("reconciled") is True or grant.get("revoked") is True
            or not grant.get("wire_words")):
        raise HTTPException(409, "Exact unresolved consumed Static Job was not found")
    audit = AuthorityAudit(AUDIT_PATH)
    durable = rejected_static_recovery_audit(audit.rows, grant)
    if durable.get("eligible") is not True:
        raise HTTPException(409, {"code":"REJECTED_STATIC_RECOVERY_AUDIT_BLOCKED",
            "conflicts":durable.get("conflicts") or [], "automatic_retry":False})
    exchange = _exchange()
    with MailboxWriterOwner(WRITER_LOCK) as owner:
        try:
            before = read_reconciliation_snapshot(exchange)
        except (OSError, MCReadError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(503, {"code":"REJECTED_STATIC_PREFLIGHT_READ_FAILED",
                "error_type":type(exc).__name__, "plc_write_attempted":False,
                "automatic_retry":False}) from exc
        proof = reconcile_receiver_rejection(before, grant)
        bits = before.get("commissioning_bits") or {}
        conflicts = list(proof.get("conflicts") or [])
        if before.get("accepted_count") != 0 or before.get("history_high_water") != 0:
            conflicts.append("PLC_ACCEPTED_HISTORY_NOT_EMPTY")
        if before.get("d270") != 0:
            conflicts.append("MOTION_HANDSHAKE_NOT_IDLE")
        expected_bits = {"m1339":False, "m1305":True, "m1307":True,
                         "m1314":True, "m1306":False, "m1319":False}
        for name, expected in expected_bits.items():
            if bits.get(name) is not expected:
                conflicts.append(f"{name.upper()}_PREWRITE_NOT_{str(expected).upper()}")
        if conflicts:
            raise HTTPException(409, {"code":"REJECTED_STATIC_PREFLIGHT_BLOCKED",
                "conflicts":list(dict.fromkeys(conflicts)),
                "plc_write_attempted":False, "automatic_retry":False})
        transaction_identity = durable["transaction_identity"]
        current_actor = dict(id=str(session.user_id), name=session.username,
                             session_id=str(session.id))
        prepared = audit.append("PRODUCTION_REJECTION_RECONCILIATION_PREPARED",
            actor_id=current_actor["id"], actor_name=current_actor["name"], details={
                "transaction_identity":transaction_identity,
                "job_id":grant["job_id"], "sequence":grant["sequence"],
                "epoch":grant["epoch"], "lease":grant["lease"],
                "historical_launcher_session_id":grant.get("launcher_session_id"),
                "historical_operator_session_id":grant.get("operator_session_id"),
                "recovery_launcher_session_id":launcher.get("session_id"),
                "recovery_operator_session_id":current_actor["session_id"],
                "uncertain_event_hash":durable.get("uncertain_event_hash"),
                "physical_done":"NOT_CLAIMED", "automatic_retry":False})
        recovery_grant = dict(grant, operator_id=current_actor["id"],
            operator_name=current_actor["name"], operator_role="MANAGER",
            operator_session_id=current_actor["session_id"], revoked=False)
        bit_owner = CommissioningBitOwner(exchange, owner, audit)
        try:
            withdrawal = bit_owner.set_static_commissioning_approvals(
                False, recovery_grant,
                expected_job_id=grant["commissioning_record"]["job_id"])
        except (OSError, MCReadError, ValueError, KeyError, TypeError,
                PermissionError) as exc:
            withdrawal = {"state":"STATIC_APPROVAL_UNCERTAIN",
                "error_type":type(exc).__name__, "automatic_retry":False}
        if withdrawal.get("state") != "STATIC_APPROVAL_WITHDRAWN":
            audit.append("PRODUCTION_REJECTION_RECONCILIATION_UNCERTAIN",
                actor_id=current_actor["id"], actor_name=current_actor["name"], details={
                    "transaction_identity":transaction_identity,
                    "prepared_event_hash":prepared["event_hash"],
                    "withdrawal":withdrawal, "physical_done":"NOT_CLAIMED",
                    "automatic_retry":False})
            return {"status":{"state":"REJECTION_RECONCILIATION_WITHDRAWAL_UNCERTAIN",
                    "transaction_identity":transaction_identity,
                    "withdrawal":withdrawal}, "physical_done":"NOT_CLAIMED",
                    "motion_done":"NOT_CLAIMED", "job_done":"NOT_CLAIMED",
                    "automatic_retry":False}
        try:
            after = read_reconciliation_snapshot(exchange)
        except (OSError, MCReadError, ValueError, KeyError, TypeError) as exc:
            after = None
            read_error = type(exc).__name__
        else:
            read_error = None
        after_proof = (reconcile_receiver_rejection(after, grant)
                       if isinstance(after, dict) else {"allowed":False,
                           "conflicts":["POST_WITHDRAWAL_READ_FAILED"]})
        after_bits = (after or {}).get("commissioning_bits") or {}
        post_conflicts = list(after_proof.get("conflicts") or [])
        for name in ("m1314", "m1307", "m1305", "m1306", "m1319", "m1339"):
            if after_bits.get(name) is not False:
                post_conflicts.append(f"{name.upper()}_POST_WITHDRAWAL_NOT_FALSE")
        if (after or {}).get("d270") != 0:
            post_conflicts.append("MOTION_HANDSHAKE_NOT_IDLE_AFTER_WITHDRAWAL")
        if post_conflicts:
            audit.append("PRODUCTION_REJECTION_RECONCILIATION_UNCERTAIN",
                actor_id=current_actor["id"], actor_name=current_actor["name"], details={
                    "transaction_identity":transaction_identity,
                    "prepared_event_hash":prepared["event_hash"],
                    "withdrawal":withdrawal, "read_error":read_error,
                    "conflicts":list(dict.fromkeys(post_conflicts)),
                    "physical_done":"NOT_CLAIMED", "automatic_retry":False})
            return {"status":{"state":"REJECTION_RECONCILIATION_READBACK_UNCERTAIN",
                    "transaction_identity":transaction_identity,
                    "conflicts":list(dict.fromkeys(post_conflicts))},
                    "physical_done":"NOT_CLAIMED", "motion_done":"NOT_CLAIMED",
                    "job_done":"NOT_CLAIMED", "automatic_retry":False}
    details = dict(after_proof)
    details.update(transaction_identity=transaction_identity,
        withdrawal=withdrawal, prepared_event_hash=prepared["event_hash"],
        recovery_operator_session_id=current_actor["session_id"],
        recovery_launcher_session_id=launcher.get("session_id"),
        physical_done="NOT_CLAIMED", motion_done="NOT_CLAIMED",
        job_done="NOT_CLAIMED", automatic_retry=False)
    row = audit.append("PRODUCTION_TX_RECONCILED_REJECTED",
        actor_id=current_actor["id"], actor_name=current_actor["name"],
        details=details)
    updated = dict(grant, reconciled=True, revoked=True,
        reconciliation=details, reconciliation_event_hash=row["event_hash"],
        approval_withdrawal=withdrawal, physical_done="NOT_CLAIMED",
        motion_done="NOT_CLAIMED", job_done="NOT_CLAIMED")
    _write_atomic(CONTROL_STATE, updated)
    return {"status":details, "approval_withdrawal":withdrawal,
            "physical_done":"NOT_CLAIMED", "motion_done":"NOT_CLAIMED",
            "job_done":"NOT_CLAIMED", "automatic_retry":False}


@router.post("/static-resume-rejected-withdrawal")
def resume_rejected_static_withdrawal(data: RejectedStaticRecoveryRequest,
        request: Request, session: Annotated[Session, Depends(require_manager)]):
    """Continue event39's M1314-off withdrawal without writing M1314 again."""
    _local(request)
    launcher = _require_capable_launcher(data.machine_id)
    if data.confirmation != "RESUME REJECTED WITHDRAWAL M1307 M1305 WITHOUT DONE":
        raise HTTPException(422, "Exact partial-withdrawal resume confirmation required")
    expires = session.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if (session.role != "MANAGER"
            or expires.astimezone(timezone.utc) <= datetime.now(timezone.utc)):
        raise HTTPException(403, "Current authenticated MANAGER session is required")
    grant = _read(CONTROL_STATE) or {}
    if (grant.get("machine_id") != data.machine_id
            or launcher.get("machine_id") != grant.get("machine_id")
            or grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("job_id") != str(data.job_id)
            or grant.get("consumed") is not True
            or grant.get("reconciled") is True or grant.get("revoked") is True
            or not grant.get("wire_words")):
        raise HTTPException(409, "Exact unresolved consumed Static Job was not found")
    audit = AuthorityAudit(AUDIT_PATH)
    durable = rejected_static_withdrawal_resume_audit(audit.rows, grant)
    if durable.get("eligible") is not True:
        raise HTTPException(409, {"code":"PARTIAL_WITHDRAWAL_RESUME_AUDIT_BLOCKED",
            "conflicts":durable.get("conflicts") or [], "automatic_retry":False})
    exchange = _exchange()
    with MailboxWriterOwner(WRITER_LOCK) as owner:
        try:
            before = read_reconciliation_snapshot(exchange)
        except (OSError, MCReadError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(503, {"code":"PARTIAL_WITHDRAWAL_PREFLIGHT_READ_FAILED",
                "error_type":type(exc).__name__, "plc_write_attempted":False,
                "automatic_retry":False}) from exc
        proof = reconcile_receiver_rejection(before, grant)
        bits = before.get("commissioning_bits") or {}
        conflicts = list(proof.get("conflicts") or [])
        if before.get("accepted_count") != 0 or before.get("history_high_water") != 0:
            conflicts.append("PLC_ACCEPTED_HISTORY_NOT_EMPTY")
        if before.get("d270") != 0:
            conflicts.append("MOTION_HANDSHAKE_NOT_IDLE")
        expected_bits = {"m1339":False, "m1314":False, "m1307":True,
                         "m1305":True, "m1306":False, "m1319":False}
        for name, expected in expected_bits.items():
            if bits.get(name) is not expected:
                conflicts.append(f"{name.upper()}_RESUME_PREWRITE_NOT_{str(expected).upper()}")
        if conflicts:
            raise HTTPException(409, {"code":"PARTIAL_WITHDRAWAL_PREFLIGHT_BLOCKED",
                "conflicts":list(dict.fromkeys(conflicts)),
                "plc_write_attempted":False, "automatic_retry":False})
        identity = durable["transaction_identity"]
        actor_id, actor_name = str(session.user_id), session.username
        prepared = audit.append("PRODUCTION_REJECTION_WITHDRAWAL_RESUME_PREPARED",
            actor_id=actor_id, actor_name=actor_name, details={
                "transaction_identity":identity, "job_id":grant["job_id"],
                "sequence":grant["sequence"], "epoch":grant["epoch"],
                "lease":grant["lease"], "m1314_observed_off":True,
                "remaining_order":[1307,1305],
                "original_uncertain_event_hash":durable.get(
                    "original_uncertain_event_hash"),
                "recovery_launcher_session_id":launcher.get("session_id"),
                "recovery_operator_session_id":str(session.id),
                "physical_done":"NOT_CLAIMED", "automatic_retry":False})
        recovery_grant = dict(grant, operator_id=actor_id,
            operator_name=actor_name, operator_role="MANAGER",
            operator_session_id=str(session.id), revoked=False)
        owner_api = CommissioningBitOwner(exchange, owner, audit)
        try:
            withdrawal = owner_api.resume_static_commissioning_withdrawal(
                recovery_grant,
                expected_job_id=grant["commissioning_record"]["job_id"])
        except (OSError, MCReadError, ValueError, KeyError, TypeError,
                PermissionError) as exc:
            withdrawal = {"state":"STATIC_APPROVAL_WITHDRAWAL_RESUME_UNCERTAIN",
                "error_type":type(exc).__name__, "automatic_retry":False}
        if withdrawal.get("state") != "STATIC_APPROVAL_WITHDRAWAL_RESUMED":
            audit.append("PRODUCTION_REJECTION_WITHDRAWAL_RESUME_UNCERTAIN",
                actor_id=actor_id, actor_name=actor_name, details={
                    "transaction_identity":identity,
                    "prepared_event_hash":prepared["event_hash"],
                    "withdrawal":withdrawal, "physical_done":"NOT_CLAIMED",
                    "automatic_retry":False})
            return {"status":{"state":"PARTIAL_WITHDRAWAL_RESUME_UNCERTAIN",
                    "transaction_identity":identity, "withdrawal":withdrawal},
                    "physical_done":"NOT_CLAIMED", "motion_done":"NOT_CLAIMED",
                    "job_done":"NOT_CLAIMED", "automatic_retry":False}
        try:
            after = read_reconciliation_snapshot(exchange)
        except (OSError, MCReadError, ValueError, KeyError, TypeError) as exc:
            after = None; read_error = type(exc).__name__
        else:
            read_error = None
        after_proof = (reconcile_receiver_rejection(after, grant)
            if isinstance(after, dict) else {"allowed":False,
                "conflicts":["POST_WITHDRAWAL_READ_FAILED"]})
        after_bits = (after or {}).get("commissioning_bits") or {}
        post_conflicts = list(after_proof.get("conflicts") or [])
        for name in ("m1314", "m1307", "m1305", "m1306", "m1319", "m1339"):
            if after_bits.get(name) is not False:
                post_conflicts.append(f"{name.upper()}_POST_WITHDRAWAL_NOT_FALSE")
        if (after or {}).get("d270") != 0:
            post_conflicts.append("MOTION_HANDSHAKE_NOT_IDLE_AFTER_WITHDRAWAL")
        if post_conflicts:
            audit.append("PRODUCTION_REJECTION_WITHDRAWAL_RESUME_UNCERTAIN",
                actor_id=actor_id, actor_name=actor_name, details={
                    "transaction_identity":identity,
                    "prepared_event_hash":prepared["event_hash"],
                    "withdrawal":withdrawal, "read_error":read_error,
                    "conflicts":list(dict.fromkeys(post_conflicts)),
                    "physical_done":"NOT_CLAIMED", "automatic_retry":False})
            return {"status":{"state":"PARTIAL_WITHDRAWAL_RESUME_READBACK_UNCERTAIN",
                    "transaction_identity":identity,
                    "conflicts":list(dict.fromkeys(post_conflicts))},
                    "physical_done":"NOT_CLAIMED", "motion_done":"NOT_CLAIMED",
                    "job_done":"NOT_CLAIMED", "automatic_retry":False}
    details = dict(after_proof)
    details.update(transaction_identity=identity, withdrawal=withdrawal,
        prepared_event_hash=prepared["event_hash"],
        recovery_operator_session_id=str(session.id),
        recovery_launcher_session_id=launcher.get("session_id"),
        physical_done="NOT_CLAIMED", motion_done="NOT_CLAIMED",
        job_done="NOT_CLAIMED", automatic_retry=False)
    row = audit.append("PRODUCTION_TX_RECONCILED_REJECTED",
        actor_id=actor_id, actor_name=actor_name, details=details)
    updated = dict(grant, reconciled=True, revoked=True,
        reconciliation=details, reconciliation_event_hash=row["event_hash"],
        approval_withdrawal=withdrawal, physical_done="NOT_CLAIMED",
        motion_done="NOT_CLAIMED", job_done="NOT_CLAIMED")
    _write_atomic(CONTROL_STATE, updated)
    return {"status":details, "approval_withdrawal":withdrawal,
        "physical_done":"NOT_CLAIMED", "motion_done":"NOT_CLAIMED",
        "job_done":"NOT_CLAIMED", "automatic_retry":False}


@router.post("/revoke")
def revoke(request: Request,
           session: Annotated[Session, Depends(require_manager)]):
    _local(request)
    grant = _read(CONTROL_STATE)
    if not grant:
        raise HTTPException(404, "No authority grant exists")
    grant["revoked"] = True
    grant["revoked_at_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    row = AuthorityAudit(AUDIT_PATH).append("ONE_JOB_REVOKED",
        actor_id=str(session.user_id), actor_name=session.username,
        details={"grant_id": grant.get("grant_id"), "job_id": grant.get("job_id")})
    grant["revoke_audit_event_hash"] = row["event_hash"]
    _write_atomic(CONTROL_STATE, grant)
    return status_value()
