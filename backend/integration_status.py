"""Authenticated read-only view of the Phase09E local observability snapshot."""
from datetime import datetime, timezone
import json
from pathlib import Path

from fastapi import APIRouter, Depends

from backend.auth import require_user
from core.settings import ROOT
from core.atomic_status import read_json_bounded


STATUS_PATH = ROOT / '.runtime' / 'canonical_runtime' / 'active_status.json'
LEGACY_STATUS_PATH = ROOT / '.runtime' / 'phase09e' / 'active_status.json'
LAUNCHER_STATUS_PATH = ROOT / '.runtime' / 'system_launcher' / 'active.json'
STALE_AFTER_SECONDS = 3.0
MAX_STATUS_BYTES = 512 * 1024


def _now():
    return datetime.now(timezone.utc)


def _invalid(reason, now):
    return dict(type='phase09e_observability', as_of=now.isoformat(), status='INVALID',
                age_seconds=None, stale_after_seconds=STALE_AFTER_SECONDS,
                integration=None, reason=reason)


def _launcher_session_binding(integration, launcher_path, now):
    """Correlate the live producer with the active launcher without renewing it."""
    launcher_path = Path(launcher_path)
    if not launcher_path.is_file():
        return dict(status='NO_LAUNCHER_STATUS', matched=False)
    try:
        launcher = read_json_bounded(launcher_path)
        stamp = datetime.fromisoformat(launcher['updated_at_utc'].replace('Z', '+00:00'))
        age = (now - stamp.astimezone(timezone.utc)).total_seconds()
        mode = launcher.get('effective_mode')
        identity_match = (
            launcher.get('canonical_runtime_session_id') == integration.get('runtime_session_id')
            and launcher.get('canonical_vision_session_id') == integration.get('vision_session_id'))
        mode_match = (mode == launcher.get('mode') == launcher.get('requested_mode'))
        active = launcher.get('status') in ('RUNNING', 'DEGRADED') and 0 <= age <= STALE_AFTER_SECONDS
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return dict(status='INVALID_LAUNCHER_STATUS', matched=False)
    matched = bool(active and identity_match and mode_match)
    reason = None
    if not active:
        reason = 'LAUNCHER_NOT_ACTIVE_FRESH'
    elif not identity_match:
        reason = 'CANONICAL_SESSION_IDENTITY_MISMATCH'
    elif not mode_match:
        reason = 'LAUNCHER_MODE_MISMATCH'
    return dict(status='MATCHED' if matched else 'NOT_MATCHED', matched=matched,
                reason=reason, launcher_session_id=launcher.get('session_id'),
                runtime_session_id=launcher.get('canonical_runtime_session_id'),
                vision_session_id=launcher.get('canonical_vision_session_id'),
                effective_mode=mode, machine_id=launcher.get('machine_id'),
                launcher_status=launcher.get('status'), age_seconds=age)


def load_integration_status(path=STATUS_PATH, *, now=None,
                            launcher_path=LAUNCHER_STATUS_PATH):
    """Read one bounded file and apply freshness; never renew producer timestamps."""
    now = now or _now()
    path = Path(path)
    if not path.is_file() and path == STATUS_PATH and LEGACY_STATUS_PATH.is_file():
        path = LEGACY_STATUS_PATH
    if not path.is_file():
        return dict(type='phase09e_observability', as_of=now.isoformat(), status='NO_DATA',
                    age_seconds=None, stale_after_seconds=STALE_AFTER_SECONDS,
                    integration=None, reason='INTEGRATION_NOT_STARTED')
    if path.stat().st_size > MAX_STATUS_BYTES:
        return _invalid('STATUS_TOO_LARGE', now)
    try:
        value = read_json_bounded(path)
        stamp = datetime.fromisoformat(value['generated_at_utc'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError
        age = (now - stamp.astimezone(timezone.utc)).total_seconds()
        if (value.get('schema_version') not in ('phase09e-observability/v1', 'canonical-runtime/v1')
                or value.get('source') not in ('REAL_LIVE', 'REAL_REPLAY', 'SYSTEM_INTEGRATION')
                or value.get('safety') != {'plc_write_performed': False,
                                           'motion_command_created': False,
                                           'auto_dispatch_enabled': False}
                or not isinstance(value.get('camera'), dict)
                or not isinstance(value.get('plc'), dict)
                or not isinstance(value.get('gateway'), dict)
                or age < 0):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return _invalid('INVALID_STATUS_FILE', now)
    status = 'STALE' if age > STALE_AFTER_SECONDS else 'FRESH'
    binding = _launcher_session_binding(value, launcher_path, now)
    return dict(type='phase09e_observability', as_of=now.isoformat(), status=status,
                age_seconds=age, stale_after_seconds=STALE_AFTER_SECONDS,
                integration=value, session_binding=binding, reason=None)


router = APIRouter()


@router.get('/integration/status', dependencies=[Depends(require_user)])
def integration_status():
    return load_integration_status()
