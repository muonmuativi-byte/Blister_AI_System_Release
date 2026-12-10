"""Independent WiFi LAN service for the ESP32-S3 blister feeder subsystem.

Communicates directly with the ESP32-S3 over local WiFi LAN (no Firebase, no
USB requirement) and enforces two-way interlock with the PLC sorting line:
- Feeder START is blocked unless the PLC sorting line is actively RUN.
- Feeder is automatically stopped whenever the PLC sorting line stops
  (either via Web SCADA M502 or physical cabinet OFF X53).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import json
import logging
import math
from pathlib import Path
import socket
import threading
import time
from typing import Any, Callable

import requests

from core.settings import ROOT

logger = logging.getLogger(__name__)

FEEDER_CONFIG_PATH = ROOT / ".runtime" / "feeder" / "feeder_config.json"
FLYPICK_LIVE_PATH = ROOT / ".runtime" / "canonical_runtime" / "flypick_live.json"
UDP_DISCOVERY_PORT = 50555
MDNS_HOSTNAME = "blister-feeder.local"
DEFAULT_HTTP_PORT = 80
DEFAULT_POLL_INTERVAL_S = 0.25
DEFAULT_STALE_AFTER_S = 2.5
DEFAULT_HTTP_TIMEOUT_S = 0.75
MAX_EVENTS = 80

SUPPORTED_BELT_SPEEDS = (1000, 2000, 3000, 4000, 5000)
SUPPORTED_ROBOT_SPEEDS = (10000, 20000, 27000)
DEFAULT_PULSES_PER_STROKE = 1200

# Bảng tốc độ đẩy chuẩn cho từng tổ hợp (Băng tải D58 × Robot XYZ D320),
# đảm bảo vừa không chồng vỉ (Pitch >= 130 mm) vừa đủ chu kỳ cho Robot bắt kịp (0 missed).
DEFAULT_SPEED_PROFILES: dict[str, dict[str, int]] = {
    "1000_R10000": {"step_period_us": 1400, "cycle_gap_ms": 4440},
    "1000_R20000": {"step_period_us": 1400, "cycle_gap_ms": 4440},
    "1000_R27000": {"step_period_us": 1400, "cycle_gap_ms": 4440},
    "2000_R10000": {"step_period_us": 1200, "cycle_gap_ms": 1320},
    "2000_R20000": {"step_period_us": 1200, "cycle_gap_ms": 1020},
    "2000_R27000": {"step_period_us": 1200, "cycle_gap_ms": 1020},
    "3000_R20000": {"step_period_us": 1100, "cycle_gap_ms": 460},
    "3000_R27000": {"step_period_us": 1000, "cycle_gap_ms": 300},
    "4000_R20000": {"step_period_us": 1100, "cycle_gap_ms": 460},
    "4000_R27000": {"step_period_us": 1000, "cycle_gap_ms": 300},
    "5000_R27000": {"step_period_us": 950, "cycle_gap_ms": 320},
}

_ROBOT_SAFE_CYCLE_S: dict[int, float] = {
    10000: 3.8,
    20000: 2.9,
    27000: 2.5,
}


def default_speed_profiles_copy() -> dict[str, dict[str, int]]:
    return {k: dict(v) for k, v in DEFAULT_SPEED_PROFILES.items()}


def normalize_speed_combo_key(
    belt_speed_mm_min: float | None,
    robot_speed_mm_min: float | None,
) -> str | None:
    if (
        belt_speed_mm_min is None
        or robot_speed_mm_min is None
        or not math.isfinite(float(belt_speed_mm_min))
        or not math.isfinite(float(robot_speed_mm_min))
        or float(belt_speed_mm_min) <= 0
        or float(robot_speed_mm_min) <= 0
    ):
        return None
    belt_val = float(belt_speed_mm_min)
    robot_val = float(robot_speed_mm_min)
    belt_snap = min(SUPPORTED_BELT_SPEEDS, key=lambda s: abs(s - belt_val))
    if abs(belt_snap - belt_val) > 300.0:
        belt_snap = int(round(belt_val / 500.0) * 500)
    robot_snap = min(SUPPORTED_ROBOT_SPEEDS, key=lambda s: abs(s - robot_val))
    if abs(robot_snap - robot_val) > 2500.0:
        robot_snap = int(round(robot_val / 1000.0) * 1000)
    return f"{int(belt_snap)}_R{int(robot_snap)}"


def resolve_speed_profile(
    belt_speed_mm_min: float | None,
    robot_speed_mm_min: float | None,
    profiles: dict[str, dict[str, int]] | None = None,
    *,
    pulses_per_stroke: int = DEFAULT_PULSES_PER_STROKE,
    turn_pause_ms: int = 0,
) -> dict[str, Any] | None:
    combo = normalize_speed_combo_key(belt_speed_mm_min, robot_speed_mm_min)
    if combo is None:
        return None
    table = default_speed_profiles_copy()
    if profiles:
        for k, v in profiles.items():
            if isinstance(v, dict) and "step_period_us" in v and "cycle_gap_ms" in v:
                table[str(k)] = {
                    "step_period_us": int(v["step_period_us"]),
                    "cycle_gap_ms": int(v["cycle_gap_ms"]),
                }
    if combo in table:
        entry = table[combo]
        return {
            "combo": combo,
            "step_period_us": int(entry["step_period_us"]),
            "cycle_gap_ms": int(entry["cycle_gap_ms"]),
            "source": "PROFILE",
        }
    # Safe physics fallback for any valid combo not explicitly listed (e.g. 3000_R10000)
    belt_s = float(belt_speed_mm_min) / 60.0
    robot_snap = min(SUPPORTED_ROBOT_SPEEDS, key=lambda s: abs(s - float(robot_speed_mm_min)))
    min_cycle_s = max(130.0 / max(belt_s, 1.0), _ROBOT_SAFE_CYCLE_S.get(robot_snap, 3.0))
    step_period_us = 1200 if robot_snap <= 10000 else (1100 if robot_snap <= 20000 else 1000)
    stroke_s = (2.0 * max(100, int(pulses_per_stroke)) * step_period_us) / 1_000_000.0
    gap_ms = max(250, min(10000, int(round((min_cycle_s - stroke_s) * 1000.0 - max(0, int(turn_pause_ms))))))
    return {
        "combo": combo,
        "step_period_us": step_period_us,
        "cycle_gap_ms": gap_ms,
        "source": "PHYSICS_FALLBACK",
    }


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_ipv4(value: str | None) -> bool:
    if not value or not isinstance(value, str):
        return False
    try:
        ipaddress.IPv4Address(value.strip())
        return True
    except ValueError:
        return False


def _local_ipv4_addresses() -> list[str]:
    """Return active non-loopback IPv4 addresses on this Windows/Linux host."""
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def _subnet_broadcast_targets() -> list[str]:
    targets = ["255.255.255.255"]
    for ip in _local_ipv4_addresses():
        parts = ip.split(".")
        if len(parts) == 4:
            # Skip PLC/Basler wired subnet 192.168.0.x unless no other subnet exists,
            # while still probing all non-loopback /24 WiFi subnets cleanly.
            bcast = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
            if bcast not in targets:
                targets.append(bcast)
    return targets


def default_sorter_state_reader() -> dict[str, Any]:
    """Read live PLC sorting state (D200/M505/D58/D320) without writing PLC or touching daemon."""
    from backend.auto_control import get_live_plc_state

    st = get_live_plc_state(cache_ttl=0.2)
    connected = bool(st.get("connected"))
    is_running = bool(connected and st.get("is_running"))
    return {
        "connected": connected,
        "is_running": is_running,
        "d200": st.get("d200"),
        "m505": st.get("m505", 0),
        "belt_speed_mm_min": st.get("belt_speed_mm_min"),
        "robot_speed_mm_min": st.get("robot_speed_mm_min"),
    }


def _read_d58_speed_readonly(timeout: float = 0.2) -> float | None:
    """Read PLC D58 (2 words, 100 counts = 1 mm/min) read-only via MC 3E UDP."""
    from backend.auto_control import PLC_IP, PLC_PORT

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        # Read 2 words starting at D58 (0x3A 0x00 0x00, device code 0xA8)
        body = bytes.fromhex("10 00 01 04 00 00 3a 00 00 a8 02 00")
        frame = bytes.fromhex("50 00 00 ff ff 03 00") + len(body).to_bytes(2, "little") + body
        s.sendto(frame, (PLC_IP, PLC_PORT))
        resp, _ = s.recvfrom(1024)
        if len(resp) < 15:
            return None
        end_code = int.from_bytes(resp[9:11], "little")
        if end_code != 0:
            return None
        raw_d58 = int.from_bytes(resp[11:15], "little", signed=False)
        speed = float(raw_d58) / 100.0
        return speed if math.isfinite(speed) and 0.0 < speed <= 20000.0 else None
    except Exception:
        return None
    finally:
        s.close()


def default_belt_speed_reader(sorter_state: dict[str, Any]) -> float | None:
    """Resolve current conveyor belt speed (mm/min) without inventing missing values."""
    cached = sorter_state.get("belt_speed_mm_min")
    if isinstance(cached, (int, float)) and not isinstance(cached, bool) and math.isfinite(cached) and cached > 0:
        return float(cached)
    if sorter_state.get("connected"):
        d58_speed = _read_d58_speed_readonly()
        if d58_speed is not None:
            return d58_speed
    if FLYPICK_LIVE_PATH.is_file():
        try:
            fp = json.loads(FLYPICK_LIVE_PATH.read_text(encoding="utf-8"))
            val = fp.get("speed_mm_min")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0:
                return float(val)
        except Exception:
            pass
    return None


def default_robot_speed_reader(sorter_state: dict[str, Any]) -> float | None:
    """Resolve current XYZ robot speed D320 (mm/min) without inventing missing values."""
    cached = sorter_state.get("robot_speed_mm_min")
    if isinstance(cached, (int, float)) and not isinstance(cached, bool) and math.isfinite(cached) and cached > 0:
        return float(cached)
    if FLYPICK_LIVE_PATH.is_file():
        try:
            fp = json.loads(FLYPICK_LIVE_PATH.read_text(encoding="utf-8"))
            val = fp.get("y_axis_speed_mm_min")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0:
                return float(val)
        except Exception:
            pass
    return None


def compute_spacing_metrics(
    telemetry: dict[str, Any] | None,
    belt_speed_mm_min: float | None,
    robot_speed_mm_min: float | None = None,
) -> dict[str, Any]:
    """Compute blister feed cycle time, throughput, and spacing vs conveyor + robot speed."""
    robot_clean = (
        round(float(robot_speed_mm_min), 1)
        if robot_speed_mm_min is not None and math.isfinite(float(robot_speed_mm_min)) and float(robot_speed_mm_min) > 0
        else None
    )
    combo_key = normalize_speed_combo_key(belt_speed_mm_min, robot_clean)
    if not telemetry:
        return {
            "cycle_time_s": None,
            "rate_per_min": None,
            "belt_speed_mm_min": round(float(belt_speed_mm_min), 1) if belt_speed_mm_min else None,
            "robot_speed_mm_min": robot_clean,
            "active_combo": combo_key,
            "estimated_pitch_mm": None,
            "recommended_min_pitch_mm": None,
            "target_pitch_mm": None,
            "pitch_assessment": "UNKNOWN",
            "assessment_note": "Chưa có dữ liệu từ ESP32-S3.",
        }

    pulses = int(telemetry.get("pulses_per_stroke") or 0)
    period_us = int(telemetry.get("step_period_us") or 0)
    turn_ms = int(telemetry.get("turn_pause_ms") or 0)
    gap_ms = int(telemetry.get("cycle_gap_ms") or 0)
    if pulses <= 0 or period_us <= 0:
        return {
            "cycle_time_s": None,
            "rate_per_min": None,
            "belt_speed_mm_min": round(float(belt_speed_mm_min), 1) if belt_speed_mm_min else None,
            "robot_speed_mm_min": robot_clean,
            "active_combo": combo_key,
            "estimated_pitch_mm": None,
            "recommended_min_pitch_mm": None,
            "target_pitch_mm": None,
            "pitch_assessment": "UNKNOWN",
            "assessment_note": "Thông số xung chưa hợp lệ.",
        }

    cycle_time_s = (2.0 * pulses * period_us) / 1_000_000.0 + (turn_ms + gap_ms) / 1000.0
    rate_per_min = 60.0 / cycle_time_s if cycle_time_s > 0 else None

    if belt_speed_mm_min is None or not math.isfinite(belt_speed_mm_min) or belt_speed_mm_min <= 0:
        return {
            "cycle_time_s": round(cycle_time_s, 3),
            "rate_per_min": round(rate_per_min, 2) if rate_per_min else None,
            "belt_speed_mm_min": None,
            "robot_speed_mm_min": robot_clean,
            "active_combo": None,
            "estimated_pitch_mm": None,
            "recommended_min_pitch_mm": None,
            "target_pitch_mm": None,
            "pitch_assessment": "UNKNOWN",
            "assessment_note": "Chưa đọc được tốc độ băng tải (D58) để tính khoảng cách vỉ.",
        }

    belt_mm_s = belt_speed_mm_min / 60.0
    pitch_mm = belt_mm_s * cycle_time_s
    if belt_speed_mm_min >= 2500.0:
        min_pitch = 120.0
        target_pitch = 140.0
    else:
        min_pitch = 100.0
        target_pitch = 100.0

    robot_min_cycle = None
    if robot_clean is not None:
        robot_snap = min(SUPPORTED_ROBOT_SPEEDS, key=lambda s: abs(s - robot_clean))
        robot_min_cycle = _ROBOT_SAFE_CYCLE_S.get(robot_snap)

    if robot_min_cycle is not None and cycle_time_s < robot_min_cycle - 0.05:
        assessment = "TOO_CLOSE"
        note = (
            f"Cảnh báo chu kỳ cấp ({cycle_time_s:.2f} s) nhanh hơn chu kỳ an toàn Robot "
            f"{robot_clean:.0f} mm/min (≥ {robot_min_cycle:.1f} s) — nên tăng Cycle Gap hoặc bật Auto-Sync!"
        )
    elif pitch_mm >= target_pitch:
        assessment = "OK"
        robot_suffix = f" × Robot {robot_clean:.0f}" if robot_clean is not None else ""
        note = f"Đạt khoảng cách an toàn ({pitch_mm:.1f} mm ≥ {target_pitch:.0f} mm @ {belt_speed_mm_min:.0f}{robot_suffix} mm/min)."
    elif pitch_mm >= min_pitch:
        assessment = "OK"
        note = f"Đạt ngưỡng tối thiểu ({pitch_mm:.1f} mm ≥ {min_pitch:.0f} mm @ {belt_speed_mm_min:.0f} mm/min)."
    else:
        assessment = "TOO_CLOSE"
        note = (
            f"Cảnh báo: khoảng cách ước tính {pitch_mm:.1f} mm < {min_pitch:.0f} mm "
            f"@ {belt_speed_mm_min:.0f} mm/min — tăng Cycle Gap hoặc giảm tốc xung để tránh missed!"
        )

    return {
        "cycle_time_s": round(cycle_time_s, 3),
        "rate_per_min": round(rate_per_min, 2) if rate_per_min else None,
        "belt_speed_mm_min": round(belt_speed_mm_min, 1),
        "robot_speed_mm_min": robot_clean,
        "active_combo": combo_key,
        "estimated_pitch_mm": round(pitch_mm, 1),
        "recommended_min_pitch_mm": min_pitch,
        "target_pitch_mm": target_pitch,
        "pitch_assessment": assessment,
        "assessment_note": note,
    }


def _normalize_esp_telemetry(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "device": raw.get("device", "blister-feeder"),
        "firmware_version": raw.get("firmwareVersion", "unknown"),
        "state": raw.get("state", "UNKNOWN"),
        "system_state": raw.get("systemState", "UNKNOWN"),
        "phase": raw.get("phase", "—"),
        "raw_phase": raw.get("rawPhase", "UNKNOWN"),
        "stroke_pulses": int(raw.get("strokePulses", 0)),
        "pulses_per_stroke": int(raw.get("pulsesPerStroke", 1200)),
        "total_pulses": int(raw.get("totalPulses", 0)),
        "completed_cycles": int(raw.get("completedCycles", 0)),
        "measured_pps": int(raw.get("measuredPps", 0)),
        "target_pps": int(raw.get("targetPps", 833)),
        "step_period_us": int(raw.get("stepPeriodUs", 1200)),
        "turn_pause_ms": int(raw.get("turnPauseMs", 0)),
        "cycle_gap_ms": int(raw.get("cycleGapMs", 400)),
        "stop_after_full_cycle": bool(raw.get("stopAfterFullCycle", True)),
        "heartbeat_timeout_ms": int(raw.get("heartbeatTimeoutMs", 5000)),
        "stop_requested": bool(raw.get("stopRequested", False)),
        "stop_reason": str(raw.get("stopReason", "NONE")),
        "gpio7_low": bool(raw.get("gpio7Low", False)),
        "gpio8_low": bool(raw.get("gpio8Low", False)),
        "noise_count": int(raw.get("noiseCount", 0)),
        "sorter_synced": bool(raw.get("sorterSynced", False)),
        "sorter_running": bool(raw.get("sorterRunning", False)),
        "start_blocked": bool(raw.get("startBlocked", False)),
        "blocked_reason": str(raw.get("blockedReason", "NONE")),
        "wifi_connected": bool(raw.get("wifiConnected", False)),
        "ap_active": bool(raw.get("apActive", False)),
        "wifi_slot": int(raw.get("wifiSlot", 0)),
        "wifi_ssid": str(raw.get("wifiSsid", "")),
        "wifi_slot1_ssid": str(raw.get("wifiSlot1Ssid", "")),
        "wifi_slot2_ssid": str(raw.get("wifiSlot2Ssid", "")),
        "local_ip": str(raw.get("localIp", "")),
        "http_port": int(raw.get("httpPort", DEFAULT_HTTP_PORT)),
        "wifi_rssi": int(raw.get("wifiRssi", 0)),
        "uptime_ms": int(raw.get("uptimeMs", 0)),
    }


@dataclass
class FeederConfig:
    manual_ip: str = ""
    auto_discover: bool = True
    port: int = DEFAULT_HTTP_PORT
    last_discovered_ip: str = ""
    auto_sync_speed: bool = True
    speed_profiles: dict[str, dict[str, int]] = field(default_factory=default_speed_profiles_copy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "manual_ip": self.manual_ip,
            "auto_discover": self.auto_discover,
            "port": self.port,
            "last_discovered_ip": self.last_discovered_ip,
            "auto_sync_speed": self.auto_sync_speed,
            "speed_profiles": {k: dict(v) for k, v in self.speed_profiles.items()},
        }


class FeederCommandError(RuntimeError):
    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class FeederService:
    """Manages WiFi LAN discovery, polling, commands, and sorter interlock for ESP32-S3."""

    def __init__(
        self,
        *,
        config_path: Path = FEEDER_CONFIG_PATH,
        sorter_reader: Callable[[], dict[str, Any]] | None = None,
        belt_speed_reader: Callable[[dict[str, Any]], float | None] | None = None,
        robot_speed_reader: Callable[[dict[str, Any]], float | None] | None = None,
        http_request: Callable[..., Any] | None = None,
        discover_fn: Callable[[float], tuple[str, int] | None] | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._config_path = Path(config_path)
        self._sorter_reader = sorter_reader or default_sorter_state_reader
        self._belt_speed_reader = belt_speed_reader or default_belt_speed_reader
        if robot_speed_reader is not None:
            self._robot_speed_reader = robot_speed_reader
        elif sorter_reader is not None:
            # When tests inject a mock sorter_reader without robot_speed_mm_min, do not read host flypick_live.json
            self._robot_speed_reader = lambda s: (
                float(s["robot_speed_mm_min"])
                if isinstance(s.get("robot_speed_mm_min"), (int, float))
                and not isinstance(s.get("robot_speed_mm_min"), bool)
                and math.isfinite(float(s["robot_speed_mm_min"]))
                and float(s["robot_speed_mm_min"]) > 0
                else None
            )
        else:
            self._robot_speed_reader = default_robot_speed_reader
        self._http_request = http_request or requests.request
        self._discover_fn = discover_fn or self._default_discover_esp32
        self._poll_interval_s = poll_interval_s
        self._stale_after_s = stale_after_s
        self._clock = clock

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._config = self._load_config()
        self._telemetry: dict[str, Any] | None = None
        self._last_success_mono: float | None = None
        self._last_success_utc: str | None = None
        self._last_error: str | None = None
        self._was_connected = False
        self._was_sorter_running = False
        self._was_start_blocked = False
        self._last_discovery_mono = -999.0
        self._last_belt_speed_mono = -999.0
        self._cached_belt_speed: float | None = None
        self._cached_robot_speed: float | None = None
        self._last_synced_combo: str | None = None
        self._last_sync_utc: str | None = None
        self._last_auto_sync_attempt_mono = -999.0
        self._last_sorter_state: dict[str, Any] = {
            "connected": False,
            "is_running": False,
            "d200": None,
            "m505": 0,
        }
        self._events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENTS)

    def _load_config(self) -> FeederConfig:
        if self._config_path.is_file():
            try:
                raw = json.loads(self._config_path.read_text(encoding="utf-8"))
                manual = str(raw.get("manual_ip", "")).strip()
                last_ip = str(raw.get("last_discovered_ip", "")).strip()
                port = int(raw.get("port", DEFAULT_HTTP_PORT))
                if not 1 <= port <= 65535:
                    port = DEFAULT_HTTP_PORT
                profiles = default_speed_profiles_copy()
                raw_profiles = raw.get("speed_profiles")
                if isinstance(raw_profiles, dict):
                    for k, v in raw_profiles.items():
                        if not isinstance(v, dict):
                            continue
                        try:
                            period = int(v.get("step_period_us", 0))
                            gap = int(v.get("cycle_gap_ms", -1))
                        except (TypeError, ValueError):
                            continue
                        if 200 <= period <= 10000 and 0 <= gap <= 10000:
                            profiles[str(k)] = {"step_period_us": period, "cycle_gap_ms": gap}
                return FeederConfig(
                    manual_ip=manual if _is_valid_ipv4(manual) else "",
                    auto_discover=bool(raw.get("auto_discover", True)),
                    port=port,
                    last_discovered_ip=last_ip if _is_valid_ipv4(last_ip) else "",
                    auto_sync_speed=bool(raw.get("auto_sync_speed", True)),
                    speed_profiles=profiles,
                )
            except Exception:
                pass
        return FeederConfig()

    def _save_config(self) -> None:
        try:
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            self._config_path.write_text(
                json.dumps(self._config.to_dict(), indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("Could not persist feeder config: %s", exc)

    def _record_event(self, event_type: str, message: str, *, level: str = "INFO", actor: str = "SYSTEM") -> None:
        with self._lock:
            self._events.appendleft({
                "timestamp_utc": _utc_iso(),
                "type": event_type,
                "level": level,
                "message": message,
                "actor": actor,
            })

    def _default_discover_esp32(self, timeout_s: float = 0.35) -> tuple[str, int] | None:
        """Listen/probe for ESP32-S3 UDP discovery broadcast or mDNS hostname."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.settimeout(timeout_s)
            try:
                sock.bind(("", UDP_DISCOVERY_PORT))
            except OSError:
                # Port already bound elsewhere; bind ephemeral and probe actively.
                sock.bind(("", 0))
            probe = b"BLISTER_FEEDER_DISCOVER"
            for bcast in _subnet_broadcast_targets():
                try:
                    sock.sendto(probe, (bcast, UDP_DISCOVERY_PORT))
                except OSError:
                    continue
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(1024)
                except socket.timeout:
                    break
                except OSError:
                    break
                try:
                    info = json.loads(data.decode("utf-8", errors="replace"))
                    if info.get("device") == "blister-feeder":
                        ip = str(info.get("ip") or addr[0]).strip()
                        port = int(info.get("port") or DEFAULT_HTTP_PORT)
                        if _is_valid_ipv4(ip) and 1 <= port <= 65535:
                            return (ip, port)
                except Exception:
                    continue
        except OSError:
            pass
        finally:
            sock.close()

        # Fallback: mDNS resolution (blister-feeder.local)
        try:
            ip = socket.gethostbyname(MDNS_HOSTNAME)
            if _is_valid_ipv4(ip):
                return (ip, DEFAULT_HTTP_PORT)
        except OSError:
            pass
        return None

    def _target_endpoint(self) -> tuple[str, int] | None:
        with self._lock:
            cfg = self._config
            if not cfg.auto_discover:
                return (cfg.manual_ip, cfg.port) if _is_valid_ipv4(cfg.manual_ip) else None
            if _is_valid_ipv4(cfg.last_discovered_ip):
                return (cfg.last_discovered_ip, cfg.port)
            if _is_valid_ipv4(cfg.manual_ip):
                return (cfg.manual_ip, cfg.port)
            return None

    def _http_call(
        self,
        method: str,
        path: str,
        *,
        ip: str,
        port: int,
        json_body: dict[str, Any] | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_S,
    ) -> tuple[int, dict[str, Any]]:
        url = f"http://{ip}:{port}{path}"
        resp = self._http_request(method, url, json=json_body, timeout=timeout)
        status = int(getattr(resp, "status_code", 200))
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid JSON response from ESP32")
        return status, data

    def _poll_once(self) -> None:
        sorter = self._sorter_reader()
        now_mono = self._clock()

        with self._lock:
            prev_sorter_running = self._was_sorter_running
            self._last_sorter_state = dict(sorter)
            self._was_sorter_running = bool(sorter.get("is_running"))
            if now_mono - self._last_belt_speed_mono >= 1.5:
                self._last_belt_speed_mono = now_mono
                read_speed = True
            else:
                read_speed = False

        if read_speed:
            belt_speed = self._belt_speed_reader(sorter)
            robot_speed = self._robot_speed_reader(sorter)
            with self._lock:
                self._cached_belt_speed = belt_speed
                self._cached_robot_speed = robot_speed

        endpoint = self._target_endpoint()
        if endpoint is None and self._config.auto_discover:
            if now_mono - self._last_discovery_mono >= 2.0:
                with self._lock:
                    self._last_discovery_mono = now_mono
                found = self._discover_fn(0.35)
                if found is not None:
                    found_ip, found_port = found
                    with self._lock:
                        self._config.last_discovered_ip = found_ip
                        self._config.port = found_port
                        self._save_config()
                    endpoint = (found_ip, found_port)

        if endpoint is None:
            with self._lock:
                self._handle_disconnect_locked(now_mono, "Chưa tìm thấy ESP32-S3 trên WiFi LAN.")
            return

        ip, port = endpoint
        sr_flag = "1" if sorter.get("is_running") else "0"
        try:
            code, raw = self._http_call(
                "GET",
                f"/api/status?sorter_running={sr_flag}",
                ip=ip,
                port=port,
            )
            if code != 200:
                raise RuntimeError(f"HTTP {code}")
            norm = _normalize_esp_telemetry(raw)
        except Exception as exc:
            # If cached discovered IP failed, retry discovery periodically
            with self._lock:
                self._handle_disconnect_locked(now_mono, f"Mất liên lạc ESP32 ({ip}:{port}): {exc}")
                should_rediscover = (
                    self._config.auto_discover
                    and (now_mono - self._last_discovery_mono >= 4.0)
                    and (self._last_success_mono is None or (now_mono - self._last_success_mono) > self._stale_after_s)
                )
                if should_rediscover:
                    self._last_discovery_mono = now_mono
            if should_rediscover:
                found = self._discover_fn(0.35)
                if found is not None and found != (ip, port):
                    with self._lock:
                        self._config.last_discovered_ip = found[0]
                        self._config.port = found[1]
                        self._save_config()
            return

        just_connected = False
        blocked_rising = False
        need_interlock_stop = False

        with self._lock:
            if not self._was_connected:
                just_connected = True
            self._was_connected = True
            self._telemetry = norm
            self._last_success_mono = now_mono
            self._last_success_utc = _utc_iso()
            self._last_error = None

            if norm["start_blocked"] and not self._was_start_blocked:
                blocked_rising = True
            self._was_start_blocked = norm["start_blocked"]

            sorter_now_running = bool(sorter.get("is_running"))
            feeder_active = norm["state"] in ("RUN", "STOPPING")
            if feeder_active and not sorter_now_running:
                need_interlock_stop = True
            elif prev_sorter_running and not sorter_now_running and feeder_active:
                need_interlock_stop = True

        if just_connected:
            self._record_event(
                "FEEDER_CONNECTED",
                f"Đã kết nối ESP32-S3 tại {ip}:{port} (SSID: {norm.get('wifi_ssid') or 'LAN'}).",
            )
        if blocked_rising:
            self._record_event(
                "PHYSICAL_START_BLOCKED",
                "Nút START (GPIO7) trên hộp cấp thuốc bị khóa vì Hệ thống Phân loại chưa RUN.",
                level="WARNING",
                actor="ESP32_GPIO7",
            )
        if need_interlock_stop:
            self._send_interlock_stop(ip, port)
        else:
            with self._lock:
                should_sync = (
                    self._config.auto_sync_speed
                    and norm["state"] in ("IDLE", "STOP")
                    and self._cached_belt_speed is not None
                    and self._cached_robot_speed is not None
                    and (now_mono - self._last_auto_sync_attempt_mono >= 1.5)
                )
                belt_cur = self._cached_belt_speed
                robot_cur = self._cached_robot_speed
            if should_sync:
                self._sync_speed_profile_if_needed(
                    ip,
                    port,
                    belt_cur,
                    robot_cur,
                    norm,
                    actor="AUTO_SYNC",
                    raise_on_error=False,
                )

    def _handle_disconnect_locked(self, now_mono: float, reason: str) -> None:
        self._last_error = reason
        if self._was_connected and (
            self._last_success_mono is None or (now_mono - self._last_success_mono) > self._stale_after_s
        ):
            self._was_connected = False
            self._events.appendleft({
                "timestamp_utc": _utc_iso(),
                "type": "FEEDER_DISCONNECTED",
                "level": "WARNING",
                "message": reason,
                "actor": "SYSTEM",
            })

    def _send_interlock_stop(self, ip: str, port: int) -> None:
        try:
            code, raw = self._http_call(
                "POST",
                "/api/command",
                ip=ip,
                port=port,
                json_body={
                    "action": "STOP",
                    "sorterRunning": False,
                    "reason": "SORTER STOPPED",
                },
            )
            if code == 200:
                norm = _normalize_esp_telemetry(raw)
                with self._lock:
                    self._telemetry = norm
                self._record_event(
                    "INTERLOCK_AUTO_STOP",
                    "Hệ thống Phân loại đã DỪNG -> Tự động phát lệnh DỪNG cơ cấu cấp thuốc.",
                    level="WARNING",
                    actor="INTERLOCK",
                )
        except Exception as exc:
            self._record_event(
                "INTERLOCK_STOP_FAILED",
                f"Không thể gửi lệnh tự dừng xuống ESP32 ({exc}); ESP32 watchdog sẽ tự dừng sau 5s.",
                level="CRITICAL",
                actor="INTERLOCK",
            )

    def notify_sorter_stopped(self, source: str = "WEB_SCADA") -> None:
        """Called immediately when Web SCADA M502 STOP is issued."""
        with self._lock:
            self._last_sorter_state = {
                **self._last_sorter_state,
                "is_running": False,
                "m505": 0,
                "d200": 0,
            }
            self._was_sorter_running = False
            endpoint = self._target_endpoint()
            connected = self._is_fresh_locked(self._clock())
        if endpoint and connected:
            self._send_interlock_stop(endpoint[0], endpoint[1])

    def _is_fresh_locked(self, now_mono: float) -> bool:
        return (
            self._telemetry is not None
            and self._last_success_mono is not None
            and (now_mono - self._last_success_mono) <= self._stale_after_s
        )

    def _worker_loop(self) -> None:
        # Short initial delay so ultra-short test lifespans stop without blocking on sockets.
        if self._stop_event.wait(0.05):
            return
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as exc:
                logger.debug("Feeder supervisor iteration failed: %s", exc)
            self._stop_event.wait(self._poll_interval_s)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="feeder-lan-supervisor",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def refresh_now(self) -> None:
        """Run one synchronous poll cycle (used by unit tests or explicit refresh)."""
        self._poll_once()

    def get_status(self) -> dict[str, Any]:
        now_mono = self._clock()
        # If background worker isn't running, refresh sorter interlock on read
        with self._lock:
            bg_alive = self._thread is not None and self._thread.is_alive()
        if not bg_alive:
            try:
                sorter = self._sorter_reader()
                belt_speed = self._belt_speed_reader(sorter)
                robot_speed = self._robot_speed_reader(sorter)
                with self._lock:
                    self._last_sorter_state = dict(sorter)
                    self._cached_belt_speed = belt_speed
                    self._cached_robot_speed = robot_speed
            except Exception:
                pass

        with self._lock:
            fresh = self._is_fresh_locked(now_mono)
            endpoint = self._target_endpoint()
            cfg = self._config
            sorter = dict(self._last_sorter_state)
            telemetry = dict(self._telemetry) if fresh and self._telemetry else None
            belt_speed = self._cached_belt_speed
            robot_speed = self._cached_robot_speed

            if fresh:
                connection_status = "CONNECTED"
                source = "REAL"
            elif endpoint is not None or self._last_success_mono is not None:
                connection_status = "DISCONNECTED"
                source = "UNKNOWN"
            else:
                connection_status = "NO_DEVICE"
                source = "UNKNOWN"

            sorter_connected = bool(sorter.get("connected"))
            sorter_running = bool(sorter_connected and sorter.get("is_running"))

            if connection_status != "CONNECTED":
                feeder_start_allowed = False
                block_reason = "ESP32-S3 chưa kết nối qua WiFi LAN."
            elif not sorter_connected:
                feeder_start_allowed = False
                block_reason = "Chưa kết nối được PLC phân loại; khóa bật cấp thuốc để đảm bảo an toàn."
            elif not sorter_running:
                feeder_start_allowed = False
                block_reason = "Hệ thống Phân loại đang DỪNG. Phải bật AUTO Phân loại trước!"
            elif telemetry and telemetry.get("gpio8_low"):
                feeder_start_allowed = False
                block_reason = "Nút STOP vật lý (GPIO8) trên hộp cấp thuốc đang bị giữ."
            else:
                feeder_start_allowed = True
                block_reason = None

            age_s = (
                round(max(0.0, now_mono - self._last_success_mono), 2)
                if self._last_success_mono is not None
                else None
            )

            pulses_ref = int(telemetry["pulses_per_stroke"]) if telemetry else DEFAULT_PULSES_PER_STROKE
            turn_ref = int(telemetry["turn_pause_ms"]) if telemetry else 0
            active_profile = resolve_speed_profile(
                belt_speed,
                robot_speed,
                cfg.speed_profiles,
                pulses_per_stroke=pulses_ref,
                turn_pause_ms=turn_ref,
            )
            in_sync = None
            if telemetry and active_profile:
                in_sync = (
                    int(telemetry.get("step_period_us") or 0) == active_profile["step_period_us"]
                    and int(telemetry.get("cycle_gap_ms") or -1) == active_profile["cycle_gap_ms"]
                )

            profiles_view: list[dict[str, Any]] = []
            for combo_key, entry in sorted(
                cfg.speed_profiles.items(),
                key=lambda kv: (int(kv[0].split("_R")[0]), int(kv[0].split("_R")[1])) if "_R" in kv[0] else (99999, 99999),
            ):
                b_spd = int(combo_key.split("_R")[0]) if "_R" in combo_key else 0
                r_spd = int(combo_key.split("_R")[1]) if "_R" in combo_key else 0
                p_us = int(entry["step_period_us"])
                g_ms = int(entry["cycle_gap_ms"])
                cyc_s = (2.0 * pulses_ref * p_us) / 1_000_000.0 + (turn_ref + g_ms) / 1000.0
                pitch_est = (b_spd / 60.0) * cyc_s if b_spd > 0 else None
                profiles_view.append({
                    "combo": combo_key,
                    "belt_speed_mm_min": b_spd,
                    "robot_speed_mm_min": r_spd,
                    "step_period_us": p_us,
                    "target_pps": int(round(1_000_000 / p_us)) if p_us > 0 else 0,
                    "cycle_gap_ms": g_ms,
                    "cycle_time_s": round(cyc_s, 2),
                    "rate_per_min": round(60.0 / cyc_s, 1) if cyc_s > 0 else None,
                    "estimated_pitch_mm": round(pitch_est, 1) if pitch_est is not None else None,
                    "is_active": bool(active_profile and active_profile["combo"] == combo_key),
                })

            return {
                "connection_status": connection_status,
                "source": source,
                "transport": "WIFI_LAN",
                "device_ip": endpoint[0] if endpoint else None,
                "port": endpoint[1] if endpoint else cfg.port,
                "manual_ip": cfg.manual_ip,
                "last_discovered_ip": cfg.last_discovered_ip,
                "auto_discover": cfg.auto_discover,
                "auto_sync_speed": cfg.auto_sync_speed,
                "age_seconds": age_s,
                "last_seen_utc": self._last_success_utc,
                "last_error": self._last_error if not fresh else None,
                "interlock": {
                    "sorter_connected": sorter_connected,
                    "sorter_running": sorter_running,
                    "sorter_d200": sorter.get("d200"),
                    "sorter_m505": sorter.get("m505", 0),
                    "feeder_start_allowed": feeder_start_allowed,
                    "block_reason": block_reason,
                },
                "telemetry": telemetry,
                "spacing_metrics": compute_spacing_metrics(telemetry, belt_speed, robot_speed),
                "speed_sync": {
                    "enabled": cfg.auto_sync_speed,
                    "belt_speed_mm_min": round(float(belt_speed), 1) if belt_speed else None,
                    "robot_speed_mm_min": round(float(robot_speed), 1) if robot_speed else None,
                    "active_combo": active_profile["combo"] if active_profile else None,
                    "active_profile": active_profile,
                    "in_sync": in_sync,
                    "last_synced_combo": self._last_synced_combo,
                    "last_sync_utc": self._last_sync_utc,
                },
                "speed_profiles": profiles_view,
                "events": list(self._events)[:25],
            }

    def _require_connected_endpoint(self) -> tuple[str, int]:
        endpoint = self._target_endpoint()
        if endpoint is None:
            raise FeederCommandError(
                "FEEDER_NOT_FOUND",
                "Chưa tìm thấy ESP32-S3 trên WiFi LAN. Kiểm tra nguồn CB, WiFi 2.4 GHz hoặc nhập IP ở tab FEEDER.",
                status_code=503,
            )
        return endpoint

    def start_feeder(self, operator: str = "operator") -> dict[str, Any]:
        sorter = self._sorter_reader()
        with self._lock:
            self._last_sorter_state = dict(sorter)
        if not sorter.get("connected") or not sorter.get("is_running"):
            self._record_event(
                "WEB_START_BLOCKED",
                "Từ chối lệnh BẬT cấp thuốc vì Hệ thống Phân loại chưa ở trạng thái RUN.",
                level="WARNING",
                actor=operator,
            )
            raise FeederCommandError(
                "SORTER_NOT_RUNNING",
                "Không thể bật cơ cấu cấp thuốc: Hệ thống Phân loại đang DỪNG. Hãy bật AUTO Phân loại trước!",
                status_code=409,
            )

        ip, port = self._require_connected_endpoint()
        belt_speed = self._belt_speed_reader(sorter)
        robot_speed = self._robot_speed_reader(sorter)
        with self._lock:
            self._cached_belt_speed = belt_speed
            self._cached_robot_speed = robot_speed
            auto_sync = self._config.auto_sync_speed
            cur_tel = dict(self._telemetry) if self._telemetry else None
        if auto_sync and cur_tel is not None and belt_speed is not None and robot_speed is not None:
            self._sync_speed_profile_if_needed(
                ip,
                port,
                belt_speed,
                robot_speed,
                cur_tel,
                actor=operator,
                raise_on_error=False,
            )

        try:
            code, raw = self._http_call(
                "POST",
                "/api/command",
                ip=ip,
                port=port,
                json_body={"action": "START", "sorterRunning": True},
            )
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể gửi lệnh BẬT tới ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc

        if code == 409:
            msg = str(raw.get("message") or "ESP32 từ chối lệnh START theo khóa liên động.")
            raise FeederCommandError(str(raw.get("code") or "START_BLOCKED"), msg, status_code=409)
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        norm = _normalize_esp_telemetry(raw)
        with self._lock:
            self._telemetry = norm
            self._last_success_mono = self._clock()
            self._last_success_utc = _utc_iso()
            self._was_connected = True
            self._last_error = None
        self._record_event("FEEDER_START", "Đã phát lệnh BẬT cơ cấu cấp thuốc từ Web SCADA.", actor=operator)
        return self.get_status()

    def stop_feeder(self, operator: str = "operator", reason: str = "WEB SCADA") -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        sorter = self._sorter_reader()
        try:
            code, raw = self._http_call(
                "POST",
                "/api/command",
                ip=ip,
                port=port,
                json_body={
                    "action": "STOP",
                    "sorterRunning": bool(sorter.get("connected") and sorter.get("is_running")),
                    "reason": reason,
                },
            )
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể gửi lệnh DỪNG tới ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        norm = _normalize_esp_telemetry(raw)
        with self._lock:
            self._telemetry = norm
            self._last_success_mono = self._clock()
            self._last_success_utc = _utc_iso()
            self._was_connected = True
            self._last_error = None
        mode_note = "dừng hết chu kỳ" if norm.get("stop_after_full_cycle") else "dừng ngay lập tức"
        self._record_event("FEEDER_STOP", f"Đã phát lệnh DỪNG cơ cấu cấp thuốc ({mode_note}).", actor=operator)
        return self.get_status()

    def reset_counters(self, operator: str = "operator") -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        try:
            code, raw = self._http_call(
                "POST",
                "/api/command",
                ip=ip,
                port=port,
                json_body={"action": "RESET_COUNTERS"},
            )
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể gửi lệnh Reset bộ đếm tới ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        norm = _normalize_esp_telemetry(raw)
        with self._lock:
            self._telemetry = norm
            self._last_success_mono = self._clock()
            self._last_success_utc = _utc_iso()
        self._record_event("FEEDER_RESET_COUNTERS", "Đã đặt lại bộ đếm chu kỳ và xung về 0.", actor=operator)
        return self.get_status()

    def set_stop_mode(self, stop_after_full_cycle: bool, operator: str = "operator") -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        try:
            code, raw = self._http_call(
                "POST",
                "/api/command",
                ip=ip,
                port=port,
                json_body={"action": "SET_STOP_MODE", "stopAfterFullCycle": bool(stop_after_full_cycle)},
            )
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể đổi chế độ dừng trên ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        norm = _normalize_esp_telemetry(raw)
        with self._lock:
            self._telemetry = norm
            self._last_success_mono = self._clock()
            self._last_success_utc = _utc_iso()
        label = "Dừng hết chu kỳ" if stop_after_full_cycle else "Dừng ngay lập tức"
        self._record_event("FEEDER_STOP_MODE", f"Đổi chế độ dừng -> {label}.", actor=operator)
        return self.get_status()

    def update_config(self, cfg_payload: dict[str, Any], operator: str = "operator") -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        esp_body = {
            "pulsesPerStroke": int(cfg_payload["pulses_per_stroke"]),
            "stepPeriodUs": int(cfg_payload["step_period_us"]),
            "turnPauseMs": int(cfg_payload["turn_pause_ms"]),
            "cycleGapMs": int(cfg_payload["cycle_gap_ms"]),
            "stopAfterFullCycle": bool(cfg_payload["stop_after_full_cycle"]),
        }
        if "heartbeat_timeout_ms" in cfg_payload and cfg_payload["heartbeat_timeout_ms"] is not None:
            esp_body["heartbeatTimeoutMs"] = int(cfg_payload["heartbeat_timeout_ms"])

        try:
            code, raw = self._http_call("POST", "/api/config", ip=ip, port=port, json_body=esp_body)
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể lưu cấu hình xuống ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        norm = _normalize_esp_telemetry(raw)
        with self._lock:
            self._telemetry = norm
            self._last_success_mono = self._clock()
            self._last_success_utc = _utc_iso()
        self._record_event(
            "FEEDER_CONFIG",
            (
                f"Cập nhật thông số: {esp_body['pulsesPerStroke']} xung/lượt, "
                f"period={esp_body['stepPeriodUs']} µs, gap={esp_body['cycleGapMs']} ms."
            ),
            actor=operator,
        )
        return self.get_status()

    def update_connection(
        self,
        *,
        manual_ip: str = "",
        auto_discover: bool = True,
        port: int = DEFAULT_HTTP_PORT,
        operator: str = "operator",
    ) -> dict[str, Any]:
        cleaned_ip = manual_ip.strip()
        if cleaned_ip and not _is_valid_ipv4(cleaned_ip):
            raise FeederCommandError("INVALID_IP", "Địa chỉ IPv4 không hợp lệ.", status_code=422)
        if not 1 <= int(port) <= 65535:
            raise FeederCommandError("INVALID_PORT", "Cổng HTTP phải từ 1..65535.", status_code=422)

        with self._lock:
            self._config.manual_ip = cleaned_ip
            self._config.auto_discover = bool(auto_discover)
            self._config.port = int(port)
            if not auto_discover and cleaned_ip:
                self._config.last_discovered_ip = ""
            self._save_config()
            self._last_discovery_mono = -999.0

        self._record_event(
            "FEEDER_CONN_CONFIG",
            f"Cập nhật kết nối: auto_discover={auto_discover}, manual_ip={cleaned_ip or '—'}, port={port}.",
            actor=operator,
        )
        self._poll_once()
        return self.get_status()

    def update_wifi(
        self,
        *,
        ssid1: str,
        pass1: str,
        ssid2: str,
        pass2: str,
        reconnect: bool = True,
        operator: str = "operator",
    ) -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        try:
            code, _ = self._http_call(
                "POST",
                "/api/wifi",
                ip=ip,
                port=port,
                json_body={
                    "ssid1": ssid1.strip(),
                    "pass1": pass1,
                    "ssid2": ssid2.strip(),
                    "pass2": pass2,
                    "reconnect": bool(reconnect),
                },
                timeout=1.5,
            )
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể gửi cấu hình WiFi tới ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        self._record_event(
            "FEEDER_WIFI_UPDATED",
            f"Đã lưu cấu hình 2 mạng WiFi lên ESP32 (Slot1='{ssid1.strip() or '—'}', Slot2='{ssid2.strip() or '—'}').",
            actor=operator,
        )
        return self.get_status()

    def _sync_speed_profile_if_needed(
        self,
        ip: str,
        port: int,
        belt_speed: float | None,
        robot_speed: float | None,
        telemetry: dict[str, Any],
        *,
        actor: str = "AUTO_SYNC",
        force: bool = False,
        raise_on_error: bool = False,
    ) -> bool:
        pulses_cur = int(telemetry.get("pulses_per_stroke") or DEFAULT_PULSES_PER_STROKE)
        turn_cur = int(telemetry.get("turn_pause_ms") or 0)
        with self._lock:
            self._last_auto_sync_attempt_mono = self._clock()
            profile = resolve_speed_profile(
                belt_speed,
                robot_speed,
                self._config.speed_profiles,
                pulses_per_stroke=pulses_cur,
                turn_pause_ms=turn_cur,
            )
        if profile is None:
            return False
        target_period = int(profile["step_period_us"])
        target_gap = int(profile["cycle_gap_ms"])
        cur_period = int(telemetry.get("step_period_us") or 0)
        cur_gap = int(telemetry.get("cycle_gap_ms") or -1)
        if not force and cur_period == target_period and cur_gap == target_gap:
            with self._lock:
                self._last_synced_combo = profile["combo"]
            return False

        esp_body = {
            "pulsesPerStroke": pulses_cur,
            "stepPeriodUs": target_period,
            "turnPauseMs": turn_cur,
            "cycleGapMs": target_gap,
            "stopAfterFullCycle": bool(telemetry.get("stop_after_full_cycle", True)),
            "heartbeatTimeoutMs": int(telemetry.get("heartbeat_timeout_ms") or 5000),
        }
        try:
            code, raw = self._http_call("POST", "/api/config", ip=ip, port=port, json_body=esp_body)
            if code != 200:
                raise RuntimeError(f"HTTP {code}")
            norm = _normalize_esp_telemetry(raw)
        except Exception as exc:
            if raise_on_error:
                raise FeederCommandError(
                    "ESP32_UNREACHABLE",
                    f"Không thể đồng bộ tốc độ cấp thuốc xuống ESP32 ({ip}:{port}): {exc}",
                    status_code=503,
                ) from exc
            self._record_event(
                "FEEDER_AUTO_SYNC_FAILED",
                f"Chưa đồng bộ được tốc độ cấp {profile['combo']} xuống ESP32 ({exc}).",
                level="WARNING",
                actor=actor,
            )
            return False

        with self._lock:
            self._telemetry = norm
            self._last_success_mono = self._clock()
            self._last_success_utc = _utc_iso()
            self._last_synced_combo = profile["combo"]
            self._last_sync_utc = _utc_iso()
        cyc_s = (2.0 * pulses_cur * target_period) / 1_000_000.0 + (turn_cur + target_gap) / 1000.0
        self._record_event(
            "FEEDER_AUTO_SYNC_SPEED",
            (
                f"Tự đồng bộ motor cấp theo {profile['combo']}: "
                f"period={target_period} µs ({int(round(1_000_000 / target_period))} p/s), "
                f"gap={target_gap} ms ({cyc_s:.2f} s/vỉ)."
            ),
            actor=actor,
        )
        return True

    def notify_plc_speed_changed(
        self,
        belt_speed_mm_min: float | None,
        robot_speed_mm_min: float | None,
        operator: str = "WEB_SCADA",
    ) -> bool:
        """Best-effort sync when operator changes PLC belt/robot speed while STOP."""
        with self._lock:
            if belt_speed_mm_min is not None and math.isfinite(float(belt_speed_mm_min)) and float(belt_speed_mm_min) > 0:
                self._cached_belt_speed = float(belt_speed_mm_min)
            if robot_speed_mm_min is not None and math.isfinite(float(robot_speed_mm_min)) and float(robot_speed_mm_min) > 0:
                self._cached_robot_speed = float(robot_speed_mm_min)
            self._last_belt_speed_mono = self._clock()
            auto_sync = self._config.auto_sync_speed
            endpoint = self._target_endpoint()
            fresh = self._is_fresh_locked(self._clock())
            tel = dict(self._telemetry) if fresh and self._telemetry else None
            belt_cur = self._cached_belt_speed
            robot_cur = self._cached_robot_speed
        if not (auto_sync and endpoint and tel and tel.get("state") in ("IDLE", "STOP")):
            return False
        return self._sync_speed_profile_if_needed(
            endpoint[0],
            endpoint[1],
            belt_cur,
            robot_cur,
            tel,
            actor=operator,
            raise_on_error=False,
        )

    def set_auto_sync_speed(self, enabled: bool, operator: str = "operator") -> dict[str, Any]:
        with self._lock:
            self._config.auto_sync_speed = bool(enabled)
            self._save_config()
            endpoint = self._target_endpoint()
            fresh = self._is_fresh_locked(self._clock())
            tel = dict(self._telemetry) if fresh and self._telemetry else None
            belt_cur = self._cached_belt_speed
            robot_cur = self._cached_robot_speed
        label = "BẬT" if enabled else "TẮT"
        self._record_event(
            "FEEDER_AUTO_SYNC_MODE",
            f"Đã {label} chế độ tự đồng bộ tốc độ cấp thuốc theo (Băng tải D58 × Robot D320).",
            actor=operator,
        )
        if enabled and endpoint and tel and tel.get("state") in ("IDLE", "STOP"):
            self._sync_speed_profile_if_needed(
                endpoint[0],
                endpoint[1],
                belt_cur,
                robot_cur,
                tel,
                actor=operator,
                raise_on_error=False,
            )
        return self.get_status()

    def update_speed_profiles(
        self,
        profiles_payload: dict[str, dict[str, int]] | None = None,
        *,
        reset_defaults: bool = False,
        operator: str = "operator",
    ) -> dict[str, Any]:
        with self._lock:
            updated = default_speed_profiles_copy() if reset_defaults else {
                k: dict(v) for k, v in self._config.speed_profiles.items()
            }
        if not reset_defaults and profiles_payload:
            for combo_key, raw_entry in profiles_payload.items():
                if not isinstance(raw_entry, dict):
                    raise FeederCommandError("INVALID_PROFILE", f"Thông số không hợp lệ cho tổ hợp {combo_key}.", status_code=422)
                try:
                    period = int(raw_entry["step_period_us"])
                    gap = int(raw_entry["cycle_gap_ms"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise FeederCommandError("INVALID_PROFILE", f"Thiếu step_period_us hoặc cycle_gap_ms cho {combo_key}.", status_code=422) from exc
                if not (200 <= period <= 10000 and 0 <= gap <= 10000):
                    raise FeederCommandError(
                        "INVALID_PROFILE",
                        f"Thông số {combo_key} ngoài phạm vi cho phép (period 200..10000 µs, gap 0..10000 ms).",
                        status_code=422,
                    )
                updated[str(combo_key)] = {"step_period_us": period, "cycle_gap_ms": gap}

        with self._lock:
            self._config.speed_profiles = updated
            self._save_config()
            auto_sync = self._config.auto_sync_speed
            endpoint = self._target_endpoint()
            fresh = self._is_fresh_locked(self._clock())
            tel = dict(self._telemetry) if fresh and self._telemetry else None
            belt_cur = self._cached_belt_speed
            robot_cur = self._cached_robot_speed

        msg = (
            "Đã khôi phục bảng tốc độ cấp mặc định theo từng cặp (D58 × D320)."
            if reset_defaults
            else "Đã lưu bảng tốc độ motor đẩy theo từng cặp (Băng tải D58 × Robot D320)."
        )
        self._record_event("FEEDER_SPEED_PROFILES_SAVED", msg, actor=operator)
        if auto_sync and endpoint and tel and tel.get("state") in ("IDLE", "STOP"):
            self._sync_speed_profile_if_needed(
                endpoint[0],
                endpoint[1],
                belt_cur,
                robot_cur,
                tel,
                actor=operator,
                raise_on_error=False,
            )
        return self.get_status()

    def apply_active_speed_profile(self, operator: str = "operator") -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        sorter = self._sorter_reader()
        belt_speed = self._belt_speed_reader(sorter)
        robot_speed = self._robot_speed_reader(sorter)
        with self._lock:
            self._last_sorter_state = dict(sorter)
            self._cached_belt_speed = belt_speed
            self._cached_robot_speed = robot_speed
            tel = dict(self._telemetry) if self._telemetry else None
        if tel is None:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                "Chưa có dữ liệu live từ ESP32-S3 để áp dụng tốc độ cấp.",
                status_code=503,
            )
        if tel.get("state") == "RUN":
            raise FeederCommandError(
                "FEEDER_RUNNING",
                "Cơ cấu cấp thuốc đang chạy (RUN). Hãy dừng cấp thuốc trước khi đổi profile tốc độ.",
                status_code=409,
            )
        if belt_speed is None or robot_speed is None:
            raise FeederCommandError(
                "PLC_SPEED_UNKNOWN",
                "Chưa đọc đủ tốc độ Băng tải (D58) và tốc độ Robot XYZ (D320) từ PLC.",
                status_code=409,
            )
        self._sync_speed_profile_if_needed(
            ip,
            port,
            belt_speed,
            robot_speed,
            tel,
            actor=operator,
            force=True,
            raise_on_error=True,
        )
        return self.get_status()

    def reboot_feeder(self, operator: str = "operator") -> dict[str, Any]:
        ip, port = self._require_connected_endpoint()
        try:
            code, _ = self._http_call(
                "POST",
                "/api/command",
                ip=ip,
                port=port,
                json_body={"action": "REBOOT"},
                timeout=1.0,
            )
        except Exception as exc:
            raise FeederCommandError(
                "ESP32_UNREACHABLE",
                f"Không thể gửi lệnh khởi động lại ESP32 ({ip}:{port}): {exc}",
                status_code=503,
            ) from exc
        if code != 200:
            raise FeederCommandError("ESP32_ERROR", f"ESP32 trả về lỗi HTTP {code}", status_code=502)

        with self._lock:
            self._telemetry = None
            self._was_connected = False
            self._last_success_mono = None
        self._record_event("FEEDER_REBOOT", "Đã gửi lệnh khởi động lại ESP32-S3.", level="WARNING", actor=operator)
        return self.get_status()


_FEEDER_SINGLETON_LOCK = threading.Lock()
_FEEDER_SERVICE: FeederService | None = None


def get_feeder_service() -> FeederService:
    global _FEEDER_SERVICE
    with _FEEDER_SINGLETON_LOCK:
        if _FEEDER_SERVICE is None:
            _FEEDER_SERVICE = FeederService()
        return _FEEDER_SERVICE
