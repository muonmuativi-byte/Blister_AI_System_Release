"""Offline Phase09C lifecycle/queue around the existing V2 TEST sender.

Real Vision Candidates are durably recorded and fail closed. Only independent
SIMULATED_TEST fixtures may enter the existing Mailbox V2 simulator. Receipt
ACK never implies PLC active, motion done, or job done.
"""
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import time

from gateway.job_candidates import (VERSION as CANDIDATE_VERSION, attach_quality_result,
                                    candidate_id, gateway_admission)
from gateway.plc.result_mailbox import TX, encode_production_record
from gateway.plc.mc_udp import (build_mailbox_frame, parse_mailbox_response,
                                build_m_bit_frame, parse_m_bit_response, MCReadError)
from gateway.plc.production_authority import read_reconciliation_snapshot


STATES = ('OBSERVED', 'CANDIDATE', 'QUALITY_EVALUATED', 'ELIGIBLE', 'INELIGIBLE',
          'QUEUED', 'SENT', 'MAILBOX_ACKED', 'PLC_JOB_ACTIVE', 'MOTION_DONE',
          'JOB_DONE', 'FAILED', 'EXPIRED')
TERMINAL = {'INELIGIBLE', 'JOB_DONE', 'FAILED', 'EXPIRED'}
TRANSITIONS = {
    None: {'OBSERVED'}, 'OBSERVED': {'CANDIDATE'},
    'CANDIDATE': {'QUALITY_EVALUATED', 'CANDIDATE', 'FAILED'},
    'QUALITY_EVALUATED': {'ELIGIBLE', 'INELIGIBLE'},
    'ELIGIBLE': {'QUEUED', 'EXPIRED'},
    'QUEUED': {'QUEUED', 'SENT', 'FAILED', 'EXPIRED'},
    'SENT': {'SENT', 'MAILBOX_ACKED', 'FAILED'},
    'MAILBOX_ACKED': {'MAILBOX_ACKED', 'PLC_JOB_ACTIVE', 'FAILED'},
    'PLC_JOB_ACTIVE': {'PLC_JOB_ACTIVE', 'MOTION_DONE', 'JOB_DONE', 'FAILED', 'EXPIRED'},
    'MOTION_DONE': {'JOB_DONE', 'FAILED'},
    'INELIGIBLE': {'INELIGIBLE'}, 'JOB_DONE': {'JOB_DONE'},
    'FAILED': {'FAILED'}, 'EXPIRED': {'EXPIRED'},
}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def identity_key(record):
    values = [record.get(k) for k in ('vision_session_id', 'tracking_generation', 'object_uid')]
    if any(not isinstance(v, str) or not v for v in values):
        raise ValueError('Session/generation/object UID identity required')
    return '/'.join(values)


class LifecycleLedger:
    """Append-only, hash-chained JSONL. One current state per full identity."""
    def __init__(self, path, *, clock_ns=time.time_ns, persist=True):
        self.path, self.clock_ns, self.persist = Path(path), clock_ns, bool(persist)
        if self.persist:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.events, self.current, self.payload_digest = [], {}, {}
        previous = '0'*64
        if self.persist and self.path.exists():
            for expected, line in enumerate(self.path.read_text(encoding='utf-8').splitlines(), 1):
                event = json.loads(line)
                digest = event.pop('event_hash')
                if (event.get('event_index') != expected or event.get('previous_hash') != previous
                        or sha256(_canonical(event).encode()).hexdigest() != digest):
                    raise ValueError('Lifecycle ledger is truncated, reordered, or modified')
                event['event_hash'] = digest
                self.events.append(event)
                previous = digest
                self.current[event['identity_key']] = event['state']
                if event['event'] == 'CANDIDATE_RECORDED':
                    self.payload_digest[event['identity_key']] = event['payload_sha256']
        self._last_hash = previous

    def append(self, key, state, event, **details):
        if state not in STATES:
            raise ValueError('Unknown lifecycle state')
        previous = self.current.get(key)
        if state not in TRANSITIONS.get(previous, set()):
            raise ValueError(f'Invalid lifecycle transition {previous}->{state}')
        row = dict(event_index=len(self.events)+1, timestamp_ns=self.clock_ns(),
                   identity_key=key, previous_state=previous, state=state,
                   event=event, previous_hash=self._last_hash, **deepcopy(details))
        row['event_hash'] = sha256(_canonical(row).encode()).hexdigest()
        if self.persist:
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(_canonical(row)+'\n')
                stream.flush()
                os.fsync(stream.fileno())
        self.events.append(row)
        self.current[key], self._last_hash = state, row['event_hash']
        return deepcopy(row)

    def record_candidate(self, candidate):
        if candidate.get('schema_version') != CANDIDATE_VERSION:
            raise ValueError('Unsupported Candidate version')
        key = identity_key(candidate)
        if candidate.get('job_id') != candidate_id(candidate['observation']):
            raise ValueError('Candidate ID does not match full Vision identity')
        digest = sha256(_canonical(candidate).encode()).hexdigest()
        known = self.payload_digest.get(key)
        if known:
            if known != digest:
                raise ValueError('Same identity has conflicting Candidate payload')
            return dict(status='DUPLICATE_CANDIDATE', identity_key=key,
                        state=self.current[key], payload_sha256=digest)
        self.append(key, 'OBSERVED', 'OBSERVATION_ACCEPTED_FOR_AUDIT',
                    source=candidate.get('source'), job_id=candidate['job_id'])
        self.append(key, 'CANDIDATE', 'CANDIDATE_RECORDED', source=candidate.get('source'),
                    job_id=candidate['job_id'], payload_sha256=digest,
                    quality_status=candidate.get('quality_status', 'UNKNOWN'),
                    timing_status=candidate.get('timing', {}).get('status', 'UNKNOWN'))
        self.payload_digest[key] = digest
        admission = gateway_admission(candidate)
        self.append(key, 'CANDIDATE', 'PRODUCTION_ADMISSION_BLOCKED',
                    eligibility='UNKNOWN_NOT_EVALUATED', admission=admission)
        return dict(status='CANDIDATE_RECORDED_BLOCKED', identity_key=key,
                    state='CANDIDATE', admission=admission)


class MailboxWriterOwner:
    """OS-released single-writer lease; lock lifetime covers a gateway session."""
    def __init__(self, path):
        self.path, self.stream, self.active = Path(path), None, False

    def __enter__(self):
        import msvcrt
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open('a+b')
        if not self.path.stat().st_size:
            self.stream.write(b'0'); self.stream.flush()
        self.stream.seek(0)
        try:
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.stream.close(); self.stream = None
            raise RuntimeError('Mailbox writer is already owned by another gateway') from exc
        self.active = True
        return self

    def __exit__(self, exc_type, exc, traceback):
        import msvcrt
        if self.active:
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
        self.active = False
        if self.stream:
            self.stream.close()


class CommissioningBitOwner:
    """Bounded recovery/commissioning writes under the Mailbox writer lock.

    Every assertion is audited before the first datagram.  A missing response
    is UNCERTAIN and is never automatically retried.  Deasserting a permit is
    a separate, audited operation and cannot create motion.
    """
    def __init__(self, exchange, owner, audit, *, clock=time.monotonic,
                 sleep=time.sleep, timeout_s=3.0):
        if not callable(exchange) or not isinstance(owner, MailboxWriterOwner):
            raise TypeError('Existing exchange and MailboxWriterOwner required')
        if not hasattr(audit, 'append'):
            raise TypeError('Durable AuthorityAudit required')
        self.exchange, self.owner, self.audit = exchange, owner, audit
        self.clock, self.sleep, self.timeout_s = clock, sleep, float(timeout_s)

    def _audit(self, event, grant, details):
        actor = grant.get('operator_id')
        return self.audit.append(event, actor_id=actor,
            actor_name=grant.get('operator_name') or actor, details=details)

    def _write_bit_once(self, address, value):
        frame = build_m_bit_frame(address, 1, allowlist=((address, address),),
                                  values=[bool(value)])
        return parse_m_bit_response(self.exchange(frame), write=True)

    def _read_bits_once(self, address, count):
        frame = build_m_bit_frame(address, count,
                                  allowlist=((address, address + count - 1),))
        return parse_m_bit_response(self.exchange(frame), count=count)

    def _read_commissioning_approval(self, address):
        """Read one approval through an exact live-allowlisted group image."""
        if address in (1305, 1307):
            values = self._read_bits_once(1302, 6)
            return values[address - 1302], {'address':1302, 'count':6}
        if address == 1314:
            values = self._read_bits_once(1314, 6)
            return values[0], {'address':1314, 'count':6}
        raise ValueError('Commissioning approval is outside grouped read contract')

    def _write_words_once(self, address, words):
        frame = build_mailbox_frame(address, len(words),
            allowlist=((address, address + len(words) - 1),), words=words)
        return parse_mailbox_response(self.exchange(frame), write=True)

    def _read_words_once(self, address, count):
        frame = build_mailbox_frame(address, count,
            allowlist=((address, address + count - 1),))
        return parse_mailbox_response(self.exchange(frame), count=count)

    def _require_owner(self, grant):
        if not self.owner.active:
            raise PermissionError('Single Mailbox writer lock is not owned')
        if (grant.get('operator_role') != 'MANAGER' or not grant.get('operator_id')
                or grant.get('one_job') is not True or grant.get('revoked') is not False):
            raise PermissionError('Active authenticated manager grant required')

    def recover_boot_hold(self, preflight, grant):
        self._require_owner(grant)
        if preflight.get('allowed') is not True or preflight.get('status') != 'EMPTY_RECONCILED':
            raise PermissionError('Fresh EMPTY_RECONCILED preflight required')
        details = dict(kind='BOOT_HOLD_310_EMPTY_RECONCILED',
                       evidence=deepcopy(preflight.get('evidence')),
                       automatic_retry=False, physical_done='NOT_CLAIMED')
        self._audit('RECOVERY_PREPARED', grant, details)
        attempted = []
        try:
            # M897 alone has no decision.  M892 is asserted last so the Ladder
            # can accept only the complete EMPTY_RECONCILED request.
            self._write_bit_once(897, True); attempted.append('M897_ON')
            self._write_bit_once(892, True); attempted.append('M892_ON')
        except (OSError, MCReadError, ValueError) as exc:
            result = dict(state='RECOVERY_UNCERTAIN_WRITE_RESPONSE', attempted=attempted,
                          automatic_retry=False, error_type=type(exc).__name__)
            self._audit('RECOVERY_UNCERTAIN', grant, result)
            return result
        deadline = self.clock() + self.timeout_s
        while self.clock() < deadline:
            try:
                snapshot = read_reconciliation_snapshot(self.exchange)
                bits = snapshot.get('commissioning_bits') or {}
                if (snapshot.get('coherent') is True
                        and snapshot.get('bridge_words', [])[:3] == [0, 0, 0]
                        and all(bits.get(key) is False for key in ('m892', 'm896', 'm897'))
                        and snapshot.get('epoch') not in (None, 0, 0xffffffff)
                        and snapshot.get('lease') not in (None, 0, 0xffffffff)
                        and not any(snapshot.get(key) for key in
                            ('active_identity', 'queue_identity', 'quarantine_identity',
                             'terminal_identity'))):
                    result = dict(state='RECOVERY_COMMITTED', attempted=attempted,
                                  epoch=snapshot['epoch'], lease=snapshot['lease'],
                                  snapshot_captured_at_utc=snapshot['captured_at_utc'],
                                  physical_done='NOT_CLAIMED')
                    self._audit('RECOVERY_COMMITTED', grant, result)
                    return result
            except (OSError, MCReadError, ValueError, KeyError, TypeError):
                pass
            self.sleep(min(.05, max(0, deadline - self.clock())))
        result = dict(state='RECOVERY_UNCERTAIN_READBACK', attempted=attempted,
                      automatic_retry=False, physical_done='NOT_CLAIMED')
        self._audit('RECOVERY_UNCERTAIN', grant, result)
        return result

    @staticmethod
    def _dword_words(value):
        value = int(value) & 0xffffffff
        return [value & 0xffff, value >> 16]

    def bootstrap_epoch_resume(self, preflight, grant, identity):
        """Stage and consume one PLC-owned Epoch bootstrap transaction.

        Staging has no runtime effect. M410 is asserted exactly once and only
        after two identical copies are present. A lost request response is
        terminally UNCERTAIN and is never resent automatically.
        """
        self._require_owner(grant)
        if preflight.get('allowed') is not True or preflight.get('status') != 'BOOT_HOLD_READY':
            raise PermissionError('Fresh cold-boot HOLD310 bootstrap preflight required')
        epoch, lease = identity.get('epoch'), identity.get('lease')
        transaction_id = identity.get('transaction_id')
        predecessor_epoch = identity.get('predecessor_epoch')
        if (not all(isinstance(value, int) for value in
                    (epoch, lease, transaction_id, predecessor_epoch))
                or epoch in (0, 0xffffffff, 1793608617) or lease != 1
                or transaction_id in (0, 0xffffffff)
                or predecessor_epoch == 0xffffffff or epoch == predecessor_epoch):
            raise ValueError('Invalid or retired Epoch bootstrap identity')
        staged = (self._dword_words(epoch) + self._dword_words(lease)
                  + self._dword_words(transaction_id)
                  + self._dword_words(predecessor_epoch))
        details = dict(kind='EPOCH_BOOTSTRAP_RESUME', epoch=epoch, lease=lease,
            transaction_id=transaction_id,
            predecessor_epoch=predecessor_epoch,
            allocation_event_hash=identity.get('allocation_event_hash'),
            preflight_evidence=deepcopy(preflight.get('evidence')),
            automatic_retry=False, physical_done='NOT_CLAIMED')
        self._audit('EPOCH_BOOTSTRAP_PREPARED', grant, details)
        request_attempted = False
        write_attempt_count = 0
        try:
            write_attempt_count += 1
            self._write_words_once(4180, staged)
            write_attempt_count += 1
            self._write_words_once(4188, staged)
            request_attempted = True
            write_attempt_count += 1
            self._write_bit_once(410, True)
        except (OSError, MCReadError, ValueError) as exc:
            state = ('EPOCH_BOOTSTRAP_UNCERTAIN_WRITE_RESPONSE' if request_attempted
                     else 'EPOCH_BOOTSTRAP_REJECTED_PRE_REQUEST')
            result = dict(state=state, epoch=epoch, lease=lease,
                transaction_id=transaction_id, request_attempted=request_attempted,
                write_attempt_count=write_attempt_count,
                automatic_retry=False, error_type=type(exc).__name__)
            self._audit('EPOCH_BOOTSTRAP_UNCERTAIN' if request_attempted
                        else 'EPOCH_BOOTSTRAP_REJECTED', grant, result)
            return result
        deadline = self.clock() + self.timeout_s
        while self.clock() < deadline:
            try:
                snapshot = read_reconciliation_snapshot(self.exchange)
                ack = snapshot.get('epoch_bootstrap') or {}
                if (snapshot.get('coherent') is True and ack.get('status') == 1
                        and ack.get('request') is False
                        and ack.get('accepted_epoch') == epoch
                        and ack.get('accepted_transaction_id') == transaction_id
                        and snapshot.get('epoch') == epoch and snapshot.get('lease') == lease):
                    result = dict(state='EPOCH_BOOTSTRAP_COMMITTED', epoch=epoch,
                        lease=lease, transaction_id=transaction_id,
                        write_attempt_count=write_attempt_count,
                        snapshot_captured_at_utc=snapshot.get('captured_at_utc'),
                        automatic_retry=False, physical_done='NOT_CLAIMED')
                    self._audit('EPOCH_BOOTSTRAP_COMMITTED', grant, result)
                    return result
                if (snapshot.get('coherent') is True and ack.get('status') == 2
                        and ack.get('request') is False):
                    result = dict(state='EPOCH_BOOTSTRAP_REJECTED', epoch=epoch,
                        lease=lease, transaction_id=transaction_id,
                        write_attempt_count=write_attempt_count,
                        automatic_retry=False, physical_done='NOT_CLAIMED')
                    self._audit('EPOCH_BOOTSTRAP_REJECTED', grant, result)
                    return result
            except (OSError, MCReadError, ValueError, KeyError, TypeError):
                pass
            self.sleep(min(.05, max(0, deadline - self.clock())))
        result = dict(state='EPOCH_BOOTSTRAP_UNCERTAIN_READBACK', epoch=epoch,
            lease=lease, transaction_id=transaction_id, request_attempted=True,
            write_attempt_count=write_attempt_count,
            automatic_retry=False, physical_done='NOT_CLAIMED')
        self._audit('EPOCH_BOOTSTRAP_UNCERTAIN', grant, result)
        return result

    def set_static_commissioning_approvals(self, enabled, grant, *, expected_job_id):
        """Own the bounded Static Class2 approval window.

        M1306/M1319 remain production-only and are never written here.  M1314
        is asserted last and cleared first so a partial request cannot silently
        create READY.  Any lost response is terminally uncertain and is never
        retried automatically.
        """
        self._require_owner(grant)
        if (grant.get('authority_kind') != 'STATIC_COMMISSIONING'
                or grant.get('job_id') != expected_job_id):
            raise PermissionError('Static commissioning grant identity mismatch')
        enabled = bool(enabled)
        event = ('STATIC_APPROVAL_PREPARED' if enabled
                 else 'STATIC_APPROVAL_WITHDRAWAL_PREPARED')
        details = dict(job_id=expected_job_id, enabled=enabled,
            approvals={'m1305_qd75_interface':enabled,
                       'm1307_auto_safety':enabled,
                       'm1314_static_class2_5_6_5':enabled},
            production_approvals={'m1306':False,'m1319':False},
            expires_at_utc=grant.get('expires_at_utc'), automatic_retry=False)
        self._audit(event, grant, details)
        order = (1305, 1307, 1314) if enabled else (1314, 1307, 1305)
        attempted = []
        step_readback = []
        try:
            for address in order:
                attempted.append(address)
                self._write_bit_once(address, enabled)
                if not enabled:
                    observed_step, source = self._read_commissioning_approval(address)
                    step_readback.append({'address':address, 'observed':observed_step,
                                          'group_read':source})
                    if observed_step is not False:
                        raise ValueError(f'M{address} withdrawal readback did not clear')
            ready_bits = self._read_bits_once(1302, 6)
            mode_bits = self._read_bits_once(1314, 6)
        except (OSError, MCReadError, ValueError) as exc:
            result = dict(state='STATIC_APPROVAL_UNCERTAIN', enabled=enabled,
                attempted=attempted, step_readback=step_readback, automatic_retry=False,
                error_type=type(exc).__name__)
            self._audit('STATIC_APPROVAL_UNCERTAIN', grant, result)
            return result
        observed = dict(m1302=ready_bits[0], m1305=ready_bits[3],
            m1306=ready_bits[4], m1307=ready_bits[5], m1314=mode_bits[0],
            m1319=mode_bits[5])
        expected = (observed['m1305'] is enabled and observed['m1307'] is enabled
                    and observed['m1314'] is enabled
                    and observed['m1306'] is False and observed['m1319'] is False)
        if not expected:
            result = dict(state='STATIC_APPROVAL_UNCERTAIN_READBACK', enabled=enabled,
                attempted=attempted, step_readback=step_readback,
                observed=observed, automatic_retry=False)
            self._audit('STATIC_APPROVAL_UNCERTAIN', grant, result)
            return result
        result = dict(state=('STATIC_APPROVAL_COMMITTED' if enabled
                             else 'STATIC_APPROVAL_WITHDRAWN'),
            enabled=enabled, attempted=attempted, observed=observed,
            step_readback=step_readback, automatic_retry=False)
        self._audit(result['state'], grant, result)
        return result

    def resume_static_commissioning_withdrawal(self, grant, *, expected_job_id):
        """Continue only the proven M1314-off partial withdrawal.

        M1314 is observation-only here.  This method can write M1307 then M1305
        once each, with exact grouped readback after every write.  Any uncertain
        response is terminal and must not be retried automatically.
        """
        self._require_owner(grant)
        if (grant.get('authority_kind') != 'STATIC_COMMISSIONING'
                or grant.get('job_id') != expected_job_id):
            raise PermissionError('Static commissioning grant identity mismatch')
        mode_bits = self._read_bits_once(1314, 6)
        if mode_bits[0] is not False or mode_bits[5] is not False:
            raise ValueError('M1314/M1319 must be OFF before partial withdrawal resume')
        details = dict(job_id=expected_job_id, m1314_observed_off=True,
            remaining_order=[1307,1305], automatic_retry=False)
        self._audit('STATIC_APPROVAL_WITHDRAWAL_RESUME_PREPARED', grant, details)
        attempted, step_readback = [], []
        try:
            for address in (1307, 1305):
                attempted.append(address)
                self._write_bit_once(address, False)
                observed, source = self._read_commissioning_approval(address)
                step_readback.append({'address':address, 'observed':observed,
                                      'group_read':source})
                if observed is not False:
                    raise ValueError(f'M{address} resume readback did not clear')
            ready_bits = self._read_bits_once(1302, 6)
            mode_bits = self._read_bits_once(1314, 6)
        except (OSError, MCReadError, ValueError) as exc:
            result = dict(state='STATIC_APPROVAL_WITHDRAWAL_RESUME_UNCERTAIN',
                attempted=attempted, step_readback=step_readback,
                error_type=type(exc).__name__, automatic_retry=False)
            self._audit('STATIC_APPROVAL_WITHDRAWAL_RESUME_UNCERTAIN', grant, result)
            return result
        observed = dict(m1305=ready_bits[3], m1306=ready_bits[4],
            m1307=ready_bits[5], m1314=mode_bits[0], m1319=mode_bits[5])
        if not all(observed[name] is False for name in observed):
            result = dict(state='STATIC_APPROVAL_WITHDRAWAL_RESUME_UNCERTAIN_READBACK',
                attempted=attempted, step_readback=step_readback,
                observed=observed, automatic_retry=False)
            self._audit('STATIC_APPROVAL_WITHDRAWAL_RESUME_UNCERTAIN', grant, result)
            return result
        result = dict(state='STATIC_APPROVAL_WITHDRAWAL_RESUMED',
            attempted=attempted, step_readback=step_readback,
            observed=observed, automatic_retry=False)
        self._audit('STATIC_APPROVAL_WITHDRAWAL_RESUMED', grant, result)
        return result

    def set_motion_only_permit(self, enabled, grant, *, expected_job_id):
        self._require_owner(grant)
        if grant.get('job_id') != expected_job_id:
            raise PermissionError('Commissioning permit identity mismatch')
        event = 'MOTION_ONLY_PERMIT_ASSERTING' if enabled else 'MOTION_ONLY_PERMIT_WITHDRAWING'
        self._audit(event, grant, dict(job_id=expected_job_id, m1339=bool(enabled)))
        try:
            self._write_bit_once(1339, bool(enabled))
            observed = self._read_bits_once(1339, 2)[0]
            if observed is not bool(enabled):
                raise ValueError('M1339 readback did not match requested value')
        except (OSError, MCReadError, ValueError) as exc:
            result = dict(state='PERMIT_UNCERTAIN_WRITE_RESPONSE', m1339=bool(enabled),
                          automatic_retry=False, error_type=type(exc).__name__)
            self._audit('MOTION_ONLY_PERMIT_UNCERTAIN', grant, result)
            return result
        return dict(state='PERMIT_WRITE_ACKNOWLEDGED', m1339=bool(enabled),
                    automatic_retry=False)

    def cancel_motion_only_hold(self, snapshot, grant, *, expected_identity):
        self._require_owner(grant)
        executor = snapshot.get('executor') or {}
        executor_state = executor.get('executor_state')
        reason_code = executor.get('reason_code')
        bridge_words = (snapshot.get('bridge_words') or [])[:3]
        state_valid = (executor_state == 125 and reason_code == 1105) or (
            executor_state == 900 and reason_code == 1001 and bridge_words == [900, 900, 1105]
        )
        if (snapshot.get('coherent') is not True or not state_valid
                or snapshot.get('quarantine_identity') != expected_identity):
            raise PermissionError('Exact State125/Reason1105 quarantine identity required')
        self._audit('MOTION_ONLY_CANCELLATION_PREPARED', grant,
                    dict(job_id=grant.get('job_id'), decision='CANCELLED',
                         physical_done='NOT_CLAIMED'))
        attempted = []
        try:
            self._write_bit_once(897, True); attempted.append('M897_ON')
            self._write_bit_once(895, True); attempted.append('M895_ON')
        except (OSError, MCReadError, ValueError) as exc:
            result = dict(state='CANCELLATION_UNCERTAIN_WRITE_RESPONSE', attempted=attempted,
                          automatic_retry=False, error_type=type(exc).__name__)
            self._audit('MOTION_ONLY_CANCELLATION_UNCERTAIN', grant, result)
            return result
        deadline = self.clock() + self.timeout_s
        while self.clock() < deadline:
            try:
                after = read_reconciliation_snapshot(self.exchange)
                bits = after.get('commissioning_bits') or {}
                if (after.get('coherent') is True
                        and after.get('executor', {}).get('executor_state') == 0
                        and not after.get('quarantine_identity')
                        and all(bits.get(key) is False for key in ('m895', 'm897'))):
                    result = dict(state='MOTION_ONLY_CANCELLED_COMMITTED',
                                  attempted=attempted, physical_done='NOT_CLAIMED')
                    self._audit('MOTION_ONLY_CANCELLED_COMMITTED', grant, result)
                    return result
            except (OSError, MCReadError, ValueError, KeyError, TypeError):
                pass
            self.sleep(min(.05, max(0, deadline - self.clock())))
        result = dict(state='CANCELLATION_UNCERTAIN_READBACK', attempted=attempted,
                      automatic_retry=False, physical_done='NOT_CLAIMED')
        self._audit('MOTION_ONLY_CANCELLATION_UNCERTAIN', grant, result)
        return result

    def attest_motion_only_hold(self, snapshot, grant, *, expected_identity):
        """Capture operator/audit/time provenance for exact State125 identity."""
        self._require_owner(grant)
        executor = snapshot.get('executor') or {}
        executor_state = executor.get('executor_state')
        reason_code = executor.get('reason_code')
        bridge_words = (snapshot.get('bridge_words') or [])[:3]
        state_valid = (executor_state == 125 and reason_code == 1105) or (
            executor_state == 900 and reason_code == 1001 and bridge_words == [900, 900, 1105]
        )
        if (snapshot.get('coherent') is not True or not state_valid
                or snapshot.get('quarantine_identity') != expected_identity):
            raise PermissionError('Exact State125/Reason1105 quarantine identity required')
        prepared = self._audit('MOTION_ONLY_ATTESTATION_PREPARED', grant,
            dict(job_id=grant.get('job_id'), decision='OPERATOR_ATTESTED_MOTION_ONLY',
                 physical_done='NOT_CLAIMED'))
        operator_hash = int.from_bytes(sha256(grant['operator_id'].encode()).digest()[:4], 'little') or 1
        audit_id = int(prepared['event_hash'][:8], 16) or 1
        utc_seconds = int(time.time())
        words = [operator_hash & 0xffff, operator_hash >> 16,
                 audit_id & 0xffff, audit_id >> 16,
                 utc_seconds & 0xffff, utc_seconds >> 16]
        attempted = []
        try:
            self._write_words_once(4080, words); attempted.append('D4080_D4085')
            self._write_bit_once(1340, True); attempted.append('M1340_ON')
            self._write_bit_once(1340, False); attempted.append('M1340_OFF')
            first = self._read_words_once(4100, 76)
            second = self._read_words_once(4100, 76)
            if first != second:
                raise ValueError('Motion attestation readback changed')
            if (first[:64] != expected_identity or first[64:70] != words
                    or first[70] != 5 or first[71] != 1105
                    or first[72] != 6 or first[75] != 1):
                raise ValueError('Motion attestation full identity/provenance mismatch')
        except (OSError, MCReadError, ValueError) as exc:
            # One deassertion attempt is permitted because it only removes a
            # request.  It is not a retry of the attestation transaction.
            if 'M1340_ON' in attempted and 'M1340_OFF' not in attempted:
                try:
                    self._write_bit_once(1340, False); attempted.append('M1340_OFF_SAFETY')
                except (OSError, MCReadError, ValueError):
                    attempted.append('M1340_OFF_UNCERTAIN')
            result = dict(state='MOTION_ONLY_ATTESTATION_UNCERTAIN', attempted=attempted,
                          automatic_retry=False, error_type=type(exc).__name__,
                          physical_done='NOT_CLAIMED')
            self._audit('MOTION_ONLY_ATTESTATION_UNCERTAIN', grant, result)
            return result
        result = dict(state='MOTION_ONLY_ATTESTED', attempted=attempted,
                      operator_hash=operator_hash, audit_transaction_id=audit_id,
                      attestation_utc_seconds=utc_seconds, physical_done='NOT_CLAIMED')
        self._audit('MOTION_ONLY_ATTESTED', grant, result)
        return result


class OneJobProductionSender:
    """One explicitly authorized Source 2 transaction through the existing MC exchange.

    Construction is inert. ``send_one`` has no write retry and requires the OS
    writer lock, the evaluated WRITE+MOTION gates, an exact one-job grant and a
    durable AuthorityAudit. Executor readback is receipt evidence only; it does
    not imply QD75 completion or physical Job DONE.
    """
    def __init__(self, exchange, owner, audit, *, clock=time.monotonic,
                 sleep=time.sleep, readback_timeout_s=2.0):
        if not callable(exchange):
            raise TypeError('Existing callable MC exchange required')
        if not isinstance(owner, MailboxWriterOwner):
            raise TypeError('MailboxWriterOwner required')
        if not hasattr(audit, 'append') or not hasattr(audit, 'rows'):
            raise TypeError('Durable AuthorityAudit required')
        if (type(readback_timeout_s) not in (int, float) or isinstance(readback_timeout_s, bool)
                or not math.isfinite(readback_timeout_s) or not .1 <= readback_timeout_s <= 10):
            raise ValueError('Finite readback timeout 0.1..10 seconds required')
        self.exchange, self.owner, self.audit = exchange, owner, audit
        self.clock, self.sleep = clock, sleep
        self.readback_timeout_s = float(readback_timeout_s)
        self._used = False

    def _audit(self, event, grant, details):
        actor = grant.get('operator_id')
        return self.audit.append(event, actor_id=actor,
            actor_name=grant.get('operator_name') or actor, details=details)

    def _unresolved_prepared(self):
        pending = set()
        for row in self.audit.rows:
            details = row.get('details') or {}
            identity = details.get('transaction_identity')
            if row.get('event') == 'PRODUCTION_TX_PREPARED' and identity:
                pending.add(identity)
            elif row.get('event') in ('PRODUCTION_TX_CORRELATED',
                                      'PRODUCTION_TX_REJECTED',
                                      'PRODUCTION_TX_RECONCILED_REJECTED'):
                pending.discard(identity)
        return pending

    def send_one(self, record, sequence, epoch, lease, *, authority_evaluator, grant):
        if self._used:
            raise PermissionError('This sender instance already attempted its one Job')
        if not self.owner.active:
            raise PermissionError('Acquire the single MailboxWriterOwner before production send')
        if not callable(authority_evaluator):
            raise TypeError('Fresh authority evaluator callback required')
        authority = authority_evaluator()
        identity = authority.get('write_identity') or {}
        if authority.get('write_authorized') is not True or authority.get('motion_permitted') is not True:
            raise PermissionError('Fresh evaluated WRITE and MOTION authority required')
        if (grant.get('one_job') is not True or grant.get('revoked') is not False
                or not grant.get('job_id') or grant.get('job_id') != record.get('job_id')):
            raise PermissionError('Exact active one-Job grant does not match Source 2 record')
        if (identity.get('job_id') != record.get('job_id')
                or identity.get('epoch') != epoch or identity.get('lease') != lease):
            raise PermissionError('Fresh authority identity does not match transaction')
        if self._unresolved_prepared():
            raise PermissionError('Durable journal has an unresolved production transaction')
        words = encode_production_record(record, sequence, epoch, lease)
        transaction_identity = f'{epoch}:{lease}:{sequence}:{record["job_id"]}'
        prepared = dict(transaction_identity=transaction_identity, job_id=record['job_id'],
                        sequence=sequence, epoch=epoch, lease=lease,
                        payload_crc32=words[61] | words[62] << 16,
                        automatic_resend=False, motion_done='UNKNOWN', job_done='UNKNOWN')
        self._audit('PRODUCTION_TX_PREPARED', grant, prepared)
        self._used = True
        frames = (
            build_mailbox_frame(TX + 63, 1, allowlist=((TX, TX + 63),), words=[0]),
            build_mailbox_frame(TX, 63, allowlist=((TX, TX + 63),), words=words[:63]),
            build_mailbox_frame(TX + 63, 1, allowlist=((TX, TX + 63),), words=[words[63]]),
        )
        attempted = written = 0
        try:
            for frame in frames:
                attempted += 1
                parse_mailbox_response(self.exchange(frame), write=True)
                written += 1
        except (OSError, MCReadError, ValueError) as exc:
            result = {**prepared, 'state': 'UNCERTAIN_WRITE_RESPONSE',
                      'write_datagrams_attempted': attempted, 'write_count': written,
                      'plc_write_possible': attempted > 0, 'automatic_resend': False,
                      'error_type': type(exc).__name__}
            self._audit('PRODUCTION_TX_UNCERTAIN', grant, result)
            return result
        deadline = self.clock() + self.readback_timeout_s
        last_error = None
        while self.clock() < deadline:
            try:
                snapshot = read_reconciliation_snapshot(self.exchange)
                if (snapshot.get('coherent') is True
                        and snapshot.get('epoch') == epoch
                        and snapshot.get('lease') in (lease, lease + 1)):
                    from gateway.plc.production_authority import classify_correlated_receiver_ack
                    ack = classify_correlated_receiver_ack(snapshot, words)
                    if (ack is not None and ack.get('status_code') == 10
                            and snapshot.get('lease') == lease):
                        result = {**prepared, 'state': 'REJECTED_BY_PLC_RECEIVER',
                                  'receiver_ack': ack,
                                  'write_datagrams_attempted': attempted,
                                  'write_count': written, 'automatic_resend': False,
                                  'motion_done': 'NOT_CLAIMED',
                                  'job_done': 'NOT_CLAIMED'}
                        self._audit('PRODUCTION_TX_REJECTED', grant, result)
                        return result
                    locations = [name for name in ('active_identity', 'queue_identity',
                                 'retired_identity', 'terminal_identity')
                                 if snapshot.get(name) == words]
                    if locations:
                        result = {**prepared, 'state': 'PLC_RECEIVED_CORRELATED',
                                  'correlated_locations': locations,
                                  'executor_state': snapshot['executor'].get('executor_state'),
                                  'write_datagrams_attempted': attempted,
                                  'write_count': written, 'automatic_resend': False,
                                  'motion_done': 'UNKNOWN', 'job_done': 'UNKNOWN'}
                        self._audit('PRODUCTION_TX_CORRELATED', grant, result)
                        return result
            except (OSError, MCReadError, ValueError, KeyError, TypeError) as exc:
                last_error = type(exc).__name__
            self.sleep(min(.05, max(0, deadline - self.clock())))
        result = {**prepared, 'state': 'UNCERTAIN_EXECUTOR_READBACK',
                  'write_datagrams_attempted': attempted, 'write_count': written,
                  'plc_write_possible': True, 'automatic_resend': False,
                  'last_read_error': last_error, 'motion_done': 'UNKNOWN',
                  'job_done': 'UNKNOWN'}
        self._audit('PRODUCTION_TX_UNCERTAIN', grant, result)
        return result


class OfflineJobGateway:
    """PC queue + lifecycle. Sender remains the sole V2 transaction manager."""
    def __init__(self, sender, ledger, owner, *, queue_capacity=8, clock=time.monotonic):
        if sender.writer.mode != 'SIMULATED':
            raise PermissionError('Phase09C gateway is simulator-only')
        if type(queue_capacity) is not int or queue_capacity <= 0:
            raise ValueError('Positive PC queue capacity required')
        self.sender, self.ledger, self.owner = sender, ledger, owner
        self.queue_capacity, self.clock = queue_capacity, clock
        self.pending, self.uncertain = [], {}
        reservations = {}
        unknown = {}
        for event in self.ledger.events:
            if event['event'] == 'PC_TEST_QUEUE_RESERVED':
                reservations[event['identity_key']] = dict(key=event['identity_key'],
                    record=deepcopy(event['record']), created=event['created_clock_value'],
                    max_age_s=event['max_age_s'])
            if event['event'] == 'ACK_OUTCOME_UNKNOWN':
                unknown[event['identity_key']] = event['sequence']
        for key, item in reservations.items():
            state = self.ledger.current.get(key)
            if state == 'QUEUED':
                self.pending.append(item)
            elif state == 'SENT' and key in unknown:
                self.uncertain[unknown[key]] = item
        if len(self.pending) > self.queue_capacity:
            raise ValueError('Recovered PC queue exceeds configured capacity')

    def ingest_candidate(self, candidate):
        """Record real/replay Candidate; never coerce provenance or enqueue V2."""
        result = self.ledger.record_candidate(candidate)
        result.update(queued=False, mailbox_called=False, eligible_for_motion=False)
        return result

    def ingest_quality_result(self, candidate, quality_result):
        """Record a final quality result; physical eligibility remains fail-closed."""
        view = attach_quality_result(candidate, quality_result)
        key = identity_key(candidate)
        if key not in self.ledger.payload_digest:
            raise ValueError('Record immutable Candidate before its QualityResult')
        if self.ledger.current.get(key) != 'CANDIDATE':
            return dict(status='QUALITY_RESULT_ALREADY_RECORDED', state=self.ledger.current.get(key),
                        queued=False, eligible_for_motion=False)
        digest = sha256(_canonical(quality_result).encode()).hexdigest()
        if not quality_result['quality_valid']:
            self.ledger.append(key, 'CANDIDATE', 'QUALITY_EVALUATION_BLOCKED',
                               quality_result_sha256=digest,
                               rejection_reason=quality_result.get('rejection_reason'),
                               eligible_for_motion=False)
            return dict(status='QUALITY_UNKNOWN_BLOCKED', state='CANDIDATE', view=view,
                        queued=False, mailbox_called=False, eligible_for_motion=False)
        self.ledger.append(key, 'QUALITY_EVALUATED', 'QUALITY_RESULT_RECORDED',
                           quality_result_sha256=digest, class_code=quality_result['class_code'],
                           quality_label=quality_result['quality_label'], recipe_revision=quality_result['recipe_revision'])
        self.ledger.append(key, 'INELIGIBLE', 'MOTION_GATES_REMAIN_CLOSED',
                           reasons=view['motion_gate_reasons'], coordinates_valid=False,
                           encoder_snapshot_valid=False, source2_protocol_approved=False,
                           eligible_for_motion=False)
        return dict(status='QUALITY_RECORDED_MOTION_BLOCKED', state='INELIGIBLE', view=view,
                    queued=False, mailbox_called=False, eligible_for_motion=False)

    def enqueue_test(self, record, *, max_age_s=2):
        if (record.get('source_mode') != 'SIMULATED_TEST' or record.get('test_mode') is not True
                or record.get('machine_ready') is not False or record.get('pick_target') is not None):
            raise ValueError('Independent SIMULATED_TEST fixture required')
        if (type(max_age_s) not in (int, float) or isinstance(max_age_s, bool)
                or not math.isfinite(max_age_s) or max_age_s <= 0):
            raise ValueError('Explicit finite positive TEST age policy required')
        key = identity_key(record)
        digest = sha256(_canonical(record).encode()).hexdigest()
        if key in self.ledger.current:
            return dict(status='DUPLICATE_TEST_IDENTITY', state=self.ledger.current[key], queued=False)
        if len(self.pending) >= self.queue_capacity:
            return dict(status='PC_QUEUE_FULL', state=None, queued=False)
        now = self.clock()
        self.ledger.append(key, 'OBSERVED', 'TEST_FIXTURE_OBSERVED', source='SIMULATED_TEST')
        self.ledger.append(key, 'CANDIDATE', 'TEST_FIXTURE_CANDIDATE', payload_sha256=digest)
        self.ledger.append(key, 'QUALITY_EVALUATED', 'TEST_LABEL_EVALUATED',
                           quality_label=record.get('quality_label'), production_quality=False)
        label = record.get('quality_label')
        if label not in ('OK', 'MISSING', 'BROKEN', 'WRONG_MODEL'):
            self.ledger.append(key, 'INELIGIBLE', 'INVALID_TEST_CLASS',
                               eligible_for_motion=False)
            return dict(status='INELIGIBLE_INVALID_TEST_CLASS', state='INELIGIBLE', queued=False)
        self.ledger.append(key, 'ELIGIBLE', 'ELIGIBLE_FOR_V2_TEST_RECEIPT_ONLY',
                           eligible_for_motion=False, class_route='PASSAGE_PENDING' if label == 'OK' else 'NG_TEST_ONLY')
        self.ledger.append(key, 'QUEUED', 'PC_TEST_QUEUE_RESERVED',
                           pc_queue_capacity=self.queue_capacity, receiver_cache_capacity='INDEPENDENT',
                           record=deepcopy(record), created_clock_value=now, max_age_s=max_age_s)
        self.pending.append(dict(key=key, record=deepcopy(record), created=now, max_age_s=max_age_s))
        return dict(status='QUEUED', state='QUEUED', queued=True, position=len(self.pending))

    def _require_owner(self):
        if not self.owner.active:
            raise PermissionError('Acquire the single MailboxWriterOwner before draining')

    def drain_one(self):
        self._require_owner()
        if self.uncertain:
            return dict(status='BLOCKED_UNCERTAIN_TRANSACTION', state='SENT',
                        sequences=sorted(self.uncertain))
        if not self.pending:
            return dict(status='EMPTY', state=None)
        item = self.pending[0]
        if self.clock()-item['created'] > item['max_age_s']:
            self.pending.pop(0)
            self.ledger.append(item['key'], 'EXPIRED', 'PC_QUEUE_AGE_EXPIRED',
                               eligible_for_motion=False)
            return dict(status='EXPIRED', state='EXPIRED')
        queued = self.sender.enqueue(item['record'], max_age_s=item['max_age_s'])
        if queued['state'] != 'QUEUED':
            self.ledger.append(item['key'], 'QUEUED', 'SENDER_BACKPRESSURE', sender_result=queued)
            return dict(status='BACKPRESSURE', state='QUEUED', sender_result=queued)
        result = self.sender.drain_one()
        state, sequence = result['state'], result.get('sequence', 0)
        if state == 'DELIVERED':
            self.ledger.append(item['key'], 'SENT', 'V2_TEST_TRANSACTION_SENT', sequence=sequence)
            self.ledger.append(item['key'], 'MAILBOX_ACKED', 'V2_TEST_RECEIPT_ACKED', sequence=sequence,
                               ack_status=result.get('ack_status'),
                               receipt_only=True, plc_job_active='UNKNOWN', motion_done='UNKNOWN', job_done='UNKNOWN')
            self.pending.pop(0)
            return dict(status='MAILBOX_ACKED', state='MAILBOX_ACKED', sequence=sequence,
                        receipt_only=True, job_done=False, motion_done=False)
        if state in ('NOT_READY', 'QUEUE_FULL', 'UNKNOWN_PREFLIGHT_ACK', 'BLOCKED_PENDING_TRANSACTION'):
            self.ledger.append(item['key'], 'QUEUED', 'GATEWAY_BACKPRESSURE', sender_result=result)
            return dict(status='BACKPRESSURE', state='QUEUED', sender_result=result)
        if state == 'REJECTED' and result.get('ack_status') in ('QUEUE_FULL', 'NOT_READY'):
            self.ledger.append(item['key'], 'QUEUED', 'PLC_RECEIVER_BACKPRESSURE', sender_result=result)
            return dict(status='BACKPRESSURE', state='QUEUED', sender_result=result)
        if state in ('UNKNOWN_ACK_TIMEOUT', 'UNKNOWN_ACK_ACCEPTED_COUNT',
                     'UNKNOWN_ACK_NOT_TERMINAL', 'UNKNOWN_REQUIRES_RECONCILIATION'):
            self.ledger.append(item['key'], 'SENT', 'ACK_OUTCOME_UNKNOWN', sequence=sequence,
                               sender_result=result, automatic_replay=False)
            self.uncertain[sequence] = item
            self.pending.pop(0)
            return dict(status='ACK_OUTCOME_UNKNOWN', state='SENT', sequence=sequence)
        self.pending.pop(0)
        self.ledger.append(item['key'], 'FAILED', 'TEST_TRANSACTION_FAILED',
                           sequence=sequence, sender_result=result, automatic_replay=False)
        return dict(status='FAILED', state='FAILED', sender_result=result)

    def reconcile(self, sequence):
        """Explicit read/reconcile of the same durable sequence; never auto-replay."""
        self._require_owner()
        item = self.uncertain.get(sequence)
        if item is None:
            raise ValueError('No uncertain transaction with this sequence')
        result = self.sender.recover(sequence)
        if result['state'] == 'DELIVERED':
            self.ledger.append(item['key'], 'MAILBOX_ACKED', 'V2_TEST_RECEIPT_RECONCILED',
                               sequence=sequence, ack_status=result.get('ack_status'), receipt_only=True,
                               plc_job_active='UNKNOWN', motion_done='UNKNOWN', job_done='UNKNOWN')
            del self.uncertain[sequence]
            return dict(status='MAILBOX_ACKED', state='MAILBOX_ACKED', sequence=sequence,
                        receipt_only=True, job_done=False, motion_done=False)
        if result['state'] == 'UNKNOWN_PLC_RESET':
            self.ledger.append(item['key'], 'FAILED', 'PLC_EPOCH_ROTATED_OUTCOME_UNKNOWN',
                               sequence=sequence, automatic_replay=False)
            del self.uncertain[sequence]
            return dict(status='FAILED_UNKNOWN_AFTER_RESET', state='FAILED', sequence=sequence)
        self.ledger.append(item['key'], 'SENT', 'RECONCILIATION_STILL_UNKNOWN',
                           sequence=sequence, sender_result=result, automatic_replay=False)
        return dict(status='STILL_UNKNOWN', state='SENT', sequence=sequence)

    def record_bridge_state(self, *args, **kwargs):
        raise PermissionError('No approved PLC bridge identity/status contract; ACK is receipt only')


class BlockedVisionGateway:
    """Canonical REAL Vision intake with no sender or PLC-write capability."""
    def __init__(self, ledger):
        self.ledger = ledger

    def ingest_candidate(self, candidate):
        result = self.ledger.record_candidate(candidate)
        result.update(queued=False, mailbox_called=False, eligible_for_motion=False)
        return result

    def ingest_quality_result(self, candidate, quality_result):
        view = attach_quality_result(candidate, quality_result)
        key = identity_key(candidate)
        if key not in self.ledger.payload_digest:
            raise ValueError('Record immutable Candidate before its QualityResult')
        if self.ledger.current.get(key) != 'CANDIDATE':
            return dict(status='QUALITY_RESULT_ALREADY_RECORDED',
                        state=self.ledger.current.get(key), queued=False,
                        mailbox_called=False, eligible_for_motion=False)
        digest = sha256(_canonical(quality_result).encode()).hexdigest()
        if not quality_result['quality_valid']:
            self.ledger.append(key, 'CANDIDATE', 'QUALITY_EVALUATION_BLOCKED',
                               quality_result_sha256=digest,
                               rejection_reason=quality_result.get('rejection_reason'),
                               eligible_for_motion=False)
            return dict(status='QUALITY_UNKNOWN_BLOCKED', state='CANDIDATE', view=view,
                        queued=False, mailbox_called=False, eligible_for_motion=False)
        self.ledger.append(key, 'QUALITY_EVALUATED', 'QUALITY_RESULT_RECORDED',
                           quality_result_sha256=digest,
                           class_code=quality_result['class_code'],
                           quality_label=quality_result['quality_label'],
                           recipe_revision=quality_result['recipe_revision'])
        self.ledger.append(key, 'INELIGIBLE', 'MOTION_GATES_REMAIN_CLOSED',
                           reasons=view['motion_gate_reasons'], coordinates_valid=False,
                           encoder_snapshot_valid=False, source2_protocol_approved=False,
                           eligible_for_motion=False)
        return dict(status='QUALITY_RECORDED_MOTION_BLOCKED', state='INELIGIBLE',
                    view=view, queued=False, mailbox_called=False,
                    eligible_for_motion=False)

    def record_bridge_state(self, *args, **kwargs):
        raise PermissionError('RevC diagnostic is not an approved terminal event API')
