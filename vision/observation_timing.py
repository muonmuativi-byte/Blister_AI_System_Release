"""Host arrival age diagnostics only; never grants motion authorization."""
from math import isfinite


def validate_limit(value):
    if type(value) not in (int, float) or not isfinite(value) or value <= 0:
        raise ValueError('max_observation_age_ms must be finite and positive')
    return value


def assess_timing(snapshot, max_age_ms=250., *, now_ns=None, clock_id=None):
    """Recheck at a supplied dispatch instant, or assess recorded processing end.

    Only explicit matching monotonic clock domains are comparable. Recorded
    results are historical evidence, not a reusable dispatch authorization.
    Resolution margin is conservative, not an exposure/transport error bound.
    """
    validate_limit(max_age_ms)
    result = dict(status='TIMING_UNKNOWN', freshness_valid=False,
                  max_age_ms=max_age_ms, age_ms=None, age_upper_ms=None,
                  policy='PROVISIONAL_DIAGNOSTIC_NOT_MOTION', eligible_for_motion=False,
                  evaluation='DISPATCH_RECHECK' if now_ns is not None else 'HISTORICAL_PROCESSING_END')
    a = snapshot.get('acquisition', {})
    start, end = a.get('host_acquisition_monotonic_ns'), snapshot.get('host_processing_end_monotonic_ns')
    domain, resolution = a.get('host_clock_id'), a.get('host_clock_resolution_ns')
    if (snapshot.get('source') != 'BASLER LIVE' or a.get('host_clock_name') != 'monotonic'
            or not isinstance(domain, str) or not domain
            or snapshot.get('host_processing_clock_id') != domain
            or type(start) is not int or type(end) is not int or start <= 0 or end < start
            or type(resolution) not in (int, float) or not isfinite(resolution) or resolution <= 0):
        return result
    if now_ns is not None:
        if type(now_ns) is not int or clock_id != domain or now_ns < end:
            return result
        end = now_ns
    age = (end-start)/1e6
    upper = age + 2*resolution/1e6
    fresh = upper <= max_age_ms
    result.update(status='WITHIN_HOST_AGE_LIMIT' if fresh else 'STALE_OBSERVATION',
                  freshness_valid=fresh, age_ms=age, age_upper_ms=upper)
    return result
