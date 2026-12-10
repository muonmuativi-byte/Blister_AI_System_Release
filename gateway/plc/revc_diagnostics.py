"""Revision C provisional diagnostic decoder. No transport or device writes."""
from copy import deepcopy

BRIDGE_STATES = {0, 10, 30, 40, 50, 60, 70, 80, 90, 900}
OUTCOMES = {0: 'NONE', 1: 'NORMAL_VERIFIED_DONE_DIAGNOSTIC',
            2: 'EXTERNALLY_CONFIRMED_DONE_DIAGNOSTIC', 3: 'CANCELLED_DIAGNOSTIC',
            4: 'RETRY_NOT_STARTED_DIAGNOSTIC'}
RECOVERY = {0: 'NORMAL', 1: 'BOOT', 2: 'QUARANTINE',
            3: 'BOOT_AND_QUARANTINE', 4: 'ENGINEERING_HOLD'}


def _words(value, count, name):
    if (not isinstance(value, list) or len(value) != count
            or any(type(x) is not int or not 0 <= x <= 0xffff for x in value)):
        raise ValueError(f'{name} requires exactly {count} U16 words')
    return list(value)


def decode_revc_diagnostics(bridge_words, active_identity, terminal_identity,
                            receipt_occupancy, execution_occupancy):
    """Decode mock/read evidence without promoting it to an atomic terminal API."""
    bridge = _words(bridge_words, 6, 'D3461..D3466')
    active = _words(active_identity, 64, 'D3472..D3535')
    terminal = _words(terminal_identity, 64, 'D3540..D3603')
    for name, value in (('D1470', receipt_occupancy), ('D3184', execution_occupancy)):
        if type(value) is not int or not 0 <= value <= 0xffff:
            raise ValueError(f'{name} requires U16')
    return dict(schema_version='plc-revc-diagnostic/v1', source='MOCK_ONLY',
                approval_state='PROVISIONAL_DIAGNOSTIC', atomic=False,
                retained=False, terminal_api=False,
                bridge=dict(state=bridge[0], state_known=bridge[0] in BRIDGE_STATES,
                            error_code=bridge[1], execution_queue_count=bridge[2],
                            local_handle=bridge[3], outcome_code=bridge[4],
                            outcome=OUTCOMES.get(bridge[4], 'UNKNOWN'),
                            recovery_code=bridge[5],
                            recovery=RECOVERY.get(bridge[5], 'UNKNOWN')),
                occupancy=dict(receipt=receipt_occupancy, execution=execution_occupancy),
                active_identity=deepcopy(active), terminal_identity=deepcopy(terminal),
                warnings=['NOT_ATOMIC', 'NOT_RETAINED', 'LATEST_SLOT_CAN_BE_OVERWRITTEN',
                          'DIAGNOSTIC_OUTCOME_IS_NOT_JOB_DONE'])


class MockRevCDiagnosticSource:
    def __init__(self, samples=None):
        self.samples = list(samples or [])
        self.index = 0

    def poll(self):
        raw = self.samples[min(self.index, len(self.samples)-1)] if self.samples else {}
        self.index += bool(self.samples and self.index < len(self.samples)-1)
        return decode_revc_diagnostics(raw.get('bridge_words', [0]*6),
            raw.get('active_identity', [0]*64), raw.get('terminal_identity', [0]*64),
            raw.get('receipt_occupancy', 0), raw.get('execution_occupancy', 0))
