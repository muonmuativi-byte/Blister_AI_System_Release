"""Offline Md.101 contract preparation. No socket, polling, or live configuration.

Sequence evidence is supplied by a future reviewed PLC snapshot protocol; this
parser cannot establish that the PLC implements it. Camera synchronization and
machine validity remain blocked even when a diagnostic sample is coherent.
"""
import math

from gateway.plc.mc_udp import MCReadConfig, MCReadError, parse_read_response


def encoder_sample(response, config: MCReadConfig, *, request_start, request_end,
                   now, max_age_seconds, clock_id, encoder_epoch,
                   sequence_before=None, sequence_after=None, reset=False,
                   previous=None):
    """Parse recorded bytes or MCReadError, with host monotonic seconds.

    Scale must explicitly match the operator-confirmed current setup. No device
    default exists. Equal even sequences are only a PROPOSED seqlock check.
    max_age_seconds is caller policy, not an approved machine deadline.
    """
    if (config.datatype != 'int32' or config.scale != 0.0001
            or config.offset != 0 or config.unit != 'mm'):
        raise ValueError('Expected int32, scale 0.0001, offset 0, unit mm')
    times = (request_start, request_end, now, max_age_seconds)
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in times):
        raise ValueError('Finite host monotonic times required')
    if not 0 <= request_start <= request_end <= now or max_age_seconds <= 0:
        raise ValueError('Invalid time ordering or age policy')
    if not isinstance(clock_id, str) or not clock_id.strip():
        raise ValueError('Host boot/clock identity required')
    if not isinstance(encoder_epoch, str) or not encoder_epoch.strip():
        raise ValueError('Explicit encoder epoch required')
    if type(reset) is not bool:
        raise ValueError('reset must be bool')
    for seq in (sequence_before, sequence_after):
        if seq is not None and (type(seq) is not int or not 0 <= seq <= 0xffffffff):
            raise ValueError('Sequence must be uint32 or None')
    result = dict(
        source='QD75MH4/Axis4/Md.101', source_buffer='U8\\G1150-G1151',
        evidence='OFFLINE_PARSER_ONLY', cpu_mirror_device=config.device,
        raw_position_signed32=None, position_mm=None, signed_delta_mm=None,
        direction='UNKNOWN', sample_timestamp_monotonic=request_end,
        clock_source='HOST_RECEIVE_MONOTONIC_NOT_PLC_CAPTURE', clock_id=clock_id,
        request_start=request_start, request_end=request_end,
        round_trip_latency_ms=(request_end-request_start)*1000,
        read_result=None, end_code=None, quality='INVALID', validity=False,
        stale_reason=None, encoder_epoch=encoder_epoch, reset=reset,
        sequence_before=sequence_before, sequence_after=sequence_after,
        coherent=False, delta_reason=None, cpu_status=None, module_status=None,
        servo_status=None, camera_sync_status='UNSYNCHRONIZED',
        encoder_at_capture=None, object_uid=None, machine_ready=False,
    )
    try:
        if isinstance(response, MCReadError):
            raise response
        decoded = parse_read_response(response, config)
    except MCReadError as exc:
        result.update(read_result=exc.kind, stale_reason=exc.kind,
                      end_code=None if exc.end_code is None else f'0x{exc.end_code:04X}')
        return result
    result.update(read_result=decoded['status'], end_code=decoded['end_code'],
                  raw_position_signed32=decoded['decoded_raw'],
                  position_mm=decoded['engineering_value'])
    if sequence_before is None or sequence_after is None:
        result['stale_reason'] = 'CONSISTENCY_UNVERIFIED'
    elif sequence_before != sequence_after or sequence_before % 2:
        result['stale_reason'] = 'TORN_OR_IN_PROGRESS_SNAPSHOT'
    # Age includes RTT; receive time alone cannot bound PLC source age.
    elif now-request_start > max_age_seconds:
        result['stale_reason'] = 'HOST_READ_STALE'
    else:
        result.update(coherent=True, quality='PROVISIONAL')
    if not result['coherent']:
        return result
    if reset:
        result['delta_reason'] = 'RESET_NEW_EPOCH_REQUIRED'
        if previous is None or previous['encoder_epoch'] == encoder_epoch:
            result.update(coherent=False, quality='INVALID')
        return result
    if previous is None:
        result['delta_reason'] = 'NO_BASELINE'
    elif previous['encoder_epoch'] != encoder_epoch:
        result['delta_reason'] = 'EPOCH_CHANGED'
    elif previous['clock_id'] != clock_id:
        result['delta_reason'] = 'CLOCK_CHANGED'
    elif not previous['coherent']:
        result['delta_reason'] = 'INVALID_BASELINE'
    elif request_start <= previous['request_end']:
        result['delta_reason'] = 'NON_MONOTONIC_OR_OVERLAPPING_READ'
    elif now-previous['request_start'] > max_age_seconds:
        result['delta_reason'] = 'STALE_BASELINE'
    else:
        delta = decoded['decoded_raw'] - previous['raw_position_signed32']
        if abs(delta) >= 2**31:
            result.update(coherent=False, quality='INVALID',
                          delta_reason='WRAP_OR_RESET_UNRESOLVED')
        else:
            result.update(signed_delta_mm=delta*config.scale,
                          direction='T+' if delta > 0 else 'T-' if delta < 0 else 'STATIONARY',
                          delta_reason='SAME_EPOCH_DIAGNOSTIC')
    return result
