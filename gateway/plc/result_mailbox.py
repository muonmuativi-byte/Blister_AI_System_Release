"""Mailbox V2 TEST wire contract and durable offline sender.

The codec is shared by simulation and the separately gated one-shot acceptance
runner.  This module never opens a socket and never grants live-write
permission by itself.
"""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import struct
import time
from uuid import UUID
import zlib

from gateway.plc.mc_udp import build_mailbox_frame, parse_mailbox_response, MCReadError

TX, ACK = 1000, 1100
MAGIC, VERSION = 0xB116, 2
QUALITY = {'UNKNOWN':0,'OK':1,'MISSING':2,'BROKEN':3,'WRONG_MODEL':4}
STATUS = {'IDLE':0,'ACCEPTED_TEST':1,'DUPLICATE_ACCEPTED':2,'UNKNOWN_REJECTED':3,
          'STALE':4,'NOT_READY':5,'INCOMPLETE':6,'QUEUE_FULL':7,'EPOCH_MISMATCH':8,
          'SEQUENCE_CONFLICT':9,'INVALID_TEST_RECORD':10,'DUPLICATE_OBJECT':11}


def put32(words, offset, value):
    if type(value) is not int or not 0 <= value < 2**32:
        raise ValueError('uint32 required; rollover requires new reviewed epoch')
    words[offset:offset+2]=[value & 65535,value >> 16]


def get32(words, offset):
    return words[offset] | words[offset+1]<<16


def crc(words):
    return zlib.crc32(struct.pack('<'+'H'*len(words),*words)) & 0xffffffff


def commit_token(sequence):
    return (sequence % 65535)+1


def encode_record(record, sequence, epoch, lease):
    if (record.get('source_mode')!='SIMULATED_TEST' or record.get('test_mode') is not True
            or record.get('machine_ready') is not False or record.get('pick_target') is not None
            or record.get('encoder_at_capture') is not None
            or record.get('calibration_status')!='PROVISIONAL'
            or record.get('sync_status')!='UNSYNCHRONIZED'):
        raise ValueError('TEST fixtures only; real Vision handoff remains locked')
    if sequence <= 0:
        raise ValueError('Sequence0 reserved')
    words=[0]*64
    words[:4]=[MAGIC,VERSION,1,1]
    put32(words,4,sequence);put32(words,6,epoch);put32(words,8,lease)
    words[10]=QUALITY[record['quality_label']]
    words[11]=1  # TEST_DATA_ONLY, never AI_VERIFIED.
    words[12]=1 if words[10]==0 else 0
    for offset,key in [(16,'vision_session_id'),(24,'tracking_generation'),(32,'object_uid')]:
        words[offset:offset+8]=struct.unpack('<8H',UUID(record[key]).bytes)
    stamp=record['handoff_timestamp_ns']
    if type(stamp) is not int or not 0<=stamp<2**64:
        raise ValueError('Host timestamp metadata requires uint64 ns')
    words[40:44]=struct.unpack('<4H',struct.pack('<Q',stamp))
    put32(words,44,sequence)
    # v2 consumes reserved words only. Unknown counts are NOT zero detections.
    for offset, key in enumerate(('pocket_ok','pocket_empty','pocket_wrong'),46):
        value=record.get(key)
        if value is not None and (type(value) is not int or not 0<=value<65535):
            raise ValueError('Count requires uint16 0..65534 or None')
        words[offset]=65535 if value is None else value
    if any(record.get(k) is not None for k in ('board_xy_mm','machine_xy_mm')):
        raise ValueError('Coordinate transport not enabled for TEST fixtures')
    if any(record.get(k) not in (None,False) for k in ('roi_valid','calibration_valid','time_sync_valid')):
        raise ValueError('TEST fixture cannot assert geometry/synchronization validity')
    words[58]=1  # calibration status PROVISIONAL; flags and coordinates remain invalid.
    put32(words,61,crc(words[:61]))
    words[63]=commit_token(sequence)
    return words


def _signed32_words(value):
    if type(value) is not int or not -(1 << 31) <= value < (1 << 31):
        raise ValueError('signed32 wire value required')
    raw = value & 0xffffffff
    return [raw & 65535, raw >> 16]


def encode_production_record(record, sequence, epoch, lease):
    """Encode the reviewed Source 2 envelope; never send or grant authority."""
    static = record.get('source_mode') == 'STATIC_COMMISSIONING'
    if static:
        if (record.get('commissioning_mode') != 'MOTION_ONLY_TAUGHT_POINT'
                or record.get('production_mode') is not True
                or record.get('source2_contract_approved') is not True
                or record.get('static_contract_approved') is not True
                or record.get('quality_valid') is not False
                or record.get('recipe_approval_status') != 'NOT_REQUIRED'
                or record.get('encoder_at_capture') is not None
                or any(record.get(key) is not None for key in
                       ('board_x_micrometre', 'board_y_micrometre',
                        'machine_x_micrometre', 'machine_y_micrometre'))):
            raise ValueError('Reviewed STATIC_COMMISSIONING contract required')
    elif (record.get('source_mode') != 'REAL_LIVE'
            or record.get('production_mode') is not True
            or record.get('quality_valid') is not True
            or record.get('recipe_approval_status') != 'APPROVED'
            or record.get('source2_contract_approved') is not True):
        raise ValueError('Approved REAL_LIVE Source 2 record required')
    if type(sequence) is not int or sequence <= 0:
        raise ValueError('Sequence0 reserved')
    if any(type(value) is not int or not 0 < value < 2**32 for value in (epoch, lease)):
        raise ValueError('Nonzero uint32 epoch and lease required')
    executor_class = record.get('executor_class_code')
    if executor_class not in (1, 2, 3, 4):
        raise ValueError('Executor v3 class must be 1..4')
    if static and executor_class != 2:
        raise ValueError('Static taught-point commissioning is Class 2 only')
    words = [0] * 64
    words[:4] = [MAGIC, VERSION, 2, 2]
    put32(words, 4, sequence); put32(words, 6, epoch); put32(words, 8, lease)
    words[10] = executor_class
    words[11] = 0 if static else 1
    reason = record.get('reason_code', 1105 if static else 0)
    if type(reason) is not int or not 0 <= reason <= 65535:
        raise ValueError('reason_code requires uint16')
    words[12] = reason
    encoder = record.get('encoder_at_capture')
    if not static and executor_class != 1 and type(encoder) is not int:
        raise ValueError('Pick class requires encoder-at-capture')
    words[13] = int(encoder is not None)
    if encoder is not None:
        words[14:16] = _signed32_words(encoder)
    identity_keys = (('commissioning_session_id', 'commissioning_generation',
                      'commissioning_job_uid') if static else
                     ('vision_session_id', 'tracking_generation', 'object_uid'))
    for offset, key in zip((16, 24, 32), identity_keys):
        try:
            words[offset:offset+8] = struct.unpack('<8H', UUID(record[key]).bytes)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ValueError(f'Valid {key} UUID required') from None
    stamp = record.get('handoff_timestamp_ns')
    if type(stamp) is not int or not 0 <= stamp < 2**64:
        raise ValueError('Host timestamp metadata requires uint64 ns')
    words[40:44] = struct.unpack('<4H', struct.pack('<Q', stamp))
    put32(words, 44, sequence)
    for offset, key in enumerate(('pocket_ok', 'pocket_empty', 'pocket_wrong'), 46):
        value = record.get(key)
        if value is not None and (type(value) is not int or not 0 <= value < 65535):
            raise ValueError('Count requires uint16 0..65534 or None')
        words[offset] = 65535 if value is None else value
    flags = record.get('validity_flags')
    if type(flags) is not int or not 0 <= flags <= 65535:
        raise ValueError('Explicit reviewed validity_flags uint16 required')
    words[49] = flags
    for offset, key, required in ((50, 'board_x_micrometre', False),
                                  (52, 'board_y_micrometre', False),
                                  (54, 'machine_x_micrometre', not static and executor_class != 1),
                                  (56, 'machine_y_micrometre', not static and executor_class != 1)):
        value = record.get(key)
        if required and value is None:
            raise ValueError('Pick class requires MACHINE X/Y wire coordinates')
        if value is not None:
            words[offset:offset+2] = _signed32_words(value)
    for offset, key in ((58, 'calibration_status_code'), (59, 'time_sync_status_code')):
        value = record.get(key)
        if type(value) is not int or not 0 <= value <= 65535:
            raise ValueError(f'Explicit reviewed {key} uint16 required')
        words[offset] = value
    if record.get('reserved_word_60', 0) != 0:
        raise ValueError('D1060 reserved word must remain zero')
    put32(words, 61, crc(words[:61]))
    words[63] = commit_token(sequence)
    return words


@dataclass
class MailboxWriter:
    """Defaults to frame preview. SIMULATED exchange only; no live transport path."""
    exchange: object = None
    mode: str = 'DRY_RUN'

    def __post_init__(self):
        if self.mode not in ('DRY_RUN','SIMULATED'):
            raise PermissionError('LIVE writes unavailable; separate approval/implementation required')
        if self.mode=='SIMULATED' and not getattr(self.exchange,'simulation_only',False):
            raise PermissionError('Require explicitly simulated exchange')

    def write(self,address,words):
        packet=build_mailbox_frame(address,len(words),allowlist=((TX,TX+63),),words=words)
        if self.mode=='DRY_RUN': return packet
        return parse_mailbox_response(self.exchange(packet),write=True)

    def read_ack(self):
        packet=build_mailbox_frame(ACK,16,allowlist=((ACK,ACK+15),))
        if self.mode=='DRY_RUN': return packet
        # Two identical CRC-valid snapshots; never assume a multiword read is atomic.
        a=parse_mailbox_response(self.exchange(packet),count=16)
        b=parse_mailbox_response(self.exchange(packet),count=16)
        if (a!=b or a[:2]!=[MAGIC,VERSION] or crc(a[:14])!=get32(a,14)):
            raise ValueError('ACK incomplete/torn/changed')
        if a[2] not in (0,1) or a[3] not in STATUS.values():
            raise ValueError('ACK invalid READY/status enum')
        return a


class Sender:
    """One in-flight TEST transaction. Journal precedes writes; unknown stays unknown."""
    def __init__(self,writer,journal,*,queue_capacity=8,clock=time.monotonic):
        if writer.mode!='SIMULATED':
            raise PermissionError('Sender executes only against simulator')
        self.writer,self.path,self.clock=writer,Path(journal),clock
        self.capacity=queue_capacity;self.queue=[]
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.history=[json.loads(s) for s in self.path.read_text().splitlines()] if self.path.exists() else []
        self.next_sequence=max([e.get('sequence',0) for e in self.history]+[0])+1

    def log(self,state,sequence,**data):
        entry=dict(state=state,sequence=sequence,evidence='SIMULATED_TEST',
                   machine_ready=False,pick_target=None,encoder_at_capture=None,**data)
        with self.path.open('a',encoding='utf-8') as f:
            f.write(json.dumps(entry,allow_nan=False)+'\n');f.flush();os.fsync(f.fileno())
        self.history.append(entry)
        return entry

    def enqueue(self,record,*,max_age_s=2):
        if type(max_age_s) not in (int,float) or not math.isfinite(max_age_s) or max_age_s<=0:
            raise ValueError('Explicit finite positive TEST age policy required')
        if len(self.queue)>=self.capacity:
            return self.log('QUEUE_FULL',0,record=record)
        self.queue.append((dict(record),self.clock(),max_age_s))
        return dict(state='QUEUED',evidence='SIMULATED_TEST')

    def drain_one(self):
        latest={e['sequence']:e['state'] for e in self.history if e['sequence']>0}
        if any(state not in ('DELIVERED','REJECTED') for state in latest.values()):
            return self.log('BLOCKED_PENDING_TRANSACTION',0)
        record,created,ttl=self.queue.pop(0)
        if self.clock()-created>ttl:
            return self.log('STALE',0,record=record)
        try:
            ack=self.writer.read_ack()
        except (OSError,MCReadError,ValueError) as exc:
            return self.log('UNKNOWN_PREFLIGHT_ACK',0,error=str(exc),record=record)
        if ack[2]!=1:return self.log('NOT_READY',0,record=record)
        sequence=self.next_sequence;self.next_sequence+=1
        words=encode_record(record,sequence,get32(ack,4),get32(ack,6))
        if get32(ack,12)==0xffffffff:
            return self.log('UNKNOWN_ACCEPTED_COUNT_EXHAUSTED',sequence)
        self.log('PREPARED',sequence,record=record,words=words,
                 accepted_count_before=get32(ack,12))
        return self.transmit(words)

    def recover(self,sequence):
        prepared=[e for e in self.history if e['state']=='PREPARED' and e['sequence']==sequence]
        if len(prepared)!=1:raise ValueError('Missing/ambiguous durable transaction')
        # Only reconciliation after restart; never blindly replay an uncertain transaction.
        return self.transmit(prepared[0]['words'],reconcile_only=True)

    def transmit(self,words,*,reconcile_only=False):
        seq=get32(words,4);epoch=get32(words,6);digest=get32(words,61)
        for attempt in range(3):
            try:
                ack=self.writer.read_ack()
                if get32(ack,4)!=epoch:return self.log('UNKNOWN_PLC_RESET',seq)
                if get32(ack,8)==seq and get32(ack,10)==digest:
                    status=next((k for k,v in STATUS.items() if v==ack[3]),'INVALID_ACK_STATUS')
                    if status=='IDLE':
                        return self.log('UNKNOWN_ACK_NOT_TERMINAL',seq,ack_words=ack)
                    if status in ('ACCEPTED_TEST','DUPLICATE_ACCEPTED'):
                        prepared=[e for e in self.history if e['state']=='PREPARED' and e['sequence']==seq]
                        baseline=prepared[0].get('accepted_count_before') if len(prepared)==1 else None
                        if baseline is None or get32(ack,12)!=baseline+1:
                            return self.log('UNKNOWN_ACK_ACCEPTED_COUNT',seq,ack_words=ack)
                    return self.log('DELIVERED' if status in ('ACCEPTED_TEST','DUPLICATE_ACCEPTED') else 'REJECTED',
                                    seq,ack_status=status,ack_words=ack)
                if reconcile_only:return self.log('UNKNOWN_REQUIRES_RECONCILIATION',seq)
                if ack[2]!=1:return self.log('NOT_READY',seq)
                if get32(ack,6)!=get32(words,8):return self.log('STALE_LEASE',seq)
                # Invalidate commit, stage payload, publish one word LAST.
                self.writer.write(TX+63,[0])
                self.writer.write(TX,words[:63])
                self.writer.write(TX+63,[words[63]])
            except (OSError,MCReadError,ValueError) as exc:
                self.log('RETRY_PENDING',seq,error=str(exc),attempt=attempt+1)
                continue
        # Last response may be lost after acceptance; reconcile without a new sequence.
        if not reconcile_only:
            return self.transmit(words,reconcile_only=True)
        return self.log('UNKNOWN_ACK_TIMEOUT',seq)


def validate_ack_snapshot(words):
    """Validate one complete ACK image; correlation remains caller-owned."""
    if (not isinstance(words, list) or len(words) != 16
            or any(type(word) is not int or not 0 <= word <= 65535 for word in words)):
        raise ValueError('ACK requires exactly 16 uint16 words')
    if words[:2] != [MAGIC, VERSION] or crc(words[:14]) != get32(words, 14):
        raise ValueError('ACK magic/version/CRC invalid')
    if words[2] not in (0, 1) or words[3] not in STATUS.values():
        raise ValueError('ACK invalid READY/status enum')
    return words


def read_stable_ack(exchange):
    """Read two equal, CRC-valid snapshots through the official MC codec."""
    packet = build_mailbox_frame(ACK, 16, allowlist=((ACK, ACK + 15),))
    first = validate_ack_snapshot(parse_mailbox_response(exchange(packet), count=16))
    second = validate_ack_snapshot(parse_mailbox_response(exchange(packet), count=16))
    if first != second:
        raise ValueError('ACK incomplete/torn/changed')
    return first



def read_bootstrap_revd(exchange):
    """Inspect the cold-start RevD state using two matching READ-ONLY images.

    This is not permission to write and does not infer motion isolation from PLC
    process data. It is used only after separate operator/approval gates.
    """
    requests = ((200, 1), (270, 1), (1063, 1), (1400, 2),
                (1470, 1), (1474, 2), (1480, 4),
                (3180, 1), (3182, 1), (3184, 1))

    def sample():
        result = {}
        for address, count in requests:
            req = build_mailbox_frame(address, count,
                                      allowlist=((address, address + count - 1),))
            result[address] = parse_mailbox_response(exchange(req), count=count)
        return result

    first, second = sample(), sample()
    if first != second:
        raise ValueError('Bootstrap PLC data changed between snapshots; no write permitted')
    block = first
    epoch, lease = get32(block[1480], 0), get32(block[1480], 2)
    count = get32(block[1474], 0)
    must_equal = {200: [10], 270: [0], 1063: [0], 1400: [0, 0],
                  1470: [0], 3180: [0], 3182: [0], 3184: [0]}
    for address, expected in must_equal.items():
        if block[address] != expected:
            raise ValueError(f'Bootstrap blocked D{address}={block[address]}, expected {expected}')
    if epoch in (0, 0xffffffff) or lease in (0, 0xffffffff):
        raise ValueError('Bootstrap blocked: invalid Epoch/Lease')
    if count == 0xffffffff:
        raise ValueError('Bootstrap blocked: AcceptedCount exhausted')
    return dict(epoch=epoch, lease=lease, accepted_count_before=count)


def read_stable_raw_ack(exchange):
    """Two matching raw ACK snapshots, including the allowed all-zero cold ACK."""
    packet = build_mailbox_frame(ACK, 16, allowlist=((ACK, ACK + 15),))
    first = parse_mailbox_response(exchange(packet), count=16)
    second = parse_mailbox_response(exchange(packet), count=16)
    if first != second:
        raise ValueError('ACK changed between snapshots; no write permitted')
    return first


def send_one_test_transaction(exchange, record, sequence, *, clock=time.monotonic,
                              sleep=time.sleep, ack_timeout_s=2.0,
                              prepared_callback=None, bootstrap_revd=False,
                              expected_epoch=None, expected_lease=None):
    """Send exactly one TEST transaction with no write retry or automatic replay.

    The caller must complete the external PLC approval and motion-isolation
    gates before supplying a real exchange.  A timeout is deliberately
    UNCERTAIN because the commit response or ACK may have been lost.
    """
    if type(sequence) is not int or not 1 <= sequence < 2**32:
        raise ValueError('Sequence must be uint32 nonzero')
    if (type(ack_timeout_s) not in (int, float) or isinstance(ack_timeout_s, bool)
            or not math.isfinite(ack_timeout_s) or not .1 <= ack_timeout_s <= 10):
        raise ValueError('ACK timeout must be finite, 0.1..10 seconds')
    raw_before = read_stable_raw_ack(exchange)
    bootstrap = bool(bootstrap_revd and raw_before == [0] * 16)
    if bootstrap:
        cold = read_bootstrap_revd(exchange)
        epoch, lease, accepted_before = (cold['epoch'], cold['lease'],
                                          cold['accepted_count_before'])
        # The ACK must still be unpublished immediately before the one-shot
        # frame is prepared. Do not use the bootstrap path for a partial ACK.
        if read_stable_raw_ack(exchange) != [0] * 16:
            raise ValueError('Bootstrap ACK transitioned; no write permitted')
        before = None
    else:
        before = validate_ack_snapshot(raw_before)
        epoch, lease, accepted_before = get32(before, 4), get32(before, 6), get32(before, 12)
        if before[2] != 1 or epoch in (0, 0xffffffff) or lease in (0, 0xffffffff):
            return dict(state='BLOCKED_NOT_READY', ack_words=before, write_count=0)
    if expected_epoch is not None and epoch != expected_epoch:
        raise ValueError('PLC Epoch differs from authorized session; no write permitted')
    if expected_lease is not None and lease != expected_lease:
        raise ValueError('PLC Lease differs from authorized session; no write permitted')
    if accepted_before == 0xffffffff:
        return dict(state='BLOCKED_ACCEPTED_COUNT_EXHAUSTED', ack_words=before, write_count=0)
    words = encode_record(record, sequence, epoch, lease)
    prepared = dict(state='PREPARED', sequence=sequence, epoch=epoch, lease=lease,
                    payload_crc32=get32(words, 61), accepted_count_before=accepted_before,
                    bootstrap_revd_used=bootstrap, words=words, write_count=0)
    if prepared_callback is not None:
        prepared_callback(prepared)
    write_allowlist = ((TX, TX + 63),)
    frames = (
        build_mailbox_frame(TX + 63, 1, allowlist=write_allowlist, words=[0]),
        build_mailbox_frame(TX, 63, allowlist=write_allowlist, words=words[:63]),
        build_mailbox_frame(TX + 63, 1, allowlist=write_allowlist, words=[words[63]]),
    )
    written, attempted = 0, 0
    try:
        for frame in frames:
            # Count datagrams that might reach PLC even if response is lost.
            attempted += 1
            parse_mailbox_response(exchange(frame), write=True)
            written += 1
    except (OSError, MCReadError, ValueError) as exc:
        return dict(state='UNCERTAIN_WRITE_RESPONSE', sequence=sequence, epoch=epoch,
                    payload_crc32=get32(words, 61), write_count=written,
                    write_datagrams_attempted=attempted, plc_write_possible=True,
                    automatic_resend=False, error=str(exc))
    deadline = clock() + ack_timeout_s
    last_ack = None
    while clock() < deadline:
        try:
            last_ack = read_stable_ack(exchange)
        except (OSError, MCReadError, ValueError):
            sleep(min(.05, max(0, deadline - clock())))
            continue
        # RevD bumps D1482 (Lease) in the same acceptance branch as D1474.
        # ACK state 900 publishes the *new* Lease, not the Lease in the frame.
        # Never call an expected post-accept increment a PLC epoch reset.
        if get32(last_ack, 4) != epoch:
            return dict(state='UNCERTAIN_PLC_EPOCH_CHANGED', sequence=sequence,
                        write_count=written, write_datagrams_attempted=attempted,
                        automatic_resend=False, ack_words=last_ack)
        correlated = (get32(last_ack, 8) == sequence
                      and get32(last_ack, 10) == get32(words, 61))
        if correlated:
            status = next((name for name, value in STATUS.items() if value == last_ack[3]),
                          'INVALID_ACK_STATUS')
            if (status == 'ACCEPTED_TEST' and last_ack[2] == 1
                    and lease < 0xfffffffe
                    and get32(last_ack, 6) == lease + 1
                    and get32(last_ack, 12) == accepted_before + 1):
                return dict(state='ACK_VALID', sequence=sequence, epoch=epoch,
                            lease=lease, ack_lease_after=get32(last_ack, 6),
                            payload_crc32=get32(words, 61),
                            accepted_count_before=accepted_before,
                            accepted_count_after=get32(last_ack, 12),
                            ack_status=status, ack_words=last_ack,
                            write_count=written, write_datagrams_attempted=attempted,
                            bootstrap_revd_used=bootstrap, automatic_resend=False,
                            job_done='UNKNOWN', motion_done='UNKNOWN')
            return dict(state='UNCERTAIN_CORRELATED_ACK', sequence=sequence,
                        ack_status=status, ack_words=last_ack, write_count=written,
                        write_datagrams_attempted=attempted, automatic_resend=False)
        if get32(last_ack, 6) != lease:
            return dict(state='UNCERTAIN_PLC_LEASE_CHANGED', sequence=sequence,
                        write_count=written, write_datagrams_attempted=attempted,
                        automatic_resend=False, ack_words=last_ack)
        sleep(min(.05, max(0, deadline - clock())))
    return dict(state='UNCERTAIN_ACK_TIMEOUT', sequence=sequence,
                payload_crc32=get32(words, 61), write_count=written,
                write_datagrams_attempted=attempted,
                automatic_resend=False, ack_words=last_ack)
