"""Authenticated Web SCADA API for the ESP32-S3 blister feeder subsystem."""
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.auth import require_user
from core.feeder_service import FeederCommandError, get_feeder_service
from database.auth import Session

router = APIRouter(prefix="/feeder-control", tags=["Feeder Control"])


class FeederStopModeRequest(BaseModel):
    stop_after_full_cycle: bool


class FeederConfigRequest(BaseModel):
    pulses_per_stroke: int = Field(ge=100, le=50000)
    step_period_us: int = Field(ge=200, le=10000)
    turn_pause_ms: int = Field(ge=0, le=10000)
    cycle_gap_ms: int = Field(ge=0, le=10000)
    stop_after_full_cycle: bool = True
    heartbeat_timeout_ms: int | None = Field(default=None, ge=2000, le=30000)


class FeederConnectionRequest(BaseModel):
    manual_ip: str = Field(default="", max_length=45)
    auto_discover: bool = True
    port: int = Field(default=80, ge=1, le=65535)


class FeederWifiRequest(BaseModel):
    ssid1: str = Field(default="", max_length=64)
    pass1: str = Field(default="", max_length=64)
    ssid2: str = Field(default="", max_length=64)
    pass2: str = Field(default="", max_length=64)
    reconnect: bool = True


class FeederAutoSyncRequest(BaseModel):
    enabled: bool


class FeederSpeedProfileItem(BaseModel):
    step_period_us: int = Field(ge=200, le=10000)
    cycle_gap_ms: int = Field(ge=0, le=10000)


class FeederSpeedProfilesRequest(BaseModel):
    profiles: dict[str, FeederSpeedProfileItem] = Field(default_factory=dict)
    reset_defaults: bool = False


def _error_response(exc: FeederCommandError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@router.get("/status")
def feeder_status(session: Annotated[Session, Depends(require_user)]):
    return get_feeder_service().get_status()


@router.post("/start")
def feeder_start(session: Annotated[Session, Depends(require_user)]):
    try:
        status = get_feeder_service().start_feeder(operator=session.username)
        return {
            "status": "SUCCESS",
            "action": "FEEDER_START",
            "detail": "Đã bật cơ cấu cấp thuốc (ESP32-S3).",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/stop")
def feeder_stop(session: Annotated[Session, Depends(require_user)]):
    try:
        status = get_feeder_service().stop_feeder(operator=session.username)
        return {
            "status": "SUCCESS",
            "action": "FEEDER_STOP",
            "detail": "Đã gửi lệnh dừng cơ cấu cấp thuốc.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/reset-counters")
def feeder_reset_counters(session: Annotated[Session, Depends(require_user)]):
    try:
        status = get_feeder_service().reset_counters(operator=session.username)
        return {
            "status": "SUCCESS",
            "action": "FEEDER_RESET_COUNTERS",
            "detail": "Đã đặt lại bộ đếm chu kỳ và xung về 0.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/stop-mode")
def feeder_stop_mode(
    body: FeederStopModeRequest,
    session: Annotated[Session, Depends(require_user)],
):
    try:
        status = get_feeder_service().set_stop_mode(
            body.stop_after_full_cycle,
            operator=session.username,
        )
        mode_text = "Dừng hết chu kỳ" if body.stop_after_full_cycle else "Dừng ngay lập tức"
        return {
            "status": "SUCCESS",
            "action": "FEEDER_STOP_MODE",
            "detail": f"Đã chọn chế độ dừng: {mode_text}.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/config")
def feeder_update_config(
    body: FeederConfigRequest,
    session: Annotated[Session, Depends(require_user)],
):
    try:
        status = get_feeder_service().update_config(
            body.model_dump(),
            operator=session.username,
        )
        return {
            "status": "SUCCESS",
            "action": "FEEDER_CONFIG",
            "detail": "Đã lưu và áp dụng thông số chuyển động xuống ESP32-S3.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/connection")
def feeder_update_connection(
    body: FeederConnectionRequest,
    session: Annotated[Session, Depends(require_user)],
):
    try:
        status = get_feeder_service().update_connection(
            manual_ip=body.manual_ip,
            auto_discover=body.auto_discover,
            port=body.port,
            operator=session.username,
        )
        return {
            "status": "SUCCESS",
            "action": "FEEDER_CONNECTION",
            "detail": "Đã cập nhật cấu hình kết nối ESP32-S3.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/wifi")
def feeder_update_wifi(
    body: FeederWifiRequest,
    session: Annotated[Session, Depends(require_user)],
):
    try:
        status = get_feeder_service().update_wifi(
            ssid1=body.ssid1,
            pass1=body.pass1,
            ssid2=body.ssid2,
            pass2=body.pass2,
            reconnect=body.reconnect,
            operator=session.username,
        )
        return {
            "status": "SUCCESS",
            "action": "FEEDER_WIFI",
            "detail": "Đã lưu danh sách 2 mạng WiFi vào Flash của ESP32-S3.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/auto-sync")
def feeder_set_auto_sync(
    body: FeederAutoSyncRequest,
    session: Annotated[Session, Depends(require_user)],
):
    try:
        status = get_feeder_service().set_auto_sync_speed(
            body.enabled,
            operator=session.username,
        )
        label = "BẬT" if body.enabled else "TẮT"
        return {
            "status": "SUCCESS",
            "action": "FEEDER_AUTO_SYNC",
            "detail": f"Đã {label} tự đồng bộ tốc độ cấp thuốc theo (D58 × D320).",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/speed-profiles")
def feeder_update_speed_profiles(
    body: FeederSpeedProfilesRequest,
    session: Annotated[Session, Depends(require_user)],
):
    try:
        raw_profiles = {k: v.model_dump() for k, v in body.profiles.items()}
        status = get_feeder_service().update_speed_profiles(
            raw_profiles,
            reset_defaults=body.reset_defaults,
            operator=session.username,
        )
        detail = (
            "Đã khôi phục bảng tốc độ cấp thuốc mặc định theo từng tổ hợp (D58 × D320)."
            if body.reset_defaults
            else "Đã lưu bảng tốc độ cấp thuốc theo từng tổ hợp (D58 × D320)."
        )
        return {
            "status": "SUCCESS",
            "action": "FEEDER_SPEED_PROFILES",
            "detail": detail,
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/apply-speed-profile")
def feeder_apply_speed_profile(session: Annotated[Session, Depends(require_user)]):
    try:
        status = get_feeder_service().apply_active_speed_profile(operator=session.username)
        combo = (status.get("speed_sync") or {}).get("active_combo") or "PLC"
        return {
            "status": "SUCCESS",
            "action": "FEEDER_APPLY_SPEED_PROFILE",
            "detail": f"Đã áp dụng tốc độ motor đẩy theo tổ hợp {combo} xuống ESP32-S3.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)


@router.post("/reboot")
def feeder_reboot(session: Annotated[Session, Depends(require_user)]):
    try:
        status = get_feeder_service().reboot_feeder(operator=session.username)
        return {
            "status": "SUCCESS",
            "action": "FEEDER_REBOOT",
            "detail": "Đã gửi lệnh khởi động lại ESP32-S3.",
            "feeder": status,
        }
    except FeederCommandError as exc:
        return _error_response(exc)
