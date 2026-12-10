"""Fail-closed authority and reconciliation for the existing Mailbox gateway.

This module has no socket code.  It separates read visibility, one-job write
authorization and motion permission, persists hash-chained operator decisions,
and never treats a browser flag as PLC authority.
"""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets

from gateway.plc.auto_executor_v3 import BUILD_ID
from gateway.plc.auto_executor_v3 import decode_status_words
from gateway.plc.mc_udp import build_mailbox_frame, parse_mailbox_response
from gateway.plc.mc_udp import build_m_bit_frame, parse_m_bit_response
from gateway.plc.result_mailbox import STATUS, get32, validate_ack_snapshot


SCHEMA = "plc-production-authority/v1"
LOCAL_WRITE_MODE = "LOCAL_REAL_ONE_JOB"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _utc():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def journal_head(path):
    """Validate a hash-chained JSONL ledger and return its immutable head."""
    path = Path(path)
    previous = "0" * 64
    count = 0
    if not path.is_file():
        return dict(valid=False, count=0, head=previous, reason="JOURNAL_MISSING")
    try:
        for count, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            row = json.loads(line)
            digest = row.pop("event_hash")
            if (row.get("event_index") != count or row.get("previous_hash") != previous
                    or sha256(_canonical(row).encode()).hexdigest() != digest):
                raise ValueError
            previous = digest
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return dict(valid=False, count=count, head=previous, reason="JOURNAL_INTEGRITY_FAILED")
    return dict(valid=True, count=count, head=previous, reason=None)


class AuthorityAudit:
    """Append-only authority journal, distinct from the motion/send journal."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rows = []
        previous = "0" * 64
        if self.path.exists():
            for index, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
                row = json.loads(line)
                digest = row.pop("event_hash", None)
                if (row.get("event_index") != index or row.get("previous_hash") != previous
                        or sha256(_canonical(row).encode()).hexdigest() != digest):
                    raise ValueError("Production authority audit integrity failure")
                row["event_hash"] = digest
                self.rows.append(row)
                previous = digest
        self.head = previous

    def append(self, event, *, actor_id, actor_name, details):
        if not all(isinstance(value, str) and value for value in
                   (event, actor_id, actor_name)):
            raise ValueError("Authenticated actor and event required")
        row = dict(schema_version=SCHEMA, event_index=len(self.rows) + 1,
                   timestamp_utc=_utc(), event=event, actor_id=actor_id,
                   actor_name=actor_name, previous_hash=self.head,
                   details=deepcopy(details))
        row["event_hash"] = sha256(_canonical(row).encode()).hexdigest()
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(_canonical(row) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        self.rows.append(row)
        self.head = row["event_hash"]
        return deepcopy(row)


def recovery_audit_state(rows):
    """Return the durable recovery outcome without inferring success from PLC IDLE.

    A prepared recovery remains terminally fail-closed until the same attempt is
    explicitly committed.  Later rejected HTTP requests cannot hide an earlier
    uncertain/partial write attempt.
    """
    rows = rows if isinstance(rows, list) else []
    prepared = [row for row in rows if row.get("event") == "RECOVERY_PREPARED"]
    if not prepared:
        blocked = any(row.get("event") == "RECOVERY_BLOCKED_PREFLIGHT" for row in rows)
        return dict(state="BLOCKED_PREWRITE" if blocked else "NOT_ATTEMPTED",
                    retry_prohibited=False, prepared_event_hash=None,
                    terminal_event_hash=None)
    attempt = prepared[-1]
    start = int(attempt.get("event_index") or 0)
    after = [row for row in rows if int(row.get("event_index") or 0) >= start]
    states = {"RECOVERY_COMMITTED": "COMMITTED",
              "RECOVERY_PARTIAL_OBSERVED": "PARTIAL_UNRESOLVED",
              "RECOVERY_UNCERTAIN": "UNCERTAIN"}
    terminal = max((row for row in after if row.get("event") in states),
                   key=lambda row: int(row.get("event_index") or 0), default=None)
    if terminal:
        return dict(state=states[terminal["event"]], retry_prohibited=True,
                    prepared_event_hash=attempt.get("event_hash"),
                    terminal_event_hash=terminal.get("event_hash"),
                    terminal_event_index=terminal.get("event_index"))
    return dict(state="PREPARED_OUTCOME_UNKNOWN", retry_prohibited=True,
                prepared_event_hash=attempt.get("event_hash"),
                terminal_event_hash=None)


def epoch_bootstrap_audit_state(rows):
    """Resolve the latest append-only Epoch bootstrap attempt."""
    rows = rows if isinstance(rows, list) else []
    allocated = [row for row in rows if row.get("event") == "EPOCH_BOOTSTRAP_ALLOCATED"]
    if not allocated:
        return dict(state="NOT_ATTEMPTED", retry_prohibited=False,
                    epoch=None, transaction_id=None, terminal_event_hash=None)
    start = int(allocated[-1].get("event_index") or 0)
    after = [row for row in rows if int(row.get("event_index") or 0) >= start]
    committed = [row for row in after if row.get("event") == "EPOCH_BOOTSTRAP_COMMITTED"]
    if committed:
        row = committed[-1]
        return dict(state="COMMITTED", retry_prohibited=True,
                    epoch=(row.get("details") or {}).get("epoch"),
                    transaction_id=(row.get("details") or {}).get("transaction_id"),
                    terminal_event_hash=row.get("event_hash"))
    uncertain = [row for row in after if row.get("event") in
                 ("EPOCH_BOOTSTRAP_UNCERTAIN", "EPOCH_BOOTSTRAP_REJECTED")]
    if uncertain:
        row = uncertain[-1]
        state = "UNCERTAIN" if row.get("event") == "EPOCH_BOOTSTRAP_UNCERTAIN" else "REJECTED"
        return dict(state=state, retry_prohibited=True,
                    epoch=(allocated[-1].get("details") or {}).get("epoch"),
                    transaction_id=(allocated[-1].get("details") or {}).get("transaction_id"),
                    terminal_event_hash=row.get("event_hash"))
    prepared = any(row.get("event") == "EPOCH_BOOTSTRAP_PREPARED" for row in after)
    return dict(state="PREPARED_OUTCOME_UNKNOWN" if prepared else "ALLOCATED_NOT_SENT",
                retry_prohibited=prepared,
                epoch=(allocated[-1].get("details") or {}).get("epoch"),
                transaction_id=(allocated[-1].get("details") or {}).get("transaction_id"),
                terminal_event_hash=None)


def allocate_epoch_bootstrap_identity(audit, grant, *, retired_epochs=(),
                                      predecessor_epoch=None, random32=None):
    """Durably reserve a fresh Epoch/transaction pair before any MC write."""
    if not isinstance(audit, AuthorityAudit):
        raise TypeError("AuthorityAudit required")
    actor = grant.get("operator_id")
    actor_name = grant.get("operator_name") or actor
    if not actor or not actor_name:
        raise PermissionError("Authenticated operator required")
    used = {int(value) & 0xffffffff for value in retired_epochs if isinstance(value, int)}
    for row in audit.rows:
        details = row.get("details") or {}
        for key in ("epoch", "transaction_id"):
            value = details.get(key)
            if isinstance(value, int):
                used.add(value & 0xffffffff)
    draw = random32 or (lambda: secrets.randbits(32))
    values = []
    for _ in range(128):
        value = int(draw()) & 0xffffffff
        if value not in used and value not in (0, 0xffffffff):
            values.append(value); used.add(value)
            if len(values) == 2:
                break
    if len(values) != 2:
        raise RuntimeError("Unable to allocate unique Epoch bootstrap identity")
    epoch, transaction_id = values
    row = audit.append("EPOCH_BOOTSTRAP_ALLOCATED", actor_id=actor,
        actor_name=actor_name, details=dict(epoch=epoch, lease=1,
            transaction_id=transaction_id, automatic_retry=False,
            predecessor_epoch=predecessor_epoch,
            active_register_owner="PLC", staging_owner="AUTHENTICATED_GATEWAY"))
    return dict(epoch=epoch, lease=1, transaction_id=transaction_id,
                predecessor_epoch=predecessor_epoch,
                allocation_event_hash=row["event_hash"])


def reserve_production_sequence(audit, grant, *, plc_high_water=0,
                                additional_sequences=()):
    """Reserve one never-reused uint32 sequence before any production write."""
    if not isinstance(audit, AuthorityAudit):
        raise TypeError("AuthorityAudit required")
    actor = grant.get("operator_id")
    actor_name = grant.get("operator_name") or actor
    if not actor or not actor_name:
        raise PermissionError("Authenticated operator required")
    used = {int(plc_high_water or 0)}
    used.update(int(value) for value in additional_sequences
                if type(value) is int and value > 0)
    for row in audit.rows:
        details = row.get("details") or {}
        value = details.get("sequence")
        if type(value) is int and value > 0:
            used.add(value)
    sequence = max({1, *used}) + 1
    if sequence >= 2**32:
        raise OverflowError("Production sequence space exhausted; new Epoch required")
    event = audit.append("PRODUCTION_SEQUENCE_RESERVED", actor_id=actor,
        actor_name=actor_name, details=dict(sequence=sequence,
            plc_history_high_water=int(plc_high_water or 0),
            job_id=grant.get("job_id"), reservation_is_durable=True,
            automatic_reuse=False))
    return dict(sequence=sequence, reservation_event_hash=event["event_hash"])


def classify_correlated_receiver_ack(snapshot, words):
    """Classify only a CRC-valid coherent ACK correlated to this exact wire image."""
    if snapshot.get("coherent") is not True or len(words or ()) != 64:
        return None
    try:
        ack = validate_ack_snapshot(snapshot.get("ack_words") or [])
    except (ValueError, IndexError, TypeError):
        return None
    expected = dict(epoch=get32(words, 6), lease=get32(words, 8),
                    sequence=get32(words, 4), payload_crc32=get32(words, 61))
    if (get32(ack, 4) != expected["epoch"] or get32(ack, 8) != expected["sequence"]
            or get32(ack, 10) != expected["payload_crc32"]):
        return None
    name = next((key for key, value in STATUS.items() if value == ack[3]), None)
    return dict(status_code=ack[3], status_name=name, ready=bool(ack[2]),
                ack_epoch=get32(ack, 4), ack_lease=get32(ack, 6),
                accepted_count=get32(ack, 12), **expected)


def reconcile_receiver_rejection(snapshot, grant):
    """Prove Sequence rejection without claiming execution or physical DONE."""
    words = grant.get("wire_words") or []
    ack = classify_correlated_receiver_ack(snapshot, words)
    conflicts = []
    if ack is None or ack.get("status_code") != STATUS["INVALID_TEST_RECORD"]:
        conflicts.append("CORRELATED_RECEIVER_REJECTION_NOT_PROVEN")
    elif ack.get("ack_lease") != grant.get("lease"):
        conflicts.append("CORRELATED_RECEIVER_REJECTION_LEASE_MISMATCH")
    if snapshot.get("stale") is True:
        conflicts.append("PLC_SNAPSHOT_STALE")
    if (snapshot.get("epoch") != grant.get("epoch")
            or snapshot.get("lease") != grant.get("lease")):
        conflicts.append("PLC_ACTIVE_EPOCH_LEASE_MISMATCH")
    if any(snapshot.get(key) for key in ("active_identity", "queue_identity",
                                         "retired_identity", "terminal_identity",
                                         "quarantine_identity")):
        conflicts.append("PLC_JOB_IDENTITY_NOT_EMPTY")
    if (snapshot.get("executor") or {}).get("executor_state") != 0:
        conflicts.append("EXECUTOR_NOT_IDLE")
    if (snapshot.get("bridge_words") or [])[:3] != [0, 0, 0]:
        conflicts.append("BRIDGE_NOT_IDLE")
    sequence = grant.get("sequence")
    if type(sequence) is not int or snapshot.get("history_high_water", 0) >= sequence:
        conflicts.append("PLC_HISTORY_DOES_NOT_PROVE_PRE_ADMISSION_REJECTION")
    return dict(state=("REJECTED_BY_PLC_RECEIVER" if not conflicts
                       else "REJECTION_RECONCILIATION_BLOCKED"),
                allowed=not conflicts, conflicts=conflicts, ack=ack,
                sequence=sequence, epoch=grant.get("epoch"), lease=grant.get("lease"),
                physical_done="NOT_CLAIMED", motion_done="NOT_CLAIMED",
                job_done="NOT_CLAIMED", automatic_retry=False)


def rejected_static_recovery_audit(rows, grant):
    """Prove one exact unresolved receiver-rejected Static transaction.

    This is intentionally independent of launcher/operator session identity and
    grant expiry. Those identities remain immutable history; a currently
    authenticated manager is recorded by the recovery endpoint instead.
    """
    rows = rows if isinstance(rows, list) else []
    expected = (grant.get("outcome") or {}).get("transaction_identity")
    sequence = grant.get("sequence")
    conflicts = []
    if (grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("consumed") is not True or grant.get("reconciled") is True
            or grant.get("revoked") is True or not expected
            or type(sequence) is not int or sequence <= 0):
        conflicts.append("CONSUMED_UNRESOLVED_STATIC_GRANT_REQUIRED")
    pending = set()
    target_uncertain = []
    recovery_started = []
    terminal_events = {"PRODUCTION_TX_CORRELATED", "PRODUCTION_TX_REJECTED",
        "PRODUCTION_TX_RECONCILED_REJECTED"}
    for row in rows:
        details = row.get("details") or {}
        identity = details.get("transaction_identity")
        event = row.get("event")
        if event == "PRODUCTION_TX_PREPARED" and identity:
            pending.add(identity)
        elif event in terminal_events and identity:
            pending.discard(identity)
        if (event == "PRODUCTION_TX_UNCERTAIN" and identity == expected
                and details.get("sequence") == sequence
                and details.get("state") == "UNCERTAIN_EXECUTOR_READBACK"):
            target_uncertain.append(row)
        if (event in ("PRODUCTION_REJECTION_RECONCILIATION_PREPARED",
                      "PRODUCTION_REJECTION_RECONCILIATION_UNCERTAIN")
                and identity == expected):
            recovery_started.append(row)
    if len(target_uncertain) != 1:
        conflicts.append("EXACT_DURABLE_EVENT35_NOT_PROVEN")
    if pending != ({expected} if expected else set()):
        conflicts.append("OTHER_OUTSTANDING_PRODUCTION_TRANSACTION")
    if recovery_started:
        conflicts.append("REJECTION_RECOVERY_ALREADY_ATTEMPTED_NO_RETRY")
    return dict(eligible=not conflicts, conflicts=conflicts,
        transaction_identity=expected, sequence=sequence,
        uncertain_event_index=(target_uncertain[0].get("event_index")
                               if len(target_uncertain) == 1 else None),
        uncertain_event_hash=(target_uncertain[0].get("event_hash")
                              if len(target_uncertain) == 1 else None),
        automatic_retry=False)


def rejected_static_withdrawal_resume_audit(rows, grant):
    """Prove the exact event37-40 partial withdrawal eligible for one resume."""
    rows = rows if isinstance(rows, list) else []
    identity = (grant.get("outcome") or {}).get("transaction_identity")
    conflicts = []
    if (grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("consumed") is not True or grant.get("reconciled") is True
            or grant.get("revoked") is True or not identity):
        conflicts.append("CONSUMED_UNRESOLVED_STATIC_GRANT_REQUIRED")
    base = rejected_static_recovery_audit(
        [row for row in rows if row.get("event_index", 0) <= 36], grant)
    if base.get("eligible") is not True:
        conflicts.extend(base.get("conflicts") or [])
    by_event = {}
    for row in rows:
        by_event.setdefault(row.get("event"), []).append(row)
    prepared = [row for row in by_event.get(
        "PRODUCTION_REJECTION_RECONCILIATION_PREPARED", [])
        if (row.get("details") or {}).get("transaction_identity") == identity]
    uncertain = [row for row in by_event.get(
        "PRODUCTION_REJECTION_RECONCILIATION_UNCERTAIN", [])
        if (row.get("details") or {}).get("transaction_identity") == identity]
    withdrawal_prepared = by_event.get("STATIC_APPROVAL_WITHDRAWAL_PREPARED", [])
    static_uncertain = by_event.get("STATIC_APPROVAL_UNCERTAIN", [])
    exact_static = [row for row in static_uncertain
        if (row.get("details") or {}).get("attempted") == [1314]
        and (row.get("details") or {}).get("step_readback") == []
        and (row.get("details") or {}).get("error_type") == "ValueError"]
    exact_prepared = [row for row in withdrawal_prepared
        if (row.get("details") or {}).get("job_id") == grant.get("job_id")
        and (row.get("details") or {}).get("enabled") is False]
    if not (len(prepared) == len(exact_prepared) == len(uncertain)
            == len(exact_static) == 1):
        conflicts.append("EXACT_PARTIAL_WITHDRAWAL_EVENTS_37_40_NOT_PROVEN")
    elif not (prepared[0].get("event_index", 0) < exact_prepared[0].get("event_index", 0)
              < exact_static[0].get("event_index", 0)
              < uncertain[0].get("event_index", 0)
              and (uncertain[0].get("details") or {}).get("prepared_event_hash")
                  == prepared[0].get("event_hash")):
        conflicts.append("PARTIAL_WITHDRAWAL_AUDIT_CHAIN_MISMATCH")
    resume_events = {"PRODUCTION_REJECTION_WITHDRAWAL_RESUME_PREPARED",
        "PRODUCTION_REJECTION_WITHDRAWAL_RESUME_UNCERTAIN",
        "PRODUCTION_TX_RECONCILED_REJECTED"}
    if any(row.get("event") in resume_events
           and (row.get("details") or {}).get("transaction_identity") == identity
           for row in rows):
        conflicts.append("PARTIAL_WITHDRAWAL_RESUME_ALREADY_ATTEMPTED_NO_RETRY")
    return dict(eligible=not conflicts, conflicts=list(dict.fromkeys(conflicts)),
        transaction_identity=identity, sequence=grant.get("sequence"),
        original_prepared_event_hash=(prepared[0].get("event_hash")
                                      if len(prepared) == 1 else None),
        original_uncertain_event_hash=(uncertain[0].get("event_hash")
                                       if len(uncertain) == 1 else None),
        automatic_retry=False)


def static_state125_closure_audit(rows, grant):
    """Prove one correlated Static Job may be closed without dispatch authority.

    Grant expiry is deliberately not part of this decision.  The old grant is
    immutable transaction evidence; a fresh authenticated Manager session is
    checked by the API before this proof can reach the single writer.
    """
    rows = rows if isinstance(rows, list) else []
    outcome = grant.get("outcome") or {}
    identity = outcome.get("transaction_identity")
    sequence = grant.get("sequence")
    conflicts = []
    if (grant.get("authority_kind") != "STATIC_COMMISSIONING"
            or grant.get("consumed") is not True
            or grant.get("reconciled") is True or grant.get("revoked") is True
            or not identity or type(sequence) is not int or sequence <= 0
            or len(grant.get("wire_words") or ()) != 64
            or outcome.get("state") != "PLC_RECEIVED_CORRELATED"):
        conflicts.append("CORRELATED_UNRESOLVED_STATIC_GRANT_REQUIRED")

    expected = dict(job_id=grant.get("job_id"), sequence=sequence,
                    epoch=grant.get("epoch"), lease=grant.get("lease"),
                    transaction_identity=identity)
    prepared = []
    correlated = []
    permit_off = []
    closure_events = []
    pending = set()
    terminal_events = {"PRODUCTION_TX_CORRELATED", "PRODUCTION_TX_REJECTED",
        "PRODUCTION_TX_RECONCILED_REJECTED",
        "PRODUCTION_TX_RECONCILED_STATE125_CANCELLED"}
    for row in rows:
        details = row.get("details") or {}
        event = row.get("event")
        row_identity = details.get("transaction_identity")
        if event == "PRODUCTION_TX_PREPARED" and row_identity:
            pending.add(row_identity)
        elif event in terminal_events and row_identity:
            pending.discard(row_identity)
        if event == "PRODUCTION_TX_PREPARED" and all(
                details.get(key) == value for key, value in expected.items()):
            prepared.append(row)
        if (event == "PRODUCTION_TX_CORRELATED"
                and all(details.get(key) == value for key, value in expected.items())
                and details.get("state") == "PLC_RECEIVED_CORRELATED"):
            correlated.append(row)
        if (event == "MOTION_ONLY_PERMIT_WITHDRAWING"
                and details.get("job_id") == expected["job_id"]
                and details.get("m1339") is False):
            permit_off.append(row)
        if (event in {"MOTION_ONLY_ATTESTATION_PREPARED",
                      "MOTION_ONLY_ATTESTATION_UNCERTAIN",
                      "MOTION_ONLY_ATTESTED",
                      "MOTION_ONLY_CANCELLATION_PREPARED",
                      "MOTION_ONLY_CANCELLATION_UNCERTAIN",
                      "MOTION_ONLY_CANCELLED_COMMITTED",
                      "PRODUCTION_TX_RECONCILED_STATE125_CANCELLED"}
                and (details.get("job_id") == expected["job_id"]
                     or row_identity == identity)):
            closure_events.append(row)
    if not (len(prepared) == len(correlated) == len(permit_off) == 1):
        conflicts.append("EXACT_CORRELATED_TRANSACTION_AUDIT_NOT_PROVEN")
    elif not (prepared[0].get("event_index", 0)
              < correlated[0].get("event_index", 0)
              < permit_off[0].get("event_index", 0)):
        conflicts.append("CORRELATED_TRANSACTION_AUDIT_ORDER_INVALID")
    if pending:
        conflicts.append("OTHER_OUTSTANDING_PRODUCTION_TRANSACTION")
    if closure_events:
        conflicts.append("STATE125_CLOSURE_ALREADY_ATTEMPTED_NO_RETRY")
    return dict(eligible=not conflicts, conflicts=list(dict.fromkeys(conflicts)),
        transaction_identity=identity, sequence=sequence,
        correlated_event_hash=(correlated[0].get("event_hash")
                               if len(correlated) == 1 else None),
        permit_withdrawal_event_hash=(permit_off[0].get("event_hash")
                                      if len(permit_off) == 1 else None),
        automatic_retry=False)


def validate_static_state125_snapshot(snapshot, grant):
    """Validate the fresh PLC image before any terminal-closure write."""
    snapshot = snapshot or {}
    executor = snapshot.get("executor") or {}
    bits = snapshot.get("commissioning_bits") or {}
    identity = grant.get("wire_words") or []
    conflicts = []
    if snapshot.get("coherent") is not True or snapshot.get("stale") is True:
        conflicts.append("PLC_SNAPSHOT_NOT_COHERENT_FRESH")
    if (snapshot.get("epoch") != grant.get("epoch")
            or snapshot.get("lease") != grant.get("lease")):
        conflicts.append("PLC_EPOCH_LEASE_MISMATCH")
    executor_state = executor.get("executor_state")
    reason_code = executor.get("reason_code")
    bridge_words = (snapshot.get("bridge_words") or [])[:3]
    state_valid = (executor_state == 125 and reason_code == 1105) or (
        executor_state == 900 and reason_code == 1001 and bridge_words == [900, 900, 1105]
    )
    if not state_valid:
        conflicts.append("EXECUTOR_NOT_STATE125_REASON1105")
    if bridge_words != [900, 900, 1105]:
        conflicts.append("BRIDGE_TERMINAL_STATE_MISMATCH")
    if snapshot.get("quarantine_identity") != identity:
        conflicts.append("QUARANTINE_IDENTITY_MISMATCH")
    if snapshot.get("d270") != 0:
        conflicts.append("MOTION_HANDSHAKE_NOT_IDLE")
    if bits.get("m1339") is not False:
        conflicts.append("MOTION_ONLY_PERMIT_NOT_WITHDRAWN")
    for key in ("active_identity", "queue_identity", "terminal_identity"):
        observed = snapshot.get(key)
        if observed is not None and observed != identity:
            conflicts.append(key.upper() + "_MISMATCH")
    return dict(allowed=not conflicts, conflicts=conflicts,
                state=("STATE125_CLOSURE_PREFLIGHT_VALID" if not conflicts
                       else "STATE125_CLOSURE_PREFLIGHT_BLOCKED"),
                physical_done="NOT_CLAIMED", automatic_retry=False)


def _parse_utc(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def evaluate_authority(*, launcher, grant, executor, plc, eligibility,
                       unresolved_jobs=(), retired_epochs=(), writer_owned=False, now_utc=None):
    """Return independent READ/WRITE/MOTION capabilities with reason codes."""
    launcher = launcher or {}
    grant = grant or {}
    executor = executor or {}
    plc = plc or {}
    eligibility = eligibility or {}
    reasons = []
    read = (plc.get("status") == "CONNECTED" and plc.get("snapshot_fresh") is True)
    if not read:
        reasons.append("PLC_READ_NOT_FRESH")
    if launcher.get("mode") != LOCAL_WRITE_MODE or launcher.get("local_only") is not True:
        reasons.append("LAUNCHER_NOT_LOCAL_WRITE_CAPABLE")
    if launcher.get("machine_id") != grant.get("machine_id") or not grant.get("machine_id"):
        reasons.append("MACHINE_IDENTITY_MISMATCH")
    if (not launcher.get("session_id")
            or launcher.get("session_id") != grant.get("launcher_session_id")):
        reasons.append("LAUNCHER_SESSION_MISMATCH")
    if grant.get("operator_role") != "MANAGER" or not grant.get("operator_id"):
        reasons.append("MANAGER_AUTHORIZATION_REQUIRED")
    if not grant.get("operator_session_id"):
        reasons.append("OPERATOR_SESSION_REQUIRED")
    expires = _parse_utc(grant.get("expires_at_utc"))
    now = now_utc or datetime.now(timezone.utc)
    if expires is None or expires <= now.astimezone(timezone.utc):
        reasons.append("ONE_JOB_GRANT_EXPIRED")
    if grant.get("one_job") is not True or grant.get("revoked") is not False:
        reasons.append("ONE_JOB_GRANT_NOT_ACTIVE")
    if (not grant.get("job_id") or grant.get("job_id") != eligibility.get("job_id")):
        reasons.append("JOB_GRANT_IDENTITY_MISMATCH")
    if not writer_owned:
        reasons.append("SINGLE_WRITER_NOT_OWNED")
    if executor.get("snapshot_valid") is not True:
        reasons.append("EXECUTOR_SNAPSHOT_INVALID")
    if executor.get("build_id") != BUILD_ID or executor.get("contract_version") != 3:
        reasons.append("EXECUTOR_BUILD_OR_VERSION_MISMATCH")
    if plc.get("d200") != 10:
        reasons.append("AUTO_IDLE_D200_NOT_10")
    if plc.get("hold_primary") or plc.get("hold_secondary") or plc.get("restart_reason") == 310:
        reasons.append("PLC_HOLD_OR_RECOVERY_ACTIVE")
    if any(type(plc.get(key)) is not int or plc[key] in (0, 0xffffffff)
           for key in ("epoch", "lease")):
        reasons.append("EPOCH_OR_LEASE_INVALID")
    if plc.get("epoch") in set(retired_epochs or ()):
        reasons.append("EPOCH_REUSED_FROM_DURABLE_HISTORY")
    if unresolved_jobs:
        reasons.append("DURABLE_JOURNAL_HAS_UNRESOLVED_JOB")
    write = read and not reasons
    motion_reasons = []
    static = eligibility.get("source_mode") == "STATIC_COMMISSIONING"
    required = (("static_contract_approved", "STATIC_CONTRACT_NOT_APPROVED"),
                ("motion_only_approved", "MOTION_ONLY_NOT_APPROVED"),
                ("taught_points_approved", "TAUGHT_POINTS_NOT_APPROVED"),
                ("source2_approved", "PLC_SOURCE2_PRODUCTION_NOT_APPROVED")) if static else (
                ("approved_recipe", "APPROVED_RECIPE_MISSING"),
                ("quality_final", "FINAL_QUALITY_MISSING"),
                ("calibration_valid", "MACHINE_TCP_CALIBRATION_INVALID"),
                ("motion_eligible", "MOTION_ELIGIBILITY_FALSE"),
                ("source2_approved", "PLC_SOURCE2_PRODUCTION_NOT_APPROVED"))
    if static and eligibility.get("executor_class_code") != 2:
        motion_reasons.append("STATIC_CLASS2_REQUIRED")
    for flag, reason in required:
        if eligibility.get(flag) is not True:
            motion_reasons.append(reason)
    motion = write and grant.get("motion_permitted") is True and not motion_reasons
    if grant.get("motion_permitted") is not True:
        motion_reasons.append("MOTION_PERMISSION_NOT_GRANTED")
    return dict(schema_version=SCHEMA, read=read, write_authorized=write,
                motion_permitted=motion, default_no_write=not write,
                default_no_motion=not motion,
                evaluated_at_utc=now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
                write_identity=dict(job_id=eligibility.get('job_id'),
                                    epoch=plc.get('epoch'), lease=plc.get('lease'),
                                    executor_build=executor.get('build_id'),
                                    launcher_session_id=launcher.get('session_id')),
                reason_codes=list(dict.fromkeys(reasons + motion_reasons)))


def reconcile_empty(*, plc_snapshot, lifecycle_states, journal_proof,
                    operator, executor_build=BUILD_ID):
    """Prove EMPTY_RECONCILED; an empty/missing journal is never proof."""
    plc_snapshot = plc_snapshot or {}
    operator = operator or {}
    conflicts = []
    if plc_snapshot.get("coherent") is not True or plc_snapshot.get("stale") is True:
        conflicts.append("PLC_SNAPSHOT_NOT_COHERENT_FRESH")
    if plc_snapshot.get("build_id") != executor_build:
        conflicts.append("EXECUTOR_BUILD_MISMATCH")
    bridge = plc_snapshot.get("bridge_words") or []
    bits = plc_snapshot.get("commissioning_bits") or {}
    boot_hold = (bridge[:3] == [900, 900, 310]
                 and bits.get("m896") is True
                 and bits.get("m892") is False and bits.get("m897") is False)
    # RevD creates the new epoch/lease only after BOOT HOLD 310 is released.
    # Zero is therefore valid evidence *before* this one recovery, never after.
    if not boot_hold and any(type(plc_snapshot.get(key)) is not int
            or plc_snapshot[key] in (0, 0xffffffff) for key in ("epoch", "lease")):
        conflicts.append("EPOCH_OR_LEASE_INVALID")
    if boot_hold:
        if plc_snapshot.get("epoch") != 0 or plc_snapshot.get("lease") != 0:
            conflicts.append("BOOT_HOLD_EPOCH_LEASE_NOT_ZERO")
        if plc_snapshot.get("accepted_count") != 0 or plc_snapshot.get("history_high_water") != 0:
            conflicts.append("BOOT_HOLD_HISTORY_NOT_EMPTY")
        if plc_snapshot.get("ack_words") != [0] * 16:
            conflicts.append("BOOT_HOLD_ACK_NOT_EMPTY")
        if plc_snapshot.get("d200") != 10 or plc_snapshot.get("d270") != 0:
            conflicts.append("BOOT_HOLD_AUTO_IDLE_NOT_READY")
    else:
        conflicts.append("BOOT_HOLD_310_NOT_OBSERVED")
    if any(plc_snapshot.get(key) for key in
           ("active_identity", "terminal_identity", "quarantine_identity")):
        conflicts.append("PLC_IDENTITY_NOT_EMPTY")
    unresolved = [state for state in lifecycle_states
                  if state in ("SENT", "ACKNOWLEDGED", "ACCEPTED", "EXECUTING",
                               "UNCERTAIN", "NEEDS_RECONCILIATION")]
    if unresolved:
        conflicts.append("DURABLE_JOURNAL_HAS_UNRESOLVED_JOB")
    if not journal_proof.get("valid") or journal_proof.get("count", 0) <= 0:
        conflicts.append("DURABLE_JOURNAL_PROOF_REQUIRED")
    if operator.get("role") != "MANAGER" or not operator.get("id"):
        conflicts.append("RECOVERY_MANAGER_CONFIRMATION_REQUIRED")
    evidence = dict(build_id=plc_snapshot.get("build_id"),
                    journal_head_hash=journal_proof.get("head"),
                    snapshot_hash=sha256(_canonical(plc_snapshot).encode()).hexdigest(),
                    operator_id=operator.get("id"), evaluated_at_utc=_utc())
    return dict(status="EMPTY_RECONCILED" if not conflicts else "BLOCKED_CONFLICT",
                allowed=not conflicts, conflicts=conflicts, evidence=evidence,
                recovery_write_performed=False, boot_hold310=boot_hold)


def reconcile_partial_bootstrap(*, plc_snapshot, recovery_state, journal_proof,
                                operator, previous_bootstrap=None,
                                unresolved_jobs=(), executor_build=BUILD_ID):
    """Prove the exact cold-boot HOLD310 state for one Epoch bootstrap.

    A GX download/cold restart deliberately recreates 900/900/310 and M896.
    The existing recovery attempt remains immutable and non-retryable; the
    separately authenticated M410 transaction must consume this new HOLD and
    install the PLC-owned active identity in one scan.
    """
    snapshot = plc_snapshot or {}
    operator = operator or {}
    conflicts = []
    if snapshot.get("coherent") is not True or snapshot.get("stale") is True:
        conflicts.append("PLC_SNAPSHOT_NOT_COHERENT_FRESH")
    if snapshot.get("build_id") != executor_build:
        conflicts.append("EXECUTOR_BUILD_MISMATCH")
    if recovery_state != "PARTIAL_UNRESOLVED":
        conflicts.append("RECOVERY_PARTIAL_EVIDENCE_REQUIRED")
    if snapshot.get("bridge_words", [])[:7] != [900, 900, 310, 0, 0, 0, 1]:
        conflicts.append("COLD_BOOT_HOLD_310_NOT_EXACT")
    bits = snapshot.get("commissioning_bits") or {}
    if (bits.get("m892") is not False or bits.get("m897") is not False
            or bits.get("m410") is not False or bits.get("m896") is not True):
        conflicts.append("COLD_BOOT_HOLD_BITS_NOT_EXACT")
    previous_bootstrap = previous_bootstrap or {}
    active_epoch, active_lease = snapshot.get("epoch"), snapshot.get("lease")
    predecessor_epoch = 0
    if active_lease != 0:
        conflicts.append("ACTIVE_LEASE_NOT_ZERO")
    if active_epoch == 0:
        predecessor_epoch = 0
    elif (previous_bootstrap.get("state") == "COMMITTED"
            and previous_bootstrap.get("epoch") == active_epoch
            and isinstance(active_epoch, int) and active_epoch not in (0, 0xffffffff)):
        predecessor_epoch = active_epoch
    else:
        conflicts.append("STALE_EPOCH_NOT_DURABLY_COMMITTED")
    if snapshot.get("d200") != 10 or snapshot.get("d270") != 0:
        conflicts.append("AUTO_IDLE_NOT_READY")
    executor = snapshot.get("executor") or {}
    if executor.get("executor_state") != 0:
        conflicts.append("EXECUTOR_NOT_IDLE")
    timeouts = snapshot.get("bridge_timeouts") or []
    if len(timeouts) != 2 or any(type(value) is not int or value <= 0 for value in timeouts):
        conflicts.append("BRIDGE_TIMEOUTS_NOT_APPROVED_POSITIVE")
    if snapshot.get("accepted_count") != 0 or snapshot.get("history_high_water") != 0:
        conflicts.append("PLC_HISTORY_NOT_EMPTY")
    if snapshot.get("ack_words") != [0] * 16:
        conflicts.append("MAILBOX_ACK_NOT_EMPTY")
    if any(snapshot.get(key) for key in ("active_identity", "queue_identity",
                                         "quarantine_identity", "terminal_identity")):
        conflicts.append("PLC_IDENTITY_NOT_EMPTY")
    if unresolved_jobs:
        conflicts.append("DURABLE_JOURNAL_HAS_UNRESOLVED_JOB")
    if not journal_proof.get("valid") or journal_proof.get("count", 0) <= 0:
        conflicts.append("DURABLE_JOURNAL_PROOF_REQUIRED")
    if operator.get("role") != "MANAGER" or not operator.get("id"):
        conflicts.append("BOOTSTRAP_MANAGER_CONFIRMATION_REQUIRED")
    evidence = dict(build_id=snapshot.get("build_id"),
        recovery_state=recovery_state, journal_head_hash=journal_proof.get("head"),
        snapshot_hash=sha256(_canonical(snapshot).encode()).hexdigest(),
        predecessor_epoch=predecessor_epoch,
        previous_bootstrap_event_hash=previous_bootstrap.get("terminal_event_hash"),
        unresolved_job_count=len(tuple(unresolved_jobs)),
        operator_id=operator.get("id"), evaluated_at_utc=_utc())
    return dict(status="BOOT_HOLD_READY" if not conflicts else "BLOCKED_CONFLICT",
                allowed=not conflicts, conflicts=conflicts, evidence=evidence,
                plc_write_performed=False)


def legacy_sequence1_evidence(path):
    """Link the immutable legacy TEST ledger without rewriting its history.

    The old runner recorded ``UNCERTAIN_PLC_EPOCH_CHANGED`` even though its
    stored ACK contains a fully correlated ACCEPTED_TEST image.  This function
    proves only that protocol fact.  A manager decision and current empty PLC
    proof are still required before recovery.
    """
    path = Path(path)
    result = dict(valid=False, legacy_path=str(path), sequence=1,
                  terminal_decision="UNRESOLVED")
    try:
        raw = path.read_bytes()
        rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
        prepared = next(row for row in reversed(rows)
                        if row.get("state") == "PREPARED" and row.get("sequence") == 1)
        outcome = next(row for row in reversed(rows)
                       if row.get("sequence") == 1 and row.get("ack_words"))
        ack = validate_ack_snapshot(outcome["ack_words"])
        correlated = (ack[2] == 1 and ack[3] == 1
                      and get32(ack, 4) == prepared["epoch"]
                      and get32(ack, 6) == prepared["lease"] + 1
                      and get32(ack, 8) == prepared["sequence"]
                      and get32(ack, 10) == prepared["payload_crc32"]
                      and get32(ack, 12) == prepared["accepted_count_before"] + 1)
        if not correlated or outcome.get("state") != "UNCERTAIN_PLC_EPOCH_CHANGED":
            raise ValueError("Legacy ACK is not the reviewed Sequence 1 evidence")
        result.update(valid=True, row_count=len(rows), legacy_sha256=sha256(raw).hexdigest(),
                      legacy_recorded_state=outcome["state"],
                      protocol_evidence="CORRELATED_ACCEPTED_TEST",
                      epoch=prepared["epoch"], lease_before=prepared["lease"],
                      lease_after=get32(ack, 6), payload_crc32=prepared["payload_crc32"],
                      accepted_count_after=get32(ack, 12), physical_done="NOT_CLAIMED")
    except (OSError, ValueError, KeyError, StopIteration, UnicodeError,
            json.JSONDecodeError, TypeError):
        result["reason"] = "LEGACY_SEQUENCE1_EVIDENCE_INVALID"
    return result


def read_reconciliation_snapshot(exchange, *, bit_exchange=None):
    """Read one coherent, read-only HOLD310/Executor/terminal observation.

    The supplied exchange is the already-authorized single MC client.  No
    write frame can be built here.  Seqlocks are sampled around their payloads,
    and queue/bridge blocks are read twice to reject scan-boundary mixtures.
    """
    if not callable(exchange):
        raise TypeError("Callable MC exchange required")
    bit_exchange = exchange if bit_exchange is None else bit_exchange
    if not callable(bit_exchange):
        raise TypeError("Callable MC bit exchange required")

    def read(address, count):
        frame = build_mailbox_frame(address, count,
                                    allowlist=((address, address + count - 1),))
        return parse_mailbox_response(exchange(frame), count=count)

    def read_bits(address, count):
        frame = build_m_bit_frame(address, count,
                                  allowlist=((address, address + count - 1),))
        return parse_m_bit_response(bit_exchange(frame), count=count)

    captured_at_utc = _utc()
    # D3716 changes every PLC scan, so a lock-before/many-datagrams/lock-after
    # sequence can never close on a running CPU.  D3700..D3783 is one MC batch:
    # the embedded even seqlock and decoder checks validate that one image.
    status_block = read(3700, 84)
    status_head, active = status_block[:20], status_block[20:]
    terminal_first = read(4000, 71)
    terminal_second = read(4000, 71)
    bridge_queue_first = read(3100, 87)
    bridge_queue_second = read(3100, 87)
    queue_first, bridge_first = bridge_queue_first[:64], bridge_queue_first[80:87]
    queue_second, bridge_second = bridge_queue_second[:64], bridge_queue_second[80:87]
    retired_first = read(3000, 64)
    retired_second = read(3000, 64)
    history_first = read(1470, 14)
    history_second = read(1470, 14)
    bridge_timeouts_first, executor_timeouts_first = read(3195, 2), read(3910, 5)
    bridge_timeouts_second, executor_timeouts_second = read(3195, 2), read(3910, 5)
    ack_first, ack_second = read(1100, 16), read(1100, 16)
    d200_first, d270_first = read(200, 1)[0], read(270, 1)[0]
    recovery_bits_first = read_bits(892, 6)
    executor_ready_first = read_bits(1302, 6)
    motion_only_first = read_bits(1314, 6)
    commissioning_bits_first = read_bits(1339, 2)
    bootstrap_first = read(4180, 21)
    bootstrap_request_first = read_bits(410, 1)
    d200_second, d270_second = read(200, 1)[0], read(270, 1)[0]
    recovery_bits_second = read_bits(892, 6)
    executor_ready_second = read_bits(1302, 6)
    motion_only_second = read_bits(1314, 6)
    commissioning_bits_second = read_bits(1339, 2)
    bootstrap_second = read(4180, 21)
    bootstrap_request_second = read_bits(410, 1)
    terminal, terminal_lock = terminal_first[:70], terminal_first[70]
    epoch_lease = history_first[10:14]
    accepted_count = history_first[0]
    history_high_water = history_first[4] | history_first[5] << 16
    status = decode_status_words(status_block, source="PLC_MC_READ",
                                 captured_at_utc=captured_at_utc)
    coherent = (not status_head[16] & 1 and status["snapshot_valid"] is True
                and terminal_first == terminal_second
                and bridge_first == bridge_second and queue_first == queue_second
                and retired_first == retired_second and history_first == history_second
                and bridge_timeouts_first == bridge_timeouts_second
                and executor_timeouts_first == executor_timeouts_second
                and ack_first == ack_second
                and (d200_first, d270_first) == (d200_second, d270_second)
                and recovery_bits_first == recovery_bits_second
                and executor_ready_first == executor_ready_second
                and motion_only_first == motion_only_second
                and commissioning_bits_first == commissioning_bits_second
                and bootstrap_first == bootstrap_second
                and bootstrap_request_first == bootstrap_request_second)
    epoch = epoch_lease[0] | epoch_lease[1] << 16
    lease = epoch_lease[2] | epoch_lease[3] << 16
    nonzero = lambda values: list(values) if any(values) else None
    return dict(schema_version="plc-reconciliation-snapshot/v1", coherent=coherent,
                captured_at_utc=captured_at_utc,
                stale=False, build_id=status["build_id"], executor=status,
                epoch=epoch, lease=lease, accepted_count=accepted_count,
                bridge_words=bridge_first, active_identity=nonzero(active),
                terminal_identity=nonzero(terminal[:64]),
                quarantine_identity=nonzero(retired_first),
                queue_identity=nonzero(queue_first), retired_identity=nonzero(retired_first),
                status_seqlock=status_head[16], terminal_seqlock=terminal_lock,
                history_high_water=history_high_water, ack_words=ack_first,
                bridge_timeouts=bridge_timeouts_second,
                executor_timeouts=executor_timeouts_second,
                epoch_bootstrap_words=bootstrap_second,
                epoch_bootstrap=dict(staged_epoch=get32(bootstrap_second, 0),
                    staged_lease=get32(bootstrap_second, 2),
                    staged_transaction_id=get32(bootstrap_second, 4),
                    duplicate_epoch=get32(bootstrap_second, 10),
                    duplicate_lease=get32(bootstrap_second, 12),
                    duplicate_transaction_id=get32(bootstrap_second, 14),
                    accepted_epoch=get32(bootstrap_second, 16),
                    accepted_transaction_id=get32(bootstrap_second, 18),
                    status=bootstrap_second[20], request=bootstrap_request_second[0]),
                d200=d200_second, d270=d270_second,
                commissioning_bits=dict(m892=recovery_bits_second[0], m893=recovery_bits_second[1],
                    m894=recovery_bits_second[2], m895=recovery_bits_second[3],
                    m896=recovery_bits_second[4], m897=recovery_bits_second[5],
                    m1302=executor_ready_second[0], m1305=executor_ready_second[3],
                    m1306=executor_ready_second[4], m1307=executor_ready_second[5],
                    m1314=motion_only_second[0], m1315=motion_only_second[1],
                    m1316=motion_only_second[2], m1317=motion_only_second[3],
                    m1318=motion_only_second[4], m1319=motion_only_second[5],
                    m1339=commissioning_bits_second[0],
                    m1340=commissioning_bits_second[1], m410=bootstrap_request_second[0]),
                plc_write_performed=False)
