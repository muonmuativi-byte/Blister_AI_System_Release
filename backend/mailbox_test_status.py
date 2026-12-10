"""Authenticated read-only view of the one-shot Mailbox V2 TEST status."""
from datetime import datetime, timezone
import json
from pathlib import Path

from fastapi import APIRouter, Depends

from backend.auth import require_user
from core.atomic_status import read_json_bounded
from core.settings import ROOT


STATUS_PATH = ROOT / '.runtime' / 'mailbox_v2_test' / 'active_status.json'
MAX_BYTES = 256 * 1024


def load_mailbox_test_status(path=STATUS_PATH):
    now = datetime.now(timezone.utc).isoformat()
    path = Path(path)
    if not path.is_file():
        return dict(type='mailbox_v2_test', as_of=now, status='NO_DATA', transaction=None)
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ValueError('too large')
        value = read_json_bounded(path)
        if (value.get('schema_version') != 'mailbox-v2-one-real-test/v1'
                or value.get('source') != 'SIMULATED_TEST'
                or value.get('test_mode') != 1
                or value.get('motion_inhibited') is not True
                or value.get('job_done') != 'UNKNOWN'
                or value.get('motion_done') != 'UNKNOWN'
                or value.get('transaction_state') not in
                    ('BLOCKED', 'ACK_VALID', 'UNCERTAIN_WRITE_RESPONSE',
                     'UNCERTAIN_PLC_EPOCH_CHANGED', 'UNCERTAIN_CORRELATED_ACK',
                     'UNCERTAIN_ACK_TIMEOUT')):
            raise ValueError('invalid status')
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return dict(type='mailbox_v2_test', as_of=now, status='INVALID', transaction=None)
    return dict(type='mailbox_v2_test', as_of=now, status='AVAILABLE', transaction=value)


router = APIRouter()


@router.get('/mailbox-test/status', dependencies=[Depends(require_user)])
def mailbox_test_status():
    return load_mailbox_test_status()
