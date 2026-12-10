"""Supervisory Auto Control API (M500 START / M502 STOP).

Provides secure, authenticated endpoints for Web SCADA operators to start or
stop the AUTO cycle on the Mitsubishi PLC via MC Protocol UDP (3E Frame).
"""
import socket
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from backend.auth import require_user
from database.auth import Session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auto-control", tags=["Auto Control"])

PLC_IP = "192.168.0.10"
PLC_PORT = 5040
ALLOWED_BELT_SPEEDS = (1000, 2000, 3000, 4000, 5000)
ALLOWED_ROBOT_SPEEDS = (10000, 20000, 27000)
ROBOT_SPEED_M_BITS = {10000: 34, 20000: 35, 27000: 38}

ROOT = Path(__file__).resolve().parents[1]
FLYPICK_PATH = ROOT / ".runtime" / "canonical_runtime" / "flypick_live.json"
STATUS_PATH = ROOT / ".runtime" / "canonical_runtime" / "active_status.json"

_CACHED_PLC_STATE = {
    "connected": False,
    "d200": None,
    "m505": 0,
    "is_running": False,
    "belt_speed_mm_min": None,
    "robot_speed_mm_min": None,
    "last_check": 0.0
}
_PLC_LOCK = threading.Lock()


class SpeedConfigRequest(BaseModel):
    belt_speed_mm_min: int | None = None
    robot_speed_mm_min: int | None = None


def read_plc_live_state(timeout: float = 0.2) -> dict:
    """Read D200, M505 and optional D58/D320 speeds from Mitsubishi PLC via UDP MC Protocol."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        # 1. Read D200 (1 word)
        body_d = bytes.fromhex("10 00 01 04 00 00 c8 00 00 a8 01 00")
        frame_d = bytes.fromhex("50 00 00 ff ff 03 00") + len(body_d).to_bytes(2, "little") + body_d
        s.sendto(frame_d, (PLC_IP, PLC_PORT))
        resp_d, _ = s.recvfrom(1024)
        d200 = int.from_bytes(resp_d[11:13], "little") if len(resp_d) >= 13 else None

        # 2. Read M505 (1 bit)
        body_m = bytes.fromhex("10 00 01 04 01 00 f9 01 00 90 01 00")
        frame_m = bytes.fromhex("50 00 00 ff ff 03 00") + len(body_m).to_bytes(2, "little") + body_m
        s.sendto(frame_m, (PLC_IP, PLC_PORT))
        resp_m, _ = s.recvfrom(1024)
        m505 = (resp_m[11] >> 4) if len(resp_m) >= 12 else 0

        # 3. Best-effort read of conveyor speed (D58, 32-bit 0.01 mm/min) and robot speed (D320, mm/min)
        belt_speed_mm_min = None
        robot_speed_mm_min = None
        try:
            body_d58 = bytes.fromhex("10 00 01 04 00 00") + (58).to_bytes(3, "little") + b"\xa8\x02\x00"
            frame_d58 = bytes.fromhex("50 00 00 ff ff 03 00") + len(body_d58).to_bytes(2, "little") + body_d58
            s.sendto(frame_d58, (PLC_IP, PLC_PORT))
            resp_d58, _ = s.recvfrom(1024)
            if len(resp_d58) >= 15 and int.from_bytes(resp_d58[9:11], "little") == 0:
                d58_counts = int.from_bytes(resp_d58[11:15], "little", signed=True)
                if d58_counts > 0:
                    belt_speed_mm_min = round(float(d58_counts) / 100.0, 1)

            body_d320 = bytes.fromhex("10 00 01 04 00 00") + (320).to_bytes(3, "little") + b"\xa8\x01\x00"
            frame_d320 = bytes.fromhex("50 00 00 ff ff 03 00") + len(body_d320).to_bytes(2, "little") + body_d320
            s.sendto(frame_d320, (PLC_IP, PLC_PORT))
            resp_d320, _ = s.recvfrom(1024)
            if len(resp_d320) >= 13 and int.from_bytes(resp_d320[9:11], "little") == 0:
                d320_word = int.from_bytes(resp_d320[11:13], "little")
                if d320_word >= 1000:
                    robot_speed_mm_min = int(d320_word)
        except Exception:
            pass

        is_running = bool(m505 == 1 or (d200 is not None and d200 > 0))
        return {
            "connected": True,
            "d200": d200,
            "m505": m505,
            "is_running": is_running,
            "belt_speed_mm_min": belt_speed_mm_min,
            "robot_speed_mm_min": robot_speed_mm_min,
        }
    except Exception as exc:
        return {
            "connected": False,
            "d200": None,
            "m505": 0,
            "is_running": False,
            "belt_speed_mm_min": None,
            "robot_speed_mm_min": None,
            "error": str(exc)
        }
    finally:
        s.close()


def get_live_plc_state(cache_ttl: float = 0.8) -> dict:
    """Get live PLC state with small TTL caching to prevent HTTP latency spikes."""
    global _CACHED_PLC_STATE
    now = time.time()
    with _PLC_LOCK:
        if now - _CACHED_PLC_STATE["last_check"] < cache_ttl:
            return dict(_CACHED_PLC_STATE)

    state = read_plc_live_state(timeout=0.2)
    state["last_check"] = now
    with _PLC_LOCK:
        _CACHED_PLC_STATE = state
    return dict(state)


def pulse_m_bit(addr: int, timeout: float = 1.5) -> bool:
    """Send MC protocol 3E frame over UDP to write single M bit to 1."""
    body = bytes.fromhex("10 00 01 14 01 00") + addr.to_bytes(3, "little") + b"\x90\x01\x00\x10"
    frame = bytes.fromhex("50 00 00 ff ff 03 00") + len(body).to_bytes(2, "little") + body
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(frame, (PLC_IP, PLC_PORT))
        resp, _ = s.recvfrom(1024)
        if len(resp) < 11:
            raise RuntimeError(f"Short MC response ({len(resp)} bytes)")
        end_code = int.from_bytes(resp[9:11], "little")
        if end_code != 0:
            raise RuntimeError(f"MC Error end_code=0x{end_code:04X}")
        return True
    finally:
        s.close()


def write_d32(addr: int, value: int, timeout: float = 1.5) -> bool:
    """Send MC protocol 3E frame over UDP to write a 32-bit signed integer to two consecutive D words."""
    val_u32 = int(value) & 0xFFFFFFFF
    payload = (val_u32 & 0xFFFF).to_bytes(2, "little") + ((val_u32 >> 16) & 0xFFFF).to_bytes(2, "little")
    body = bytes.fromhex("10 00 01 14 00 00") + addr.to_bytes(3, "little") + b"\xa8\x02\x00" + payload
    frame = bytes.fromhex("50 00 00 ff ff 03 00") + len(body).to_bytes(2, "little") + body
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(frame, (PLC_IP, PLC_PORT))
        resp, _ = s.recvfrom(1024)
        if len(resp) < 11:
            raise RuntimeError(f"Short MC response ({len(resp)} bytes)")
        end_code = int.from_bytes(resp[9:11], "little")
        if end_code != 0:
            raise RuntimeError(f"MC Error end_code=0x{end_code:04X}")
        return True
    finally:
        s.close()


@router.get("/daemon-status")
def get_daemon_status():
    """Return live AUTO Fly-Pick Daemon and Motion telemetry for Web SCADA."""
    data = {
        "status": "STANDBY",
        "running": False,
        "plc_connected": False,
        "speed_mm_min": 2000.0,
        "robot_speed_mm_min": 20000,
        "plc_belt_speed_mm_min": None,
        "plc_robot_speed_mm_min": None,
        "speed_editable": False,
        "encoder_pulses": 0,
        "robot_position": "HOME",
        "conveyor_queue_depth": 0,
        "adaptive_lead_times": {
            "HOME": 1.385,
            "BOX1": 1.470,
            "BOX2": 1.370,
            "BOX3": 1.510
        },
        "latest_adaptation": {
            "pos_error_mm": -14.30,
            "target_box": "BOX3",
            "lead_time": 1.295,
            "message": "Sai số đón đầu (Delta) : -14.30 mm -> [SỚM NHỊP 14.3mm] AI tự động giảm Lead Time BOX3 xuống 1.295s cho lần sau!"
        },
        "stats": {
            "total": 0,
            "ok_pass": 0,
            "box_1_partial": 0,
            "box_2_wrong": 0,
            "box_3_empty": 0,
            "missed": 0
        },
        "latest_pockets": {
            "pocket_ok": 10,
            "pocket_empty": 0,
            "pocket_wrong": 0
        },
        "plc_d200": None,
        "m505": 0,
        "vacuum_y0": False,
        "blowoff_y1": False,
        "updated_at_utc": None
    }

    # 1. Read live PLC hardware state directly
    plc_st = get_live_plc_state()
    if plc_st.get("connected"):
        data["plc_connected"] = True
        data["plc_d200"] = plc_st.get("d200")
        data["m505"] = plc_st.get("m505", 0)
        data["running"] = plc_st.get("is_running", False)
        data["status"] = "RUNNING" if data["running"] else "STOPPED"
        data["plc_belt_speed_mm_min"] = plc_st.get("belt_speed_mm_min")
        data["plc_robot_speed_mm_min"] = plc_st.get("robot_speed_mm_min")
        if plc_st.get("belt_speed_mm_min") is not None:
            data["speed_mm_min"] = plc_st["belt_speed_mm_min"]
        if plc_st.get("robot_speed_mm_min") is not None:
            data["robot_speed_mm_min"] = plc_st["robot_speed_mm_min"]
        if data["plc_d200"] == 30:
            data["vacuum_y0"] = True
        elif data["plc_d200"] == 40:
            data["blowoff_y1"] = True

    # 2. Read flypick_live.json for daemon coordination
    if FLYPICK_PATH.exists():
        try:
            with open(FLYPICK_PATH, "r", encoding="utf-8") as f:
                fp = json.load(f)
            # If PLC was not reached directly via UDP, fallback to file running flag
            if not data["plc_connected"] and "running" in fp:
                data["running"] = fp.get("running", False)
                data["status"] = "RUNNING" if data["running"] else "STOPPED"
            if data["plc_belt_speed_mm_min"] is None and "speed_mm_min" in fp:
                data["speed_mm_min"] = fp.get("speed_mm_min", 2000.0)
            if data["plc_robot_speed_mm_min"] is None and "y_axis_speed_mm_min" in fp:
                data["robot_speed_mm_min"] = int(round(float(fp.get("y_axis_speed_mm_min", 20000))))
            data["encoder_pulses"] = fp.get("encoder_pulses", 0)
            data["robot_position"] = fp.get("robot_position", "HOME")
            data["conveyor_queue_depth"] = fp.get("conveyor_queue_depth", 0)
            data["updated_at_utc"] = fp.get("updated_at_utc")
            if "stats" in fp and isinstance(fp["stats"], dict):
                data["stats"].update(fp["stats"])
            if "latest_pockets" in fp and isinstance(fp["latest_pockets"], dict):
                data["latest_pockets"].update(fp["latest_pockets"])
            if "latest_adaptation" in fp and isinstance(fp["latest_adaptation"], dict):
                data["latest_adaptation"].update(fp["latest_adaptation"])
            if "adaptive_lead_times" in fp and isinstance(fp["adaptive_lead_times"], dict):
                data["adaptive_lead_times"].update(fp["adaptive_lead_times"])
        except Exception as exc:
            logger.debug(f"Could not read flypick_live.json: {exc}")

    data["speed_editable"] = bool(
        data["plc_connected"] and not data["running"] and data["plc_d200"] == 0 and data["m505"] == 0
    )

    # 3. Check active_status.json if D200 not yet populated
    if data["plc_d200"] is None and STATUS_PATH.exists():
        try:
            with open(STATUS_PATH, "r", encoding="utf-8") as f:
                sp = json.load(f)
            plc_val = sp.get("plc", {}).get("values", {})
            auto_st = plc_val.get("auto_state")
            if isinstance(auto_st, list) and auto_st:
                data["plc_d200"] = auto_st[0]
            if data["plc_d200"] == 30:
                data["vacuum_y0"] = True
            elif data["plc_d200"] == 40:
                data["blowoff_y1"] = True
        except Exception as exc:
            logger.debug(f"Could not read active_status.json: {exc}")

    return data


@router.post("/start")
def auto_start(session: Annotated[Session, Depends(require_user)]):
    """Pulse M500 on PLC to activate AUTO mode and reset daemon stats for fresh run."""
    try:
        pulse_m_bit(500)
        logger.info(f"Operator {session.username} (ID: {session.user_id}) pulsed M500 (AUTO START) via Web SCADA")
        with _PLC_LOCK:
            _CACHED_PLC_STATE["connected"] = True
            _CACHED_PLC_STATE["is_running"] = True
            _CACHED_PLC_STATE["m505"] = 1
            _CACHED_PLC_STATE["d200"] = 10
            _CACHED_PLC_STATE["last_check"] = time.time()

        # Reset live session stats in flypick_live.json for a clean new run
        if FLYPICK_PATH.exists():
            try:
                with open(FLYPICK_PATH, "r", encoding="utf-8") as f:
                    fp_data = json.load(f)
                fp_data["running"] = True
                fp_data["conveyor_queue_depth"] = 0
                fp_data["stats"] = {
                    "total": 0,
                    "ok_pass": 0,
                    "box_1_partial": 0,
                    "box_2_wrong": 0,
                    "box_3_empty": 0,
                    "missed": 0
                }
                fp_data["latest_pockets"] = {
                    "pocket_ok": 0,
                    "pocket_empty": 0,
                    "pocket_wrong": 0
                }
                with open(FLYPICK_PATH, "w", encoding="utf-8") as f:
                    json.dump(fp_data, f, indent=2)
            except Exception:
                pass

        return {
            "status": "SUCCESS",
            "action": "START",
            "device": "M500",
            "detail": "Đã phát xung M500 thành công. Hệ thống chuyển sang AUTO RUN và làm mới số liệu ca chạy."
        }
    except Exception as exc:
        logger.warning(f"Failed to pulse M500 via Web SCADA: {exc}")
        return {
            "status": "WARNING",
            "action": "START",
            "device": "M500",
            "detail": f"Không thể gửi lệnh tới PLC ({PLC_IP}:{PLC_PORT}): {exc}"
        }


@router.post("/stop")
def auto_stop(session: Annotated[Session, Depends(require_user)]):
    """Pulse M502 on PLC to stop AUTO mode."""
    try:
        pulse_m_bit(502)
        logger.info(f"Operator {session.username} (ID: {session.user_id}) pulsed M502 (AUTO STOP) via Web SCADA")
        with _PLC_LOCK:
            _CACHED_PLC_STATE["connected"] = True
            _CACHED_PLC_STATE["is_running"] = False
            _CACHED_PLC_STATE["m505"] = 0
            _CACHED_PLC_STATE["d200"] = 0
            _CACHED_PLC_STATE["last_check"] = time.time()

        if FLYPICK_PATH.exists():
            try:
                with open(FLYPICK_PATH, "r", encoding="utf-8") as f:
                    fp_data = json.load(f)
                fp_data["running"] = False
                with open(FLYPICK_PATH, "w", encoding="utf-8") as f:
                    json.dump(fp_data, f, indent=2)
            except Exception:
                pass

        # Interlock: immediately request feeder stop when sorting AUTO stops.
        try:
            from core.feeder_service import get_feeder_service
            get_feeder_service().notify_sorter_stopped(source="WEB_SCADA_M502")
        except Exception as exc:
            logger.debug(f"Feeder interlock stop notification skipped: {exc}")

        return {
            "status": "SUCCESS",
            "action": "STOP",
            "device": "M502",
            "detail": "Đã phát xung M502 thành công. Hệ thống chuyển sang AUTO STOP."
        }
    except Exception as exc:
        logger.warning(f"Failed to pulse M502 via Web SCADA: {exc}")
        return {
            "status": "WARNING",
            "action": "STOP",
            "device": "M502",
            "detail": f"Không thể gửi lệnh tới PLC ({PLC_IP}:{PLC_PORT}): {exc}"
        }


@router.post("/reset-track")
@router.post("/reset-track-id")
def reset_track(session: Annotated[Session, Depends(require_user)]):
    """Signal Vision AI and runtime to reset Track ID counter back to T00001."""
    try:
        logger.info(f"Operator {session.username} (ID: {session.user_id}) requested RESET TRACK ID via Web SCADA")

        # 1. Write reset request file for Vision Standalone / VisionSession
        reset_dir = ROOT / ".runtime" / "vision_standalone"
        reset_dir.mkdir(parents=True, exist_ok=True)
        reset_req = reset_dir / "reset_track.request"
        reset_data = {
            "requested_at_utc": datetime.now(timezone.utc).isoformat(),
            "operator": session.username,
            "action": "RESET_TRACK_ID"
        }
        with open(reset_req, "w", encoding="utf-8") as f:
            json.dump(reset_data, f)

        # Also write to .runtime/resets/ for durable tracking history
        gen_dir = ROOT / ".runtime" / "resets"
        gen_dir.mkdir(parents=True, exist_ok=True)
        with open(gen_dir / f"web-reset-{int(time.time())}.json", "w", encoding="utf-8") as f:
            json.dump(reset_data, f)

        # 2. Reset flypick_live.json tracking queue & stats if present
        if FLYPICK_PATH.exists():
            try:
                with open(FLYPICK_PATH, "r", encoding="utf-8") as f:
                    fp = json.load(f)
                fp["conveyor_queue_depth"] = 0
                fp["stats"] = {
                    "total": 0,
                    "ok_pass": 0,
                    "box_1_partial": 0,
                    "box_2_wrong": 0,
                    "box_3_empty": 0,
                    "missed": 0
                }
                fp["latest_pockets"] = {
                    "pocket_ok": 0,
                    "pocket_empty": 0,
                    "pocket_wrong": 0
                }
                with open(FLYPICK_PATH, "w", encoding="utf-8") as f:
                    json.dump(fp, f, indent=2)
            except Exception:
                pass

        return {
            "status": "SUCCESS",
            "action": "RESET_TRACK",
            "detail": "Đã phát lệnh đặt lại mã vỉ (Reset Track ID) thành công. Vỉ tiếp theo sẽ bắt đầu từ T00001."
        }
    except Exception as exc:
        logger.warning(f"Failed to reset track ID: {exc}")
        return {
            "status": "WARNING",
            "action": "RESET_TRACK",
            "detail": f"Không thể reset Track ID: {exc}"
        }


@router.post("/set-speed")
def set_machine_speed(payload: SpeedConfigRequest, session: Annotated[Session, Depends(require_user)]):
    """Set conveyor belt speed (D58) and/or XYZ robot speed (M34/M35/M38 -> D320) ONLY while PLC is STOP."""
    belt_speed = payload.belt_speed_mm_min
    robot_speed = payload.robot_speed_mm_min
    if belt_speed is None and robot_speed is None:
        raise HTTPException(status_code=422, detail="Cần chọn tốc độ băng tải hoặc tốc độ trục XYZ.")
    if belt_speed is not None and belt_speed not in ALLOWED_BELT_SPEEDS:
        raise HTTPException(
            status_code=422,
            detail=f"Tốc độ băng tải chỉ hỗ trợ các mức chuẩn {ALLOWED_BELT_SPEEDS} mm/min."
        )
    if robot_speed is not None and robot_speed not in ALLOWED_ROBOT_SPEEDS:
        raise HTTPException(
            status_code=422,
            detail=f"Tốc độ trục XYZ chỉ hỗ trợ {ALLOWED_ROBOT_SPEEDS} mm/min."
        )

    live = read_plc_live_state(timeout=0.4)
    if not live.get("connected"):
        return {
            "status": "WARNING",
            "action": "SET_SPEED",
            "detail": f"Chưa kết nối được với PLC ({PLC_IP}:{PLC_PORT}). Không thể ghi tốc độ."
        }
    if live.get("is_running") or live.get("d200") != 0 or live.get("m505") != 0:
        return {
            "status": "WARNING",
            "action": "SET_SPEED",
            "detail": (
                f"Máy đang không ở trạng thái STOP (D200={live.get('d200')}, M505={live.get('m505')}). "
                "Chỉ được thay đổi tốc độ khi máy đang STOP."
            )
        }

    changed_parts = []
    try:
        if belt_speed is not None:
            write_d32(58, belt_speed * 100)
            changed_parts.append(f"Băng tải D58 = {belt_speed} mm/min")
        if robot_speed is not None:
            m_addr = ROBOT_SPEED_M_BITS[robot_speed]
            pulse_m_bit(m_addr)
            changed_parts.append(f"Trục XYZ D320 = {robot_speed:,} mm/min (M{m_addr})")

        logger.info(
            f"Operator {session.username} (ID: {session.user_id}) set PLC speed while STOP: "
            + ", ".join(changed_parts)
        )
        with _PLC_LOCK:
            _CACHED_PLC_STATE["connected"] = True
            _CACHED_PLC_STATE["d200"] = 0
            _CACHED_PLC_STATE["m505"] = 0
            _CACHED_PLC_STATE["is_running"] = False
            if belt_speed is not None:
                _CACHED_PLC_STATE["belt_speed_mm_min"] = float(belt_speed)
            if robot_speed is not None:
                _CACHED_PLC_STATE["robot_speed_mm_min"] = int(robot_speed)
            _CACHED_PLC_STATE["last_check"] = time.time()

        effective_belt = belt_speed if belt_speed is not None else live.get("belt_speed_mm_min")
        effective_robot = robot_speed if robot_speed is not None else live.get("robot_speed_mm_min")
        feeder_synced = False
        try:
            from core.feeder_service import get_feeder_service

            feeder_synced = bool(
                get_feeder_service().notify_plc_speed_changed(
                    effective_belt,
                    effective_robot,
                    operator=session.username,
                )
            )
        except Exception as feeder_exc:
            logger.debug(f"Feeder auto-sync after PLC speed change skipped: {feeder_exc}")

        detail_msg = "Đã cập nhật thành công khi máy STOP: " + " • ".join(changed_parts)
        if feeder_synced:
            detail_msg += " • Đã tự đồng bộ tốc độ cấp thuốc ESP32."

        return {
            "status": "SUCCESS",
            "action": "SET_SPEED",
            "belt_speed_mm_min": effective_belt,
            "robot_speed_mm_min": effective_robot,
            "feeder_speed_synced": feeder_synced,
            "detail": detail_msg
        }
    except Exception as exc:
        logger.warning(f"Failed to set PLC speed via Web SCADA: {exc}")
        return {
            "status": "WARNING",
            "action": "SET_SPEED",
            "detail": f"Lỗi gửi cấu hình tốc độ tới PLC ({PLC_IP}:{PLC_PORT}): {exc}"
        }
