"""Durable identity handshake emitted by the actual Vision interpreter."""
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

from core.atomic_status import atomic_write_json


IDENTITY_SCHEMA = "blister-vision-process/v2"


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def publish_process_identity(path, *, token, session_id, state, started_at_utc,
                             exit_code=None, error_message=None):
    if path is None:
        return
    launch_executable = str(Path(sys.executable).resolve())
    base_executable = str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())
    prefix = str(Path(sys.prefix).resolve())
    base_prefix = str(Path(sys.base_prefix).resolve())
    atomic_write_json(Path(path), dict(
        schema_version=IDENTITY_SCHEMA, token=token, launcher_session_id=session_id,
        pid=os.getpid(), python_executable=launch_executable,
        launch_executable=launch_executable, base_executable=base_executable,
        prefix=prefix, base_prefix=base_prefix,
        environment_kind="VENV" if prefix != base_prefix else "BASE_INTERPRETER",
        started_at_utc=started_at_utc, observed_at_utc=utc_now(), state=state,
        exit_code=exit_code, error_message=error_message))


def run_with_process_identity(operation, *, path, token, session_id):
    started_at_utc = utc_now()
    publish_process_identity(path, token=token, session_id=session_id,
                             state="STARTING", started_at_utc=started_at_utc)
    try:
        result = int(operation() or 0)
        publish_process_identity(path, token=token, session_id=session_id,
            state="STOPPED" if result == 0 else "ERROR", started_at_utc=started_at_utc,
            exit_code=result,
            error_message=None if result == 0 else "VISION_ENTRYPOINT_RETURNED_NONZERO")
        return result
    except BaseException as exc:
        publish_process_identity(path, token=token, session_id=session_id, state="ERROR",
            started_at_utc=started_at_utc, exit_code=1,
            error_message=f"{type(exc).__name__}: {exc}")
        raise
