"""
BLISTER AI SYSTEM — FULLY AUTONOMOUS INDUSTRIAL FLY-PICK DAEMON (PLC/HMI DRIVEN)
================================================================================
Kiến trúc tự động hóa công nghiệp độc lập hoàn toàn:
  - KHÔNG CẦN GÕ LỆNH TERMINAL THỦ CÔNG MỖI LẦN CHẠY.
  - Vận hành 100% bằng Nút nhấn vật lý tủ điện (X00 ON / X01 OFF trên QX42P)
    hoặc Nút cảm ứng trên màn hình HMI.
  - Tự động nhận diện tốc độ băng tải từ thanh ghi HMI/PLC (D58).
    Người vận hành có thể tùy chỉnh tốc độ trực tiếp trên HMI (500, 1000, 1500, 2000, 2500 mm/min).
  - Tích hợp Kiến trúc 2 Hàng đợi Song song (Dual-Queue): Vỉ Đạt trôi thẳng, Vỉ Lỗi gắp vào Box 1/2/3.
  - Tích hợp Bộ Tự Học Thích Ứng Trực Tuyến (Online Adaptive Tuning) triệt tiêu sai số đón đầu.
  - Tích hợp Cầu nối Web SCADA thời gian thực: Tự động cập nhật RUN / STOP theo nút nhấn vật lý.
"""
import sys
import os
import csv
import math
import time
import json
import socket
import argparse
import subprocess
from pathlib import Path
from datetime import datetime, timezone

try:
    import msvcrt
except ImportError:
    msvcrt = None

# Tự động chuyển sang môi trường ảo venv nếu đang chạy bằng python hệ thống
_VENV_PYTHON = Path(__file__).resolve().parents[1] / "venv" / "Scripts" / "python.exe"
if _VENV_PYTHON.exists() and Path(sys.executable).resolve() != _VENV_PYTHON.resolve():
    try:
        import pydantic
        import psycopg2
    except ImportError:
        sys.exit(subprocess.call([str(_VENV_PYTHON)] + sys.argv))

# Nạp cầu nối truyền thông Web SCADA
try:
    from scripts.scada_bridge import FlyPickSCADABridge
except ImportError:
    try:
        from scada_bridge import FlyPickSCADABridge
    except ImportError:
        FlyPickSCADABridge = None

# Fix Windows console UTF-8 output
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

PLC_IP = "192.168.0.10"
PLC_PORT = 5040

# Kênh nhận Vision siêu tốc qua UDP nội bộ (127.0.0.1) bỏ qua độ trễ I/O ổ cứng (tự fallback active_status.json)
VISION_FAST_UDP_HOST = "127.0.0.1"
VISION_FAST_UDP_PORT = 50560
VISION_FAST_UDP_STALE_S = 0.45

# Cửa sổ canh phóng sub-ms khi chạy trên PLC LEGACY_1B (rút ngắn sai số lượng tử hóa từ ~16-29ms xuống ~1-2ms)
PRECISE_FIRE_WINDOW_S = 0.018
PRECISE_FIRE_LEAD_MARGIN_S = 0.001

# Bắt tay tự động Nhóm 1 / 1B qua thanh ghi D275:
# - D275 == 1208 (Nhóm 1): Pre-Position Y (STATE 15) + PLC-Side E_Fire (~1-2 ms scan)
# - D275 == 1209 (Nhóm 1B): Thêm Bay thẳng từ Box về đúng Y vỉ kế tiếp (STATE 50->55, M523/D276)
# - Khác 1208/1209 (Pr_12_03MAIN_XXX.gxw cũ): tự chạy LEGACY_1B an toàn 100%
PLC_NHOM1_FEATURE_REG = 275
PLC_NHOM1_FEATURE_MAGIC = 1208
PLC_NHOM1B_FEATURE_MAGIC = 1209
PLC_DIRECT_RETURN_Y_ACK_REG = 276  # Thanh ghi PLC xác nhận STATE 50->55 đã bay thẳng tới D232 (1=Direct-Y, 0=Tâm giữa)
PLC_PREY_Y_REG = 232               # 32-bit Target_Y (0.1 um) cho STATE 15 hoặc Direct Return STATE 50->55
PLC_EFIRE_ENC_REG = 234            # 32-bit Target E_Fire (counts D400) cho PLC tự so sánh mỗi ~1-2 ms
PLC_PREY_TRIGGER_M = 520           # Xung kích STATE 15 (chỉ dịch trước Trục Y, Z giữ trên cao 0.0 mm)
PLC_PREY_DONE_M = 521              # Cờ PLC báo đã đặt trước Trục Y xong
PLC_EFIRE_ARM_M = 522              # Cờ nạp sẵn E_Fire để PLC tự phóng ở tốc độ scan phần cứng
PLC_DIRECT_RETURN_Y_M = 523        # Cờ yêu cầu STATE 50->55 bay thẳng từ Box tới đúng tọa độ Y=D232 của vỉ kế tiếp
PRE_Y_MIN_DISTANCE_MM = 60.0       # Trần ngưỡng khoảng cách trước E_Fire cho STATE 15 (thực tế tính động ~12-21mm theo tốc độ & dY)
PLC_EFIRE_PICK_WAIT_LEAD_S = 0.256 # Chuẩn vật lý hạ Z thuần STATE 25 (đo trên 18 vỉ Chặng 2: 0.258s @2000, 0.255s @3000, std 5-6ms)
PLC_EFIRE_TRIGGER_OFFSET_S = 0.036 # Khoản trễ MC UDP được triệt tiêu khi PLC tự phóng ở nhánh dự phòng HOME / Non-Pre-Y

# Calibration: QD75MH4 Axis #4 Md.101 (U8\G1150 -> D400, Pr.1=mm) xuất đơn vị 0.1 um/count => đúng 10,000.0 counts/mm
# (Khớp cơ khí HG-KR13 18-bit 262,144 pulses/vòng + hộp giảm tốc 1:20 + puly 260 mm = 13 mm/vòng motor; kiểm chứng thực tế 1,672 mẫu D400)
PULSES_PER_MM = 10000.0

# Virtual Camera Crossing Trigger Line
TRIGGER_LINE_V = 480.0
HYSTERESIS_V = 20.0
SCALE_V_TO_X_MM = 0.0827  # mm per pixel dọc băng tải (đo thực tế 3 tốc độ: 0.0822 @ 1000, 0.0833 @ 2000, 0.0827 @ 3000 mm/min)
MAX_V_OVERSHOOT_COMP_MM = 35.0  # Giới hạn an toàn bù lố vạch (tránh bị cắt ngưỡng khi CPU giật)
MAX_LATE_FIRE_MM = 3.0  # Siết ngưỡng trễ tối đa so với điểm phóng (mm); vượt ngưỡng sẽ bỏ qua an toàn thay vì phóng trễ ở 3000 mm/min
PRE_FIRE_LOCK_MM = 40.0  # Khóa ưu tiên quét nhanh ~100 Hz (tạm dừng đọc chậm D58/D320/SCADA) khi vỉ đầu hàng đợi còn cách điểm phóng <= 40 mm
VISION_BASELINE_INF_MS = 115.0  # Độ trễ suy luận chuẩn fallback nếu thiếu capture_wall_ns
VISION_BASELINE_TOTAL_LAG_MS = 145.0  # Độ trễ tổng chuẩn (từ lúc chụp Basler đến khi Daemon đọc Encoder)

# Base Pick Distance from Camera Line to Point 5 (quy đổi đẳng trị 10,000 counts/mm từ 154 vỉ thật sau ANDD>: D_enc = 383.0 mm -> Delta ~ 0.0 mm)
NOMINAL_DISTANCE_MM = 383.0

# Tọa độ cơ khí Trục X chuẩn tại Điểm Gắp Point 5 (Gửi xuống D210 -> U8\G2046 cho MAIN2026_SNAPPICK.csv)
PICK_X_MM = 130.0

# Base Nominal Y Center on Belt (Đo trực tiếp trên GX Works2 Axis #2 Point 5 = 78445.6 um cho cặp 2 đầu hút)
NOMINAL_Y_MM = 78.4456
REF_U_PX = 648.0
SCALE_U_TO_Y_MM = 0.0772  # mm per pixel across belt
Y_SIGN = -1.0             # -1.0 = đảo chiều khớp chiều dương servo Axis #2 ngoài máy (lệch phải->bù phải, lệch trái->bù trái)
Y_BIAS_MM = 0.0           # Tinh chỉnh dịch gốc bổ sung (mm) nếu cần
Y_MIN_SAFE_MM = 55.0      # Giới hạn mềm an toàn dưới trục Y (mm)
Y_MAX_SAFE_MM = 105.0     # Giới hạn mềm an toàn trên trục Y (mm)

# Total Conveyor Length to Exit (for Pass-through completion)
TOTAL_CONVEYOR_LENGTH_MM = 510.0

# Idle Auto-Home timeout in seconds
IDLE_HOME_TIMEOUT_S = 10.0

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_CANONICAL_RUNTIME_DIR = _PROJECT_ROOT / ".runtime" / "canonical_runtime"
STATUS_JSON_PATH = _CANONICAL_RUNTIME_DIR / "active_status.json"
CALIBRATION_PATH = _CANONICAL_RUNTIME_DIR / "flypick_calibration.json"
PICK_TELEMETRY_CSV_PATH = _CANONICAL_RUNTIME_DIR / "flypick_telemetry.csv"
PICK_TELEMETRY_CSV_FIELDS = (
    "timestamp_utc",
    "track_id",
    "belt_speed_mm_min",
    "robot_speed_mm_min",
    "launch_from",
    "u_px",
    "v_px",
    "interp_mode",
    "lag_src",
    "lag_ms",
    "delta_y_mm",
    "base_lead_s",
    "y_comp_s",
    "touchdown_time_s",
    "pos_error_mm",
)

# Bảng tham số Lead Time CỐ ĐỊNH theo từng cặp tốc độ (Băng tải D58 x Robot XYZ D320) ở thang chuẩn 10,000 counts/mm (D_eff = 383.0 mm)
# Đã căn tâm Delta = 0.00 mm theo 131 vỉ thực đo ngày 2026-12-07 sau PLC 1B (Pr_12_03MAIN_XXX.gxw) & Bù Y trục chủ đạo Axis #1 (2000 mm/s^2)
AUTO_ADAPTIVE_ENABLED = False     # False = Khóa cố định từng tốc độ, KHÔNG tự chỉnh Lead Time giữa các vỉ
HOME_DEFAULT_LEAD_S = 0.945       # Mặc định 2000 mm/min (Robot 20000) từ HOME (căn tâm Delta=0.00 mm)
PICK_WAIT_DEFAULT_LEAD_S = 0.320  # Mặc định 2000 mm/min (Robot 20000) từ PICK_WAIT (căn tâm Delta=0.00 mm)
DEFAULT_SPEED_LEAD_PROFILES = {
    "500": {"HOME": 0.960, "PICK_WAIT": 0.318, "PRE_Y": 0.256},
    "1000": {"HOME": 0.959, "PICK_WAIT": 0.317, "PRE_Y": 0.256},
    "1500": {"HOME": 0.952, "PICK_WAIT": 0.319, "PRE_Y": 0.256},
    "2000": {"HOME": 0.945, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "2500": {"HOME": 0.963, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "3000": {"HOME": 0.981, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "4000": {"HOME": 0.980, "PICK_WAIT": 0.320, "PRE_Y": 0.296},
    "5000": {"HOME": 0.980, "PICK_WAIT": 0.320, "PRE_Y": 0.306},
}
DEFAULT_COMBO_LEAD_PROFILES = {
    "500_R10000": {"HOME": 1.325, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "1000_R10000": {"HOME": 1.323, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "1500_R10000": {"HOME": 1.329, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "2000_R10000": {"HOME": 1.334, "PICK_WAIT": 0.321, "PRE_Y": 0.256},
    "2500_R10000": {"HOME": 1.334, "PICK_WAIT": 0.321, "PRE_Y": 0.256},
    "3000_R10000": {"HOME": 1.334, "PICK_WAIT": 0.321, "PRE_Y": 0.256},
    "4000_R10000": {"HOME": 1.334, "PICK_WAIT": 0.321, "PRE_Y": 0.296},
    "5000_R10000": {"HOME": 1.334, "PICK_WAIT": 0.321, "PRE_Y": 0.306},
    "500_R20000": {"HOME": 0.960, "PICK_WAIT": 0.318, "PRE_Y": 0.256},
    "1000_R20000": {"HOME": 0.959, "PICK_WAIT": 0.317, "PRE_Y": 0.256},
    "1500_R20000": {"HOME": 0.952, "PICK_WAIT": 0.319, "PRE_Y": 0.256},
    "2000_R20000": {"HOME": 0.945, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "2500_R20000": {"HOME": 0.963, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "3000_R20000": {"HOME": 0.981, "PICK_WAIT": 0.320, "PRE_Y": 0.256},
    "4000_R20000": {"HOME": 0.980, "PICK_WAIT": 0.320, "PRE_Y": 0.296},
    "5000_R20000": {"HOME": 0.980, "PICK_WAIT": 0.320, "PRE_Y": 0.306},
    "500_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.256},
    "1000_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.256},
    "1500_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.256},
    "2000_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.256},
    "2500_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.256},
    "3000_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.256},
    "4000_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.296},
    "5000_R27000": {"HOME": 0.920, "PICK_WAIT": 0.310, "PRE_Y": 0.306},
}
Y_AXIS_SPEED_MM_S = 20000.0 / 60.0
Y_AXIS_SPEED_LIMIT_MM_MIN = 60000.0  # Speed limit trục chủ đạo Axis #1 trong nội suy 0Ah:ABS line 2 trên QD75MH4 (60000 mm/min = 1000 mm/s)
Y_AXIS_ACCEL_DECEL_S = 0.500         # Đồng bộ Parameter Axis #1 trên GX Works2 (Acc/Dec = 500 ms tới Speed limit -> a = 2000 mm/s^2)
Y_AXIS_COMP_DEADBAND_MM = 0.5        # Vùng chết bù Y (mm) — khớp 125 vỉ thực đo 2026-12-07 (hạ residual_std 14.76 -> 9.92 ms)
Y_AXIS_COMP_MAX_S = 0.140            # Giới hạn trần bù Y an toàn (s)
Y_AXIS_ZERO_MOVE_THRESHOLD_MM = 0.30 # Khi |delta_y| <= 0.30 mm, trục Y nằm sẵn trong vùng in-position -> nhanh hơn ~15 ms
Y_AXIS_ZERO_MOVE_BONUS_S = 0.015     # Giảm nhẹ lead time 15 ms khi |delta_y| <= 0.30 mm (hạ p05..p95 từ 47.4 -> 29.2 ms)
Y_AXIS_ACCEL_MM_S2 = (Y_AXIS_SPEED_LIMIT_MM_MIN / 60.0) / Y_AXIS_ACCEL_DECEL_S  # 2000.0 mm/s^2
Y_AXIS_TRI_MAX_MM = (Y_AXIS_SPEED_MM_S * Y_AXIS_SPEED_MM_S) / Y_AXIS_ACCEL_MM_S2  # 55.56 mm @ 20000 mm/min
DEFAULT_LEAD_TIMES = {
    "HOME": HOME_DEFAULT_LEAD_S,
    "BOX1": 0.938,
    "BOX2": 0.882,
    "BOX3": 0.890,
    "PICK_WAIT": PICK_WAIT_DEFAULT_LEAD_S,
}
ADAPTIVE_LEAD_TIMES = dict(DEFAULT_LEAD_TIMES)
LEAD_TIME_MIN_S = 0.50            # Mở sàn dưới cho phép AI tự hội tụ về thời gian bay thật
LEAD_TIME_MAX_S = 2.80            # Mở trần trên an toàn khi chạy chậm Robot (10,000 mm/min, 500ms Acc/Dec)
STATE40_WATCHDOG_S = 2.80         # Bảo toàn không ngắt van hút giữa đường khi hạ Command speed Robot
STATE55_WATCHDOG_S = 4.00         # Đủ biên an toàn khi Robot quay về ở tốc độ thấp
ADAPTIVE_GAIN = 0.80              # Hệ số học nhanh và chính xác hơn (80% sai số mỗi nhịp)
PERFECT_SYNC_TOLERANCE_MM = 0.35  # Siết ngưỡng đồng tốc xuống 0.35mm để AI sửa triệt để cả lỗi 1mm


def load_calibration():
    cal = {
        "schema_version": "flypick-cal/v1",
        "distance_offset_mm": 0.0,
        "y_bias_mm": 0.0,
        "home_lead_s": HOME_DEFAULT_LEAD_S,
        "waitpick_lead_s": PICK_WAIT_DEFAULT_LEAD_S,
        "y_axis_speed_mm_min": 20000.0,
        "y_axis_speed_limit_mm_min": Y_AXIS_SPEED_LIMIT_MM_MIN,
        "y_axis_accel_decel_s": Y_AXIS_ACCEL_DECEL_S,
        "y_axis_comp_deadband_mm": Y_AXIS_COMP_DEADBAND_MM,
        "y_axis_comp_max_s": Y_AXIS_COMP_MAX_S,
        "y_axis_zero_move_bonus_s": Y_AXIS_ZERO_MOVE_BONUS_S,
        "plc_efire_pick_wait_lead_s": PLC_EFIRE_PICK_WAIT_LEAD_S,
        "plc_efire_trigger_offset_s": PLC_EFIRE_TRIGGER_OFFSET_S,
        "learned_lead_times_by_speed": {
            spd: dict(vals) for spd, vals in DEFAULT_SPEED_LEAD_PROFILES.items()
        },
        "learned_lead_times_by_combo": {
            combo: dict(vals) for combo, vals in DEFAULT_COMBO_LEAD_PROFILES.items()
        },
    }
    if CALIBRATION_PATH.exists():
        try:
            loaded = json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cal["distance_offset_mm"] = float(loaded.get("distance_offset_mm", 0.0))
                cal["y_bias_mm"] = float(loaded.get("y_bias_mm", 0.0))
                hm = float(loaded.get("home_lead_s", HOME_DEFAULT_LEAD_S))
                cal["home_lead_s"] = round(max(0.30, min(LEAD_TIME_MAX_S, hm)), 3)
                wp = float(loaded.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S))
                cal["waitpick_lead_s"] = round(max(0.10, min(1.50, wp)), 3)
                val_spd = loaded.get("y_axis_speed_mm_min")
                if isinstance(val_spd, (int, float)) and not isinstance(val_spd, bool) and val_spd >= 1000.0:
                    cal["y_axis_speed_mm_min"] = float(val_spd)
                val_spd_lim = loaded.get("y_axis_speed_limit_mm_min")
                if isinstance(val_spd_lim, (int, float)) and not isinstance(val_spd_lim, bool) and val_spd_lim >= 1000.0:
                    cal["y_axis_speed_limit_mm_min"] = float(val_spd_lim)
                val_acc = loaded.get("y_axis_accel_decel_s")
                if isinstance(val_acc, (int, float)) and not isinstance(val_acc, bool) and 0.02 <= val_acc <= 2.0:
                    cal["y_axis_accel_decel_s"] = float(val_acc)
                val_dead = loaded.get("y_axis_comp_deadband_mm")
                if isinstance(val_dead, (int, float)) and not isinstance(val_dead, bool) and 0.0 <= val_dead <= 25.0:
                    cal["y_axis_comp_deadband_mm"] = float(val_dead)
                val_max_s = loaded.get("y_axis_comp_max_s")
                if isinstance(val_max_s, (int, float)) and not isinstance(val_max_s, bool) and 0.0 <= val_max_s <= 1.0:
                    cal["y_axis_comp_max_s"] = float(val_max_s)
                val_zbonus = loaded.get("y_axis_zero_move_bonus_s")
                if isinstance(val_zbonus, (int, float)) and not isinstance(val_zbonus, bool) and 0.0 <= val_zbonus <= 0.10:
                    cal["y_axis_zero_move_bonus_s"] = float(val_zbonus)
                val_efire_pw = loaded.get("plc_efire_pick_wait_lead_s")
                has_explicit_top_efire = (
                    isinstance(val_efire_pw, (int, float))
                    and not isinstance(val_efire_pw, bool)
                    and 0.10 <= val_efire_pw <= 1.20
                )
                if has_explicit_top_efire:
                    cal["plc_efire_pick_wait_lead_s"] = round(float(val_efire_pw), 3)
                val_efire_off = loaded.get("plc_efire_trigger_offset_s")
                if isinstance(val_efire_off, (int, float)) and not isinstance(val_efire_off, bool) and 0.0 <= val_efire_off <= 0.20:
                    cal["plc_efire_trigger_offset_s"] = round(float(val_efire_off), 3)
                if isinstance(loaded.get("learned_lead_times_by_speed"), dict):
                    merged = dict(loaded["learned_lead_times_by_speed"])
                    for spd, vals in DEFAULT_SPEED_LEAD_PROFILES.items():
                        entry = merged.get(spd)
                        if not isinstance(entry, dict):
                            merged[spd] = dict(vals)
                        else:
                            for k, v in vals.items():
                                if k not in entry:
                                    entry[k] = v
                    cal["learned_lead_times_by_speed"] = merged
                elif has_explicit_top_efire:
                    for vals in cal["learned_lead_times_by_speed"].values():
                        vals["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                if isinstance(loaded.get("learned_lead_times_by_combo"), dict):
                    merged_combo = dict(loaded["learned_lead_times_by_combo"])
                    for combo, vals in DEFAULT_COMBO_LEAD_PROFILES.items():
                        entry = merged_combo.get(combo)
                        if not isinstance(entry, dict):
                            merged_combo[combo] = dict(vals)
                        else:
                            for k, v in vals.items():
                                if k not in entry:
                                    entry[k] = v
                    cal["learned_lead_times_by_combo"] = merged_combo
                elif has_explicit_top_efire:
                    for vals in cal["learned_lead_times_by_combo"].values():
                        vals["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
        except Exception:
            pass
    return cal


def save_calibration(cal):
    try:
        CALIBRATION_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CALIBRATION_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(cal, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CALIBRATION_PATH)
    except Exception:
        pass


_MC_UDP_SOCK = None


def _close_mc_socket():
    global _MC_UDP_SOCK
    if _MC_UDP_SOCK is not None:
        try:
            _MC_UDP_SOCK.close()
        except OSError:
            pass
        _MC_UDP_SOCK = None


def _get_mc_socket():
    global _MC_UDP_SOCK
    if _MC_UDP_SOCK is None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2.0)
        _MC_UDP_SOCK = s
    return _MC_UDP_SOCK


def send_mc(body):
    frame = bytes.fromhex("50 00 00 ff ff 03 00") + len(body).to_bytes(2, "little") + body
    s = _get_mc_socket()
    try:
        s.sendto(frame, (PLC_IP, PLC_PORT))
        resp, _ = s.recvfrom(1024)
        end_code = int.from_bytes(resp[9:11], "little")
        if end_code != 0:
            raise RuntimeError(f"MC Error end_code=0x{end_code:04X}")
        return resp[11:]
    except Exception:
        _close_mc_socket()
        raise


def write_d_words(addr, words):
    count = len(words)
    payload = b"".join((w & 0xFFFF).to_bytes(2, "little") for w in words)
    body = bytes.fromhex("10 00 01 14 00 00") + addr.to_bytes(3, "little") + b"\xa8" + count.to_bytes(2, "little") + payload
    send_mc(body)


def write_d32(addr, value):
    val = int(value) & 0xFFFFFFFF
    write_d_words(addr, [val & 0xFFFF, (val >> 16) & 0xFFFF])


def write_m_bit(addr, value):
    body = bytes.fromhex("10 00 01 14 01 00") + addr.to_bytes(3, "little") + b"\x90\x01\x00" + bytes([0x10 if value else 0x00])
    send_mc(body)


def read_d_words(addr, count):
    body = bytes.fromhex("10 00 01 04 00 00") + addr.to_bytes(3, "little") + b"\xa8" + count.to_bytes(2, "little")
    raw = send_mc(body)
    return [int.from_bytes(raw[i*2:i*2+2], "little") for i in range(count)]


def read_d32(addr):
    words = read_d_words(addr, 2)
    val = (words[1] << 16) | words[0]
    if val >= 0x80000000:
        val -= 0x100000000
    return val


class VisionFastUDPReceiver:
    """Bộ nhận khung hình Vision siêu tốc qua UDP localhost (non-blocking, tự fallback active_status.json)."""

    def __init__(self, host=VISION_FAST_UDP_HOST, port=None, stale_s=VISION_FAST_UDP_STALE_S):
        raw_port = port if port is not None else os.environ.get("BLISTER_VISION_FAST_UDP_PORT", str(VISION_FAST_UDP_PORT))
        try:
            self.port = int(str(raw_port).strip())
        except (TypeError, ValueError):
            self.port = VISION_FAST_UDP_PORT
        self.host = host
        self.stale_s = float(stale_s)
        self._sock = None
        self._latest = None
        self._latest_mono = 0.0
        if 0 < self.port <= 65535:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((self.host, self.port))
                s.setblocking(False)
                self._sock = s
            except OSError:
                self._sock = None

    def poll_latest(self):
        if self._sock is None:
            return None
        latest_raw = None
        while True:
            try:
                data, _ = self._sock.recvfrom(65535)
                latest_raw = data
            except BlockingIOError:
                break
            except OSError:
                break
        if latest_raw is not None:
            try:
                msg = json.loads(latest_raw.decode("utf-8"))
                if isinstance(msg, dict) and msg.get("schema_version") == "vision-fast-udp/v1":
                    raw_confirmed = msg.get("confirmed_objects")
                    objs = [o for o in raw_confirmed if isinstance(o, dict)] if isinstance(raw_confirmed, list) else []
                    if not objs and isinstance(msg.get("latest_object"), dict):
                        objs = [msg["latest_object"]]
                    self._latest = (objs, msg.get("inference_ms"), msg.get("capture_wall_ns"))
                    self._latest_mono = time.monotonic()
            except Exception:
                pass
        if self._latest is not None and (time.monotonic() - self._latest_mono) <= self.stale_s:
            return self._latest
        return None

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def read_camera_live_batch():
    """Đọc toàn bộ confirmed_objects (fallback [latest_object]), inference_ms và capture_wall_ns từ active_status.json."""
    if not STATUS_JSON_PATH.exists():
        return [], None, None
    try:
        with open(STATUS_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        cam = data.get("camera", {})
        if not isinstance(cam, dict):
            return [], None, None
        prov = cam.get("provenance") or {}
        if not isinstance(prov, dict):
            prov = {}
        raw_confirmed = cam.get("confirmed_objects")
        if isinstance(raw_confirmed, list):
            objs = [o for o in raw_confirmed if isinstance(o, dict)]
        else:
            objs = []
        if not objs:
            latest = cam.get("latest_object")
            if isinstance(latest, dict):
                objs = [latest]
        return objs, cam.get("inference_ms"), prov.get("capture_wall_ns")
    except Exception:
        pass
    return [], None, None


def read_camera_live_telemetry():
    """Đọc latest_object, inference_ms và capture_wall_ns (ns thực khi Basler vừa chụp) từ active_status.json."""
    if not STATUS_JSON_PATH.exists():
        return None, None, None
    try:
        with open(STATUS_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            cam = data.get("camera", {})
            prov = cam.get("provenance") or {}
            return cam.get("latest_object"), cam.get("inference_ms"), prov.get("capture_wall_ns")
    except Exception:
        pass
    return None, None, None


def read_camera_latest_snapshot():
    """Đọc latest_object cùng độ trễ suy luận inference_ms từ active_status.json."""
    obj, inf_ms, _ = read_camera_live_telemetry()
    return obj, inf_ms


def read_camera_latest_object():
    obj, _ = read_camera_latest_snapshot()
    return obj


def trigger_flypick_motion(box_id=1, target_x_mm=130.0, target_y_mm=NOMINAL_Y_MM, target_z_mm=20.0):
    x_counts = int(round(target_x_mm * 10000))
    y_counts = int(round(target_y_mm * 10000))
    z_counts = int(round(target_z_mm * 10000))

    words = [
        x_counts & 0xFFFF, (x_counts >> 16) & 0xFFFF,
        y_counts & 0xFFFF, (y_counts >> 16) & 0xFFFF,
        z_counts & 0xFFFF, (z_counts >> 16) & 0xFFFF,
        int(box_id)
    ]
    write_d_words(210, words)
    write_m_bit(510, 1)
    time.sleep(0.005)
    write_m_bit(510, 0)


def send_pre_position_y(target_y_mm):
    """Đặt trước Trục Y (STATE 15) tới đúng tọa độ target_y_mm khi vỉ còn xa (giữ Z an toàn tại 0.0 mm)."""
    y_counts = int(round(float(target_y_mm) * 10000))
    write_d32(PLC_PREY_Y_REG, y_counts)
    write_m_bit(PLC_PREY_TRIGGER_M, 1)


def send_direct_return_y(target_y_mm):
    """Nạp sẵn tọa độ Y (D232) & cờ M523=1 trong lúc Robot đang ở Box để STATE 50->55 bay thẳng về đúng Y vỉ kế tiếp."""
    y_counts = int(round(float(target_y_mm) * 10000))
    write_d32(PLC_PREY_Y_REG, y_counts)
    write_m_bit(PLC_DIRECT_RETURN_Y_M, 1)


def select_next_return_y_target(blister_queue, robot_target_item, curr_enc, effective_distance_mm, pulses_per_mm=PULSES_PER_MM):
    """Chọn vỉ NG kế tiếp hợp lệ trong hàng đợi để gửi tọa độ Y bay thẳng từ Box (STATE 50 -> 55)."""
    active_id = robot_target_item.get("id") if isinstance(robot_target_item, dict) else None
    for q_item in blister_queue:
        if not isinstance(q_item, dict):
            continue
        if active_id is not None and q_item.get("id") == active_id:
            continue
        pos_mm = (int(curr_enc) - int(q_item["e_capture"])) / float(pulses_per_mm)
        if pos_mm > (float(effective_distance_mm) - 25.0):
            continue
        return q_item
    return None


def compute_pre_y_min_distance_mm(target_y_mm, v_belt_mm_s, cal=None):
    """Tính ngưỡng động khoảng cách tối thiểu (mm) trước E_Fire để chạy STATE 15 an toàn (~12-21mm ở 3000 mm/min)."""
    if v_belt_mm_s is None or float(v_belt_mm_s) <= 0.0:
        return PRE_Y_MIN_DISTANCE_MM
    cal_map = cal or {}
    y_travel_mm = min(25.0, abs(float(target_y_mm) - NOMINAL_Y_MM))
    y_speed_limit_mm_min = max(1000.0, float(cal_map.get("y_axis_speed_limit_mm_min", Y_AXIS_SPEED_LIMIT_MM_MIN)))
    y_speed_limit_mm_s = y_speed_limit_mm_min / 60.0
    y_speed_mm_s = min(y_speed_limit_mm_s, max(1000.0, float(cal_map.get("y_axis_speed_mm_min", 20000.0))) / 60.0)
    y_acc_s = max(0.02, float(cal_map.get("y_axis_accel_decel_s", Y_AXIS_ACCEL_DECEL_S)))
    y_accel_mm_s2 = y_speed_limit_mm_s / y_acc_s
    y_ramp_s = y_speed_mm_s / y_accel_mm_s2
    y_tri_max_mm = y_speed_mm_s * y_ramp_s
    if y_travel_mm <= 0.0:
        move_s = 0.0
    elif y_travel_mm <= y_tri_max_mm:
        move_s = 2.0 * math.sqrt(y_travel_mm / y_accel_mm_s2)
    else:
        move_s = (y_travel_mm / y_speed_mm_s) + y_ramp_s
    safe_s = (move_s * 1.25) + 0.14
    return max(12.0, min(PRE_Y_MIN_DISTANCE_MM, float(v_belt_mm_s) * safe_s))


def arm_plc_efire(e_fire_pulses, box_id=1, target_x_mm=130.0, target_y_mm=NOMINAL_Y_MM, target_z_mm=20.0, pre_y_done=False):
    """Nạp trước tọa độ gắp & xung đích D400 (D234-D235) rồi bật M522 để PLC tự phóng ở tốc độ scan ~1-2 ms."""
    x_counts = int(round(target_x_mm * 10000))
    y_counts = int(round(target_y_mm * 10000))
    z_counts = int(round(target_z_mm * 10000))
    words = [
        x_counts & 0xFFFF, (x_counts >> 16) & 0xFFFF,
        y_counts & 0xFFFF, (y_counts >> 16) & 0xFFFF,
        z_counts & 0xFFFF, (z_counts >> 16) & 0xFFFF,
        int(box_id),
    ]
    write_d_words(210, words)
    write_d32(PLC_EFIRE_ENC_REG, int(e_fire_pulses))
    if not pre_y_done:
        write_m_bit(PLC_PREY_DONE_M, 0)
    write_m_bit(PLC_EFIRE_ARM_M, 1)


def cancel_plc_efire(clear_pre_y=False):
    """Hủy cờ nạp E_Fire trên PLC khi vỉ bị bỏ qua hoặc dừng khẩn cấp."""
    try:
        write_m_bit(PLC_EFIRE_ARM_M, 0)
        if clear_pre_y:
            write_m_bit(PLC_PREY_DONE_M, 0)
    except Exception:
        pass


def flush_pending_hmi_updates(pending_hmi_updates):
    """Đẩy các cập nhật đếm & 10 túi thuốc đã hoãn xuống PLC/HMI ngoài cửa sổ cận điểm phóng."""
    flushed = 0
    last_m_bit = None
    while pending_hmi_updates:
        upd = pending_hmi_updates.pop(0)
        m_bit = upd.get("m_bit")
        if last_m_bit is not None and m_bit == last_m_bit:
            time.sleep(0.005)
        try:
            write_d_words(302, upd["d302"])
            write_d_words(310, upd["d310"])
            if m_bit is not None:
                write_m_bit(m_bit, 1)
            flushed += 1
            last_m_bit = m_bit
        except Exception:
            pass
    return flushed


def compute_precise_fire_wait_s(
    curr_enc,
    act_fire_pulses,
    v_belt_mm_s,
    pulses_per_mm=PULSES_PER_MM,
    max_wait_s=PRECISE_FIRE_WINDOW_S,
):
    """Trả về thời gian chờ sub-ms (s) nếu vỉ còn cách điểm phóng <= max_wait_s để bắn đúng mili-giây thay vì trễ thêm 1 vòng UDP."""
    if v_belt_mm_s is None or float(v_belt_mm_s) <= 0.0:
        return None
    rem_counts = int(act_fire_pulses) - int(curr_enc)
    if rem_counts <= 0:
        return None
    rem_s = rem_counts / (float(v_belt_mm_s) * float(pulses_per_mm))
    if 0.0 < rem_s <= float(max_wait_s):
        return max(0.0, rem_s - PRECISE_FIRE_LEAD_MARGIN_S)
    return None


def compute_plc_efire_lead_time(current_pos, target_y_mm, cal=None, pre_y_done=False):
    """Tính Lead Time khi PLC tự phóng ở tốc độ scan ~1-2 ms (loại bỏ trễ UDP phóng và loại bỏ Bù Y khi đã Pre-Position Y)."""
    cal_map = cal or {}
    pos = str(current_pos).upper()
    trig_off = max(0.0, min(0.20, float(cal_map.get("plc_efire_trigger_offset_s", PLC_EFIRE_TRIGGER_OFFSET_S))))
    if pos == "PICK_WAIT" and pre_y_done:
        efire_pw = max(0.10, min(1.20, float(cal_map.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S))))
        return (round(efire_pw, 3), round(efire_pw, 3), 0.0)
    total_s, base_s, y_comp_s = compute_pick_lead_time(pos, target_y_mm, cal_map)
    min_lim = 0.10 if pos == "PICK_WAIT" else 0.30
    adj_base = max(min_lim, base_s - trig_off)
    adj_total = max(min_lim, adj_base + y_comp_s)
    return (round(adj_total, 3), round(adj_base, 3), round(y_comp_s, 3))


def start_conveyor():
    """Lệnh M14 khởi động băng tải chạy liên tục."""
    try:
        write_m_bit(14, 1)
        time.sleep(0.05)
        write_m_bit(14, 0)
    except Exception as e:
        print(f"[CẢNH BÁO] Không thể kích hoạt M14 chạy băng tải: {e}")


def stop_conveyor():
    """Lệnh M15 dừng băng tải."""
    try:
        write_m_bit(15, 1)
        time.sleep(0.05)
        write_m_bit(15, 0)
    except Exception as e:
        print(f"[CẢNH BÁO] Không thể kích hoạt M15 dừng băng tải: {e}")


def send_robot_go_home():
    """Lệnh M16 đưa Robot về Point 4 (Home: 0, 0, 0) khi hàng đợi trống."""
    write_m_bit(16, 1)
    time.sleep(0.05)
    write_m_bit(16, 0)


def get_adaptive_lead_time(current_pos, user_lead=None):
    if user_lead is not None and user_lead > 0:
        return user_lead
    pos = str(current_pos).upper()
    return ADAPTIVE_LEAD_TIMES.get(pos, 1.02)


def compute_pick_lead_time(current_pos, target_y_mm, cal=None, user_lead=None):
    """Tính Lead Time phát lệnh gắp: HOME dùng home_lead_s riêng, PICK_WAIT dùng waitpick_lead_s + bù Y động chuẩn QD75MH4."""
    if user_lead is not None and user_lead > 0:
        return (user_lead, user_lead, 0.0)
    pos = str(current_pos).upper()
    if pos == "HOME":
        base_s = float((cal or {}).get("home_lead_s", ADAPTIVE_LEAD_TIMES.get("HOME", HOME_DEFAULT_LEAD_S)))
        return (round(base_s, 3), round(base_s, 3), 0.0)
    if pos == "PICK_WAIT":
        cal_map = cal or {}
        base_s = float(cal_map.get("waitpick_lead_s", ADAPTIVE_LEAD_TIMES.get("PICK_WAIT", PICK_WAIT_DEFAULT_LEAD_S)))
        y_speed_limit_mm_min = max(1000.0, float(cal_map.get("y_axis_speed_limit_mm_min", Y_AXIS_SPEED_LIMIT_MM_MIN)))
        y_speed_limit_mm_s = y_speed_limit_mm_min / 60.0
        y_speed_mm_s = min(y_speed_limit_mm_s, max(1000.0, float(cal_map.get("y_axis_speed_mm_min", 20000.0))) / 60.0)
        y_acc_s = max(0.02, float(cal_map.get("y_axis_accel_decel_s", Y_AXIS_ACCEL_DECEL_S)))
        # Trên QD75MH4, nội suy 0Ah:ABS line 2 khởi động từ Axis #1 dùng Acceleration time 0 theo Speed limit trục chủ đạo Axis #1 (60000 mm/min -> 2000 mm/s^2)
        y_accel_mm_s2 = y_speed_limit_mm_s / y_acc_s
        y_ramp_s = y_speed_mm_s / y_accel_mm_s2
        y_tri_max_mm = y_speed_mm_s * y_ramp_s

        def _y_motion_s(d_mm):
            d = max(0.0, float(d_mm))
            if d <= 0.0:
                return 0.0
            if d <= y_tri_max_mm:
                return 2.0 * math.sqrt(d / y_accel_mm_s2)
            return (d / y_speed_mm_s) + y_ramp_s

        deadband_mm = max(0.0, float(cal_map.get("y_axis_comp_deadband_mm", Y_AXIS_COMP_DEADBAND_MM)))
        y_comp_max_s = max(0.0, float(cal_map.get("y_axis_comp_max_s", Y_AXIS_COMP_MAX_S)))
        zero_bonus_s = max(0.0, min(0.10, float(cal_map.get("y_axis_zero_move_bonus_s", Y_AXIS_ZERO_MOVE_BONUS_S))))
        y_travel_mm = min(25.0, abs(float(target_y_mm) - NOMINAL_Y_MM))
        if y_travel_mm <= Y_AXIS_ZERO_MOVE_THRESHOLD_MM and zero_bonus_s > 0.0:
            y_comp_s = -min(zero_bonus_s, max(0.0, base_s - 0.10))
        elif y_travel_mm <= deadband_mm:
            y_comp_s = 0.0
        else:
            y_comp_s = min(y_comp_max_s, max(0.0, _y_motion_s(y_travel_mm) - _y_motion_s(deadband_mm)))
        return (round(base_s + y_comp_s, 3), round(base_s, 3), round(y_comp_s, 3))
    base_s = ADAPTIVE_LEAD_TIMES.get(pos, 1.02)
    return (round(base_s, 3), round(base_s, 3), 0.0)


def print_stats(stats):
    total = stats["total"]
    pass_cnt = stats["ok_pass"]
    b1 = stats["box_1_partial"]
    b2 = stats["box_2_wrong"]
    b3 = stats["box_3_empty"]
    missed = stats.get("missed", 0)
    pass_pct = (pass_cnt / total * 100.0) if total > 0 else 0.0

    print("-" * 72)
    print(f"  THỐNG KÊ PHÂN LOẠI: Tổng: {total} | Vỉ Đạt (Pass): {pass_cnt} ({pass_pct:.1f}%) | "
          f"Box 1 (Thiếu): {b1} | Box 2 (Sai): {b2} | Box 3 (Vỉ bể/Hỏng): {b3} | Trôi an toàn: {missed}")
    print("-" * 72)


def classify_blister_destination(cls_name, pocket_ok, pocket_empty, pocket_wrong):
    """
    Quy tắc định tuyến 4 đầu ra chính thức theo thứ tự ưu tiên nghiệp vụ:
      1. Sai mẫu (pocket_wrong > 0)                                     -> Box 2 (Point 7, M513)
      2. Vỡ / Bể / Móp (blister_partial hoặc thiếu túi khi empty == 0) -> Box 3 (Point 8, M514)
      3. Thiếu viên 1..10 (pocket_empty > 0)                            -> Box 1 (Point 6, M512)
      4. Đạt chuẩn (blister_full và 10 pocket_ok, 0 trống/sai)          -> Pass-through (None, M511)
      5. Fallback an toàn (bất thường cấu trúc khác)                    -> Box 3 (Point 8, M514)
    """
    pocket_ok = int(pocket_ok)
    pocket_empty = int(pocket_empty)
    pocket_wrong = int(pocket_wrong)
    total_pockets_found = pocket_ok + pocket_empty + pocket_wrong

    if pocket_wrong > 0:
        return (
            False,
            2,
            False,
            f"VỈ SAI VIÊN ({pocket_wrong} viên sai)",
            "VỈ SAI VIÊN -> GẮP VÀO BOX 2 (Point 7)",
        )
    if cls_name == "blister_partial" or (total_pockets_found < 10 and pocket_empty == 0):
        return (
            False,
            3,
            True,
            f"VỈ BỂ / MÓP VIÊN ({pocket_ok}/10 viên)",
            "VỈ BỂ / MÓP -> GẮP VÀO BOX 3 (Point 8)",
        )
    if pocket_empty > 0:
        return (
            False,
            1,
            False,
            f"VỈ THIẾU VIÊN ({pocket_empty} túi trống)",
            "VỈ THIẾU VIÊN -> GẮP VÀO BOX 1 (Point 6)",
        )
    if cls_name == "blister_full" and pocket_ok == 10 and pocket_empty == 0 and pocket_wrong == 0:
        return (
            True,
            None,
            False,
            "VỈ ĐẠT (OK / 10 viên đủ)",
            "VỈ ĐẠT (OK) -> PASS-THROUGH (ĐI THẲNG RA CUỐI BĂNG TẢI — KHÔNG GẮP)",
        )
    return (
        False,
        3,
        True,
        f"VỈ KHÔNG ĐẠT ({cls_name})",
        "VỈ KHÔNG ĐẠT -> GẮP VÀO BOX 3 (Point 8)",
    )


def make_10_pocket_states(pocket_ok=10, pocket_empty=0, pocket_wrong=0, pockets_list=None, parent_bbox=None, is_broken=False):
    """
    Tạo mảng 10 trạng thái cho 10 Word Lamp (D310..D319) trên HMI:
      0 = THIẾU (EMPTY - Đỏ)
      1 = ĐẠT (OK - Xanh lá)
      2 = SAI (WRONG - Vàng cam)
      3 = VỠ / BỂ / MÓP (BROKEN - Xám / Tím / Đỏ sẫm)
    """
    if pockets_list and len(pockets_list) > 0 and parent_bbox:
        bx1, by1, bx2, by2 = parent_bbox
        bw = max(1.0, float(bx2 - bx1))
        bh = max(1.0, float(by2 - by1))
        slots = [None] * 10

        for p in pockets_list:
            cls = p.get("class_name")
            p_bbox = p.get("bbox_xyxy_px")
            conf = p.get("confidence", 0.5)
            if not p_bbox:
                continue
            pcx = (p_bbox[0] + p_bbox[2]) / 2.0
            pcy = (p_bbox[1] + p_bbox[3]) / 2.0

            col = int((pcx - bx1) / (bw / 5.0))
            col = max(0, min(4, col))
            row = 0 if pcy < (by1 + bh / 2.0) else 1
            slot = row * 5 + col

            if 0 <= slot < 10:
                current = slots[slot]
                if current is None:
                    slots[slot] = (cls, conf)
                else:
                    curr_cls, curr_conf = current
                    is_new_defect = cls in ("pocket_empty", "pocket_wrong")
                    is_curr_defect = curr_cls in ("pocket_empty", "pocket_wrong")
                    if is_new_defect and not is_curr_defect:
                        slots[slot] = (cls, conf)
                    elif is_new_defect == is_curr_defect and conf > curr_conf:
                        slots[slot] = (cls, conf)

        states = [1] * 10
        for slot in range(10):
            item = slots[slot]
            if item:
                cls, _ = item
                if cls == "pocket_empty":
                    states[slot] = 0
                elif cls == "pocket_wrong":
                    states[slot] = 2
                elif cls == "pocket_ok":
                    states[slot] = 1
            else:
                # Slot khuyết túi thuốc
                if is_broken:
                    states[slot] = 3
                elif pocket_empty > 0:
                    states[slot] = 0
                else:
                    states[slot] = 1
        return states

    # Fallback khi không có danh sách bbox chi tiết
    if is_broken:
        states = [3] * 10
        idx = 0
        for _ in range(min(pocket_ok, 10)):
            states[idx] = 1
            idx += 1
        for _ in range(min(pocket_wrong, max(0, 10 - idx))):
            states[idx] = 2
            idx += 1
        for _ in range(min(pocket_empty, max(0, 10 - idx))):
            states[idx] = 0
            idx += 1
        return states

    states = [1] * 10
    idx = 0
    for _ in range(min(pocket_empty, 10)):
        states[idx] = 0
        idx += 1
    for _ in range(min(pocket_wrong, max(0, 10 - idx))):
        states[idx] = 2
        idx += 1
    return states


def _normalize_speed_keys(cal, speed_mm_min, robot_speed_mm_min=None):
    speed_key = str(int(round(speed_mm_min))) if speed_mm_min and speed_mm_min > 0 else "2000"
    r_spd = robot_speed_mm_min if (robot_speed_mm_min and robot_speed_mm_min >= 1000.0) else float(cal.get("y_axis_speed_mm_min", 20000.0))
    if abs(r_spd - 10000.0) <= 1000.0:
        robot_key = "10000"
    elif abs(r_spd - 20000.0) <= 1000.0:
        robot_key = "20000"
    elif abs(r_spd - 27000.0) <= 1000.0:
        robot_key = "27000"
    else:
        robot_key = str(int(round(r_spd)))
    return speed_key, robot_key, f"{speed_key}_R{robot_key}"


def _handle_console_key(base_distance_mm, cal, speed_mm_min=2000.0, robot_speed_mm_min=None, plc_nhom1_active=False):
    if msvcrt is None:
        return False
    changed = False
    speed_key, robot_key, combo_key = _normalize_speed_keys(cal, speed_mm_min, robot_speed_mm_min)
    by_speed = cal.setdefault("learned_lead_times_by_speed", {})
    by_combo = cal.setdefault("learned_lead_times_by_combo", {})
    try:
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ('+', '=', 'w', 'W'):
                cal["distance_offset_mm"] = round(max(-20.0, min(20.0, cal["distance_offset_mm"] + 0.5)), 2)
                changed = True
                print(f"\n[CHỈNH NHANH +0.5mm] Cự ly đón mới = {base_distance_mm + cal['distance_offset_mm']:.1f} mm (bù {cal['distance_offset_mm']:+.1f}mm)")
            elif ch in ('-', '_', 's', 'S'):
                cal["distance_offset_mm"] = round(max(-20.0, min(20.0, cal["distance_offset_mm"] - 0.5)), 2)
                changed = True
                print(f"\n[CHỈNH NHANH -0.5mm] Cự ly đón mới = {base_distance_mm + cal['distance_offset_mm']:.1f} mm (bù {cal['distance_offset_mm']:+.1f}mm)")
            elif ch in ('a', 'A'):
                cal["y_bias_mm"] = round(max(-15.0, min(15.0, cal["y_bias_mm"] - 0.5)), 2)
                changed = True
                print(f"\n[CHỈNH NHANH Y -0.5mm] Y_BIAS = {cal['y_bias_mm']:+.1f} mm")
            elif ch in ('d', 'D'):
                cal["y_bias_mm"] = round(max(-15.0, min(15.0, cal["y_bias_mm"] + 0.5)), 2)
                changed = True
                print(f"\n[CHỈNH NHANH Y +0.5mm] Y_BIAS = {cal['y_bias_mm']:+.1f} mm")
            elif ch in ('q', 'Q'):
                if plc_nhom1_active:
                    cur_ef = float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S))
                    cal["plc_efire_pick_wait_lead_s"] = round(max(0.10, min(1.20, cur_ef - 0.010)), 3)
                    ADAPTIVE_LEAD_TIMES["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                    combo_dict = by_combo.setdefault(combo_key, {})
                    combo_dict["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                    combo_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                    combo_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                    if robot_key == "20000":
                        spd_dict = by_speed.setdefault(speed_key, {})
                        spd_dict["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                        spd_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                        spd_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                    changed = True
                    print(f"\n[CHỈNH NHANH PRE-Y @ Băng tải {speed_key} / Robot {robot_key}: -0.010s] Z-Lead = {cal['plc_efire_pick_wait_lead_s']:.3f} s (phóng trễ hơn)")
                else:
                    cur_wp = float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S))
                    cal["waitpick_lead_s"] = round(max(0.10, min(1.50, cur_wp - 0.010)), 3)
                    ADAPTIVE_LEAD_TIMES["PICK_WAIT"] = cal["waitpick_lead_s"]
                    combo_dict = by_combo.setdefault(combo_key, {})
                    combo_dict["PICK_WAIT"] = cal["waitpick_lead_s"]
                    combo_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                    if robot_key == "20000":
                        spd_dict = by_speed.setdefault(speed_key, {})
                        spd_dict["PICK_WAIT"] = cal["waitpick_lead_s"]
                        spd_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                    changed = True
                    print(f"\n[CHỈNH NHANH PICK_WAIT @ Băng tải {speed_key} / Robot {robot_key}: -0.010s] Lead Time chờ Điểm Gắp = {cal['waitpick_lead_s']:.3f} s (phóng trễ hơn)")
            elif ch in ('e', 'E'):
                if plc_nhom1_active:
                    cur_ef = float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S))
                    cal["plc_efire_pick_wait_lead_s"] = round(max(0.10, min(1.20, cur_ef + 0.010)), 3)
                    ADAPTIVE_LEAD_TIMES["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                    combo_dict = by_combo.setdefault(combo_key, {})
                    combo_dict["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                    combo_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                    combo_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                    if robot_key == "20000":
                        spd_dict = by_speed.setdefault(speed_key, {})
                        spd_dict["PRE_Y"] = cal["plc_efire_pick_wait_lead_s"]
                        spd_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                        spd_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                    changed = True
                    print(f"\n[CHỈNH NHANH PRE-Y @ Băng tải {speed_key} / Robot {robot_key}: +0.010s] Z-Lead = {cal['plc_efire_pick_wait_lead_s']:.3f} s (phóng sớm hơn)")
                else:
                    cur_wp = float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S))
                    cal["waitpick_lead_s"] = round(max(0.10, min(1.50, cur_wp + 0.010)), 3)
                    ADAPTIVE_LEAD_TIMES["PICK_WAIT"] = cal["waitpick_lead_s"]
                    combo_dict = by_combo.setdefault(combo_key, {})
                    combo_dict["PICK_WAIT"] = cal["waitpick_lead_s"]
                    combo_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                    if robot_key == "20000":
                        spd_dict = by_speed.setdefault(speed_key, {})
                        spd_dict["PICK_WAIT"] = cal["waitpick_lead_s"]
                        spd_dict.setdefault("HOME", float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)))
                    changed = True
                    print(f"\n[CHỈNH NHANH PICK_WAIT @ Băng tải {speed_key} / Robot {robot_key}: +0.010s] Lead Time chờ Điểm Gắp = {cal['waitpick_lead_s']:.3f} s (phóng sớm hơn)")
            elif ch in ('z', 'Z'):
                cur_hm = float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S))
                cal["home_lead_s"] = round(max(0.30, min(LEAD_TIME_MAX_S, cur_hm - 0.010)), 3)
                ADAPTIVE_LEAD_TIMES["HOME"] = cal["home_lead_s"]
                combo_dict = by_combo.setdefault(combo_key, {})
                combo_dict["HOME"] = cal["home_lead_s"]
                combo_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                combo_dict.setdefault("PRE_Y", float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S)))
                if robot_key == "20000":
                    spd_dict = by_speed.setdefault(speed_key, {})
                    spd_dict["HOME"] = cal["home_lead_s"]
                    spd_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                    spd_dict.setdefault("PRE_Y", float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S)))
                changed = True
                print(f"\n[CHỈNH NHANH HOME @ Băng tải {speed_key} / Robot {robot_key}: -0.010s] Lead Time từ HOME = {cal['home_lead_s']:.3f} s (phóng trễ hơn)")
            elif ch in ('c', 'C'):
                cur_hm = float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S))
                cal["home_lead_s"] = round(max(0.30, min(LEAD_TIME_MAX_S, cur_hm + 0.010)), 3)
                ADAPTIVE_LEAD_TIMES["HOME"] = cal["home_lead_s"]
                combo_dict = by_combo.setdefault(combo_key, {})
                combo_dict["HOME"] = cal["home_lead_s"]
                combo_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                combo_dict.setdefault("PRE_Y", float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S)))
                if robot_key == "20000":
                    spd_dict = by_speed.setdefault(speed_key, {})
                    spd_dict["HOME"] = cal["home_lead_s"]
                    spd_dict.setdefault("PICK_WAIT", float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)))
                    spd_dict.setdefault("PRE_Y", float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S)))
                changed = True
                print(f"\n[CHỈNH NHANH HOME @ Băng tải {speed_key} / Robot {robot_key}: +0.010s] Lead Time từ HOME = {cal['home_lead_s']:.3f} s (phóng sớm hơn)")
            elif ch == '0':
                cal["distance_offset_mm"] = 0.0
                cal["y_bias_mm"] = 0.0
                changed = True
                print(f"\n[RESET HIỆU CHỈNH] Cự ly đón = {base_distance_mm:.1f} mm | Y_BIAS = 0.0 mm")
        if changed:
            save_calibration(cal)
    except Exception:
        pass
    return changed


def _sync_lead_times_for_speed(cal, speed_mm_min, robot_speed_mm_min=None):
    speed_key, robot_key, combo_key = _normalize_speed_keys(cal, speed_mm_min, robot_speed_mm_min)
    ADAPTIVE_LEAD_TIMES.clear()
    ADAPTIVE_LEAD_TIMES.update(DEFAULT_LEAD_TIMES)
    by_combo = cal.get("learned_lead_times_by_combo", {})
    by_speed = cal.get("learned_lead_times_by_speed", {})
    saved = by_combo.get(combo_key) if isinstance(by_combo, dict) else None
    preset = DEFAULT_COMBO_LEAD_PROFILES.get(combo_key)
    if not isinstance(saved, dict) and preset is None:
        saved = by_speed.get(speed_key) if isinstance(by_speed, dict) else None
        preset = DEFAULT_SPEED_LEAD_PROFILES.get(speed_key)
    pre_y_val = None
    if isinstance(saved, dict):
        for k in ("HOME", "BOX1", "BOX2", "BOX3", "PICK_WAIT"):
            if k in saved and isinstance(saved[k], (int, float)):
                val = float(saved[k])
                min_lim = 0.10 if k == "PICK_WAIT" else (0.30 if k == "HOME" else LEAD_TIME_MIN_S)
                if min_lim <= val <= LEAD_TIME_MAX_S:
                    ADAPTIVE_LEAD_TIMES[k] = round(val, 3)
        if "HOME" not in saved and preset and "HOME" in preset:
            ADAPTIVE_LEAD_TIMES["HOME"] = round(float(preset["HOME"]), 3)
        if "PICK_WAIT" not in saved and preset and "PICK_WAIT" in preset:
            ADAPTIVE_LEAD_TIMES["PICK_WAIT"] = round(float(preset["PICK_WAIT"]), 3)
        if "PRE_Y" in saved and isinstance(saved["PRE_Y"], (int, float)) and not isinstance(saved["PRE_Y"], bool):
            pv = float(saved["PRE_Y"])
            if 0.10 <= pv <= 1.20:
                pre_y_val = round(pv, 3)
        if pre_y_val is None and preset and "PRE_Y" in preset:
            pre_y_val = round(float(preset["PRE_Y"]), 3)
    elif preset:
        for k, v in preset.items():
            if k == "PRE_Y":
                pre_y_val = round(float(v), 3)
            else:
                ADAPTIVE_LEAD_TIMES[k] = round(float(v), 3)
    else:
        ADAPTIVE_LEAD_TIMES["HOME"] = round(float(cal.get("home_lead_s", HOME_DEFAULT_LEAD_S)), 3)
        ADAPTIVE_LEAD_TIMES["PICK_WAIT"] = round(float(cal.get("waitpick_lead_s", PICK_WAIT_DEFAULT_LEAD_S)), 3)
    if pre_y_val is None:
        pre_y_val = round(float(cal.get("plc_efire_pick_wait_lead_s", PLC_EFIRE_PICK_WAIT_LEAD_S)), 3)
    ADAPTIVE_LEAD_TIMES["PRE_Y"] = pre_y_val
    cal["home_lead_s"] = ADAPTIVE_LEAD_TIMES["HOME"]
    cal["waitpick_lead_s"] = ADAPTIVE_LEAD_TIMES["PICK_WAIT"]
    cal["plc_efire_pick_wait_lead_s"] = pre_y_val
    cal["y_axis_speed_mm_min"] = float(robot_key)
    return speed_key


def compute_vision_lag_compensation_s(
    cap_wall_ns,
    enc_wall_ns,
    cam_inf_ms=None,
    baseline_total_lag_ms=VISION_BASELINE_TOTAL_LAG_MS,
    baseline_inf_ms=VISION_BASELINE_INF_MS,
):
    """Return (extra_lag_s, measured_lag_ms, source_label) from camera capture to PLC encoder read."""
    if cap_wall_ns is not None and enc_wall_ns is not None:
        raw_lag_ms = (int(enc_wall_ns) - int(cap_wall_ns)) / 1_000_000.0
        if 0.0 <= raw_lag_ms <= 5000.0:
            min_wall_s = -min(0.200, max(0.0, float(baseline_total_lag_ms) / 1000.0))
            extra_s = max(min_wall_s, min(0.800, (raw_lag_ms - float(baseline_total_lag_ms)) / 1000.0))
            return extra_s, raw_lag_ms, "WALL"
    if cam_inf_ms is not None:
        inf_ms = float(cam_inf_ms)
        min_inf_s = -min(0.150, max(0.0, float(baseline_inf_ms) / 1000.0))
        extra_s = max(min_inf_s, min(0.600, (inf_ms - float(baseline_inf_ms)) / 1000.0))
        return extra_s, inf_ms, "INF"
    return 0.0, None, "NONE"


def _extract_valid_center_px(obj):
    """Return (u_px, v_px) floats if obj['center_px'] has two valid finite numeric coordinates, else None."""
    if not isinstance(obj, dict):
        return None
    center = obj.get("center_px")
    if not isinstance(center, (list, tuple)) or len(center) < 2:
        return None
    u_raw, v_raw = center[0], center[1]
    if u_raw is None or v_raw is None or isinstance(u_raw, bool) or isinstance(v_raw, bool):
        return None
    try:
        u_f = float(u_raw)
        v_f = float(v_raw)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(u_f) and math.isfinite(v_f)):
        return None
    return u_f, v_f


def record_prev_track_sample(
    prev_track_samples,
    tid,
    v_px,
    e_frame_comp,
    prev_track_cap_ns=None,
    cap_wall_ns=None,
    max_entries=200,
):
    """Store (v_prev, e_frame_comp_prev) while v > TRIGGER_LINE_V, avoiding duplicate-frame drift and bounding size."""
    v_f = float(v_px)
    e_i = int(e_frame_comp)
    if tid in prev_track_samples:
        if cap_wall_ns is not None and prev_track_cap_ns is not None:
            if prev_track_cap_ns.get(tid) == cap_wall_ns:
                return False
        elif abs(prev_track_samples[tid][0] - v_f) < 1e-6:
            return False
    if tid in prev_track_samples:
        prev_track_samples.pop(tid, None)
    prev_track_samples[tid] = (v_f, e_i)
    if prev_track_cap_ns is not None:
        prev_track_cap_ns[tid] = cap_wall_ns
    limit = max(1, int(max_entries))
    while len(prev_track_samples) > limit:
        oldest_tid = next(iter(prev_track_samples))
        prev_track_samples.pop(oldest_tid, None)
        if prev_track_cap_ns is not None:
            prev_track_cap_ns.pop(oldest_tid, None)
    return True


def compute_crossing_encoder(
    v_curr,
    e_frame_comp,
    prev_sample=None,
    trigger_line_v=TRIGGER_LINE_V,
    scale_v_to_x_mm=SCALE_V_TO_X_MM,
    max_v_overshoot_comp_mm=MAX_V_OVERSHOOT_COMP_MM,
    pulses_per_mm=PULSES_PER_MM,
    max_interp_span_mm=80.0,
):
    """Return (e_capture, interp_mode, pullback_mm) via 2-frame linear crossing interpolation or overshoot fallback."""
    v_curr_f = float(v_curr)
    e_frame_comp_i = int(e_frame_comp)
    trig_v = float(trigger_line_v)
    ppm = float(pulses_per_mm)
    if prev_sample is not None:
        v_prev_f = float(prev_sample[0])
        e_prev_comp_i = int(prev_sample[1])
        dv = v_prev_f - v_curr_f
        de = e_frame_comp_i - e_prev_comp_i
        max_de = int(float(max_interp_span_mm) * ppm)
        if v_prev_f > trig_v and v_curr_f <= trig_v and dv >= 1.0 and 0 < de <= max_de:
            alpha = (v_prev_f - trig_v) / dv
            e_capture = int(round(e_prev_comp_i + alpha * de))
            pullback_mm = (e_frame_comp_i - e_capture) / ppm if ppm > 0 else 0.0
            return e_capture, "INTERP", pullback_mm
    v_overshoot_px = max(0.0, trig_v - v_curr_f)
    v_overshoot_mm = min(float(max_v_overshoot_comp_mm), v_overshoot_px * float(scale_v_to_x_mm))
    e_capture = e_frame_comp_i - int(round(v_overshoot_mm * ppm))
    return e_capture, "OVERSHOOT", v_overshoot_mm


def evaluate_launch_window(
    curr_enc,
    act_fire_pulses,
    pos_mm,
    effective_distance_mm,
    max_late_fire_mm=MAX_LATE_FIRE_MM,
    pulses_per_mm=PULSES_PER_MM,
):
    """Evaluate launch decision for head NG blister: 'SKIP_OVERFLOW', 'SKIP_LATE', 'FIRE', or 'WAIT'."""
    if float(pos_mm) > (float(effective_distance_mm) + 30.0):
        return "SKIP_OVERFLOW"
    late_mm = (int(curr_enc) - int(act_fire_pulses)) / float(pulses_per_mm)
    if late_mm > float(max_late_fire_mm):
        return "SKIP_LATE"
    if int(curr_enc) >= int(act_fire_pulses):
        return "FIRE"
    return "WAIT"


def is_in_pre_fire_window(
    blister_queue,
    curr_enc,
    v_belt_mm_s,
    effective_distance_mm,
    current_robot_pos,
    cal,
    lock_mm=PRE_FIRE_LOCK_MM,
    pulses_per_mm=PULSES_PER_MM,
):
    """Return True when the head NG blister is within `lock_mm` of launch (pauses slow PLC polls & SCADA heartbeat)."""
    if not blister_queue or float(v_belt_mm_s) <= 0.0:
        return False
    head = blister_queue[0]
    act_lead_s, _, _ = compute_pick_lead_time(current_robot_pos, head["target_y_mm"], cal)
    act_fire_dist_mm = float(effective_distance_mm) - (float(v_belt_mm_s) * act_lead_s)
    pos_mm = (int(curr_enc) - int(head["e_capture"])) / float(pulses_per_mm)
    return pos_mm >= (act_fire_dist_mm - float(lock_mm))


def append_pick_telemetry_csv(row, csv_path=None):
    """Lightweight non-blocking CSV telemetry appender; never raises or stalls the daemon."""
    try:
        target_path = Path(PICK_TELEMETRY_CSV_PATH if csv_path is None else csv_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        write_header = (not target_path.exists()) or (target_path.stat().st_size == 0)
        clean_row = {}
        for field in PICK_TELEMETRY_CSV_FIELDS:
            val = row.get(field) if isinstance(row, dict) else None
            if field == "timestamp_utc" and (val is None or val == ""):
                val = datetime.now(timezone.utc).isoformat()
            clean_row[field] = "" if val is None else val
        with open(target_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=PICK_TELEMETRY_CSV_FIELDS, extrasaction="ignore")
            if write_header:
                writer.writeheader()
            writer.writerow(clean_row)
        return True
    except Exception:
        return False


def run_industrial_daemon(pick_x_mm=PICK_X_MM, distance_mm=NOMINAL_DISTANCE_MM):
    cal = load_calibration()
    base_distance_mm = distance_mm
    effective_distance_mm = base_distance_mm + cal["distance_offset_mm"]
    initial_robot_speed = float(cal.get("y_axis_speed_mm_min", 20000.0) or 20000.0)
    _sync_lead_times_for_speed(cal, 2000.0, initial_robot_speed)

    print("=" * 72)
    print("BLISTER AI SYSTEM — DỊCH VỤ TỰ ĐỘNG HÓA CÔNG NGHIỆP THỜI GIAN THỰC")
    print("========================================================================")
    print("  Chế độ điều khiển    : 100% NÚT NHẤN TỦ ĐIỆN (X00 / X01) & MÀN HÌNH HMI")
    print("  Tốc độ vận hành      : Tự động đọc trực tiếp từ thanh ghi D58 của HMI/PLC")
    print("  Chế độ PLC Ladder    : Tự nhận diện SNAPPICK (chờ Box) / WAITPICK (chờ Điểm Gắp D200=55)")
    print(f"  Tọa độ X Điểm Gắp    : {pick_x_mm:.2f} mm | Cự ly đón: {effective_distance_mm:.1f} mm (bù {cal['distance_offset_mm']:+.1f}mm)")
    print(f"  Tâm chuẩn Trục Y     : {NOMINAL_Y_MM:.2f} mm (78445.6 um, Y_BIAS {cal['y_bias_mm']:+.1f}mm)")
    mode_label = "TỰ HỌC AI (BẬT)" if AUTO_ADAPTIVE_ENABLED else "CỐ ĐỊNH (Tắt AI tự chỉnh)"
    print(f"  Chế độ Lead Time     : {mode_label} | HOME={ADAPTIVE_LEAD_TIMES['HOME']:.3f}s | PICK_WAIT={ADAPTIVE_LEAD_TIMES['PICK_WAIT']:.3f}s")
    print("  Tinh chỉnh nóng      : [W]/[S]: Cự ly ±0.5mm | [Z]/[C]: HOME ±0.01s | [Q]/[E]: PICK_WAIT ±0.01s | [A]/[D]: Y ±0.5mm")
    print("  Tầng giám sát        : Web SCADA Dashboard (http://localhost:8000/dashboard/)")
    print("=" * 72)

    # Biến trạng thái máy
    is_running = False
    active_speed_mm_min = 2000.0
    active_robot_speed_mm_min = initial_robot_speed
    current_speed_mm_min = 0.0
    current_robot_speed_mm_min = initial_robot_speed
    v_belt_mm_s = 0.0
    total_exit_pulses = int(TOTAL_CONVEYOR_LENGTH_MM * PULSES_PER_MM)
    last_slow_plc_poll = 0.0
    d58_counts = 200000
    d320_word = int(round(initial_robot_speed))
    enc_wall_ns = None

    # 2 Hàng đợi độc lập + hàng đợi hoãn ghi HMI khi đang trong cửa sổ phóng cận biên
    blister_queue = []
    passthrough_queue = []
    pending_hmi_updates = []
    armed_tracks = set()
    triggered_tracks = set()
    prev_track_samples = {}
    prev_track_cap_ns = {}

    # Trạng thái tự nhận diện PLC Nhóm 1 / 1B (D275 == 1208 hoặc 1209)
    plc_nhom1_active = False
    plc_direct_return_y_active = False
    pre_y_track_id = None
    pre_y_source = ""
    pre_y_in_flight = False
    pre_y_saw_state15 = False
    pre_y_sent_mono = 0.0
    direct_return_y_track_id = None
    direct_return_y_mm = NOMINAL_Y_MM
    plc_armed_item = None
    plc_armed_lead_s = 0.0
    plc_armed_base_lead_s = 0.0
    plc_armed_y_comp_s = 0.0
    plc_armed_from = "HOME"
    plc_armed_pre_y_source = ""
    plc_armed_fire_pulses = 0
    robot_launch_pre_y_source = ""

    fast_vision_rx = VisionFastUDPReceiver()

    current_robot_pos = "HOME"
    robot_busy = False
    robot_target_item = None
    launch_t0 = 0
    touchdown_logged = False
    drop_logged = False
    drop_t0 = 0
    state40_t0 = None
    saw_state55 = False
    startup_homing_to_pick = False
    waitpick_mode_detected = False
    launch_base_lead_s = DEFAULT_LEAD_TIMES["HOME"]
    launch_y_comp_s = 0.0
    idle_timer_start = time.time()
    last_heartbeat_print = 0
    cycle_count = 0

    stats = {
        "total": 0,
        "ok_pass": 0,
        "box_1_partial": 0,
        "box_2_wrong": 0,
        "box_3_empty": 0,
        "missed": 0
    }
    latest_pockets = {
        "pocket_ok": 10,
        "pocket_empty": 0,
        "pocket_wrong": 0
    }

    scada_bridge = None
    latest_adaptation = {
        "pos_error_mm": 0.0,
        "target_box": "HOME",
        "lead_time": DEFAULT_LEAD_TIMES["HOME"],
        "message": f"Chế độ CỐ ĐỊNH ({effective_distance_mm:.1f} mm) — Đã tắt AI tự chỉnh Lead Time."
    }

    print("\n>>> [DAEMON KHỞI ĐỘNG THÀNH CÔNG] Đang kết nối PLC & chờ lệnh từ nút nhấn tủ điện...")
    print("    - Nhấn nút X00 (hoặc chạm START trên HMI) để BẮT ĐẦU CHẠY.")
    print("    - Nhấn nút X01 (hoặc chạm STOP trên HMI) để DỪNG MÁY AN TOÀN.\n")

    try:
        while True:
            if _handle_console_key(
                base_distance_mm, cal, active_speed_mm_min, active_robot_speed_mm_min,
                plc_nhom1_active=plc_nhom1_active,
            ):
                effective_distance_mm = base_distance_mm + cal["distance_offset_mm"]

            # 1. ĐỌC TRẠNG THÁI VẬN HÀNH THỜI GIAN THỰC TỪ PLC
            # (Trong lúc Robot đang bay hoặc cận điểm phóng, chỉ đọc D200 & D400 qua persistent UDP socket)
            try:
                now_mono = time.monotonic()
                d200 = read_d_words(200, 1)[0]
                curr_enc = read_d32(400)
                enc_wall_ns = time.time_ns()
                pre_fire_lock = (
                    is_running
                    and (not robot_busy)
                    and (plc_armed_item is None)
                    and is_in_pre_fire_window(
                        blister_queue, curr_enc, v_belt_mm_s, effective_distance_mm, current_robot_pos, cal
                    )
                )
                if (not robot_busy) and (not pre_fire_lock) and (now_mono - last_slow_plc_poll >= 0.25):
                    last_slow_plc_poll = now_mono
                    d58_counts = read_d32(58)
                    d320_word = read_d_words(320, 1)[0]
                    if not is_running:
                        try:
                            d275_val = read_d_words(PLC_NHOM1_FEATURE_REG, 1)[0]
                            plc_nhom1_active = d275_val in (PLC_NHOM1_FEATURE_MAGIC, PLC_NHOM1B_FEATURE_MAGIC)
                            plc_direct_return_y_active = (d275_val == PLC_NHOM1B_FEATURE_MAGIC)
                        except Exception:
                            plc_nhom1_active = False
                            plc_direct_return_y_active = False
                    # Kiểm tra đồng bộ nút RESET SẢN LƯỢNG trên HMI (Khi HMI xóa D300=0 và D301=0):
                    d300_d301 = read_d_words(300, 2)
                    if d300_d301[0] == 0 and d300_d301[1] == 0 and stats["total"] > 0:
                        stats["total"] = 0
                        stats["ok_pass"] = 0
                        stats["box_1_partial"] = 0
                        stats["box_2_wrong"] = 0
                        stats["box_3_empty"] = 0
                        stats["missed"] = 0
                        try:
                            write_d_words(251, [0, 0, 0])
                        except Exception:
                            pass
                        print("\n>>> [ĐÃ ĐỒNG BỘ RESET HMI] Đã xóa toàn bộ sản lượng về 0 theo lệnh từ HMI!\n")
            except Exception as ex:
                time.sleep(0.5)
                continue

            # Quy đổi tốc độ băng tải từ D58 (100 counts = 1 mm/min) và tốc độ trục XYZ từ D320 (mm/min)
            plc_speed_mm_min = max(0.0, float(d58_counts) / 100.0)
            plc_robot_speed_mm_min = float(d320_word) if d320_word >= 1000 else active_robot_speed_mm_min
            if (not is_running) and (
                (plc_speed_mm_min > 0 and abs(plc_speed_mm_min - active_speed_mm_min) >= 50.0)
                or abs(plc_robot_speed_mm_min - active_robot_speed_mm_min) >= 100.0
            ):
                if plc_speed_mm_min > 0:
                    active_speed_mm_min = plc_speed_mm_min
                active_robot_speed_mm_min = plc_robot_speed_mm_min
                spd_key = _sync_lead_times_for_speed(cal, active_speed_mm_min, active_robot_speed_mm_min)
                print(
                    f"\n[HMI CHỌN TỔ HỢP {spd_key}_R{cal['y_axis_speed_mm_min']:.0f}] Nạp sẵn Lead Time: "
                    f"HOME={cal['home_lead_s']:.3f}s | PRE_Y={cal['plc_efire_pick_wait_lead_s']:.3f}s | "
                    f"PICK_WAIT={cal['waitpick_lead_s']:.3f}s | XYZ={cal['y_axis_speed_mm_min']:.0f} mm/min"
                )

            # -------------------------------------------------------------
            # SỰ KIỆN 1: NGƯỜI VẬN HÀNH BẤM NÚT ON (X00 / START HMI)
            # Bật máy đứng sẵn tại HOME (D200 = 10)
            # -------------------------------------------------------------
            if d200 == 10 and not is_running:
                is_running = True
                current_speed_mm_min = plc_speed_mm_min if plc_speed_mm_min > 0 else 2000.0
                current_robot_speed_mm_min = plc_robot_speed_mm_min
                active_speed_mm_min = current_speed_mm_min
                active_robot_speed_mm_min = current_robot_speed_mm_min
                v_belt_mm_s = current_speed_mm_min / 60.0
                _sync_lead_times_for_speed(cal, current_speed_mm_min, current_robot_speed_mm_min)
                try:
                    d275_val = read_d_words(PLC_NHOM1_FEATURE_REG, 1)[0]
                    plc_nhom1_active = d275_val in (PLC_NHOM1_FEATURE_MAGIC, PLC_NHOM1B_FEATURE_MAGIC)
                    plc_direct_return_y_active = (d275_val == PLC_NHOM1B_FEATURE_MAGIC)
                except Exception:
                    plc_nhom1_active = False
                    plc_direct_return_y_active = False

                print("\n" + "=" * 72)
                print(f">>> [LỆNH KHỞI ĐỘNG NHẬN ĐƯỢC TỪ TỦ ĐIỆN / HMI]")
                print(f"    Trạng thái PLC D200 : {d200} (SẴN SÀNG AUTO — ĐANG Ở HOME)")
                if plc_direct_return_y_active:
                    plc_mode_desc = (
                        f"NHÓM 1B (Bay thẳng Box->Y kế tiếp M523/D276 + Pre-Y + PLC E_Fire ~1-2ms, "
                        f"D275={PLC_NHOM1B_FEATURE_MAGIC}, Z-lead={cal['plc_efire_pick_wait_lead_s']:.3f}s)"
                    )
                elif plc_nhom1_active:
                    plc_mode_desc = (
                        f"NHÓM 1 (Pre-Position Y + PLC E_Fire ~1-2ms, "
                        f"D275={PLC_NHOM1_FEATURE_MAGIC}, Z-lead={cal['plc_efire_pick_wait_lead_s']:.3f}s)"
                    )
                else:
                    plc_mode_desc = "LEGACY 1B (Canh phóng sub-ms trên PC + Persistent UDP)"
                print(f"    Chế độ phóng PLC    : {plc_mode_desc}")
                print(f"    Tốc độ đọc từ HMI   : {current_speed_mm_min:.0f} mm/min ({v_belt_mm_s:.2f} mm/s)")
                print(f"    Đang khởi tạo phiên giám sát thời gian thực trên Web SCADA...")

                # Mở cầu nối SCADA tương ứng tốc độ thực tế
                if FlyPickSCADABridge:
                    try:
                        if scada_bridge:
                            scada_bridge.close()
                        scada_bridge = FlyPickSCADABridge(speed_mm_min=current_speed_mm_min, enabled=True)
                        scada_bridge.start()
                    except Exception as e:
                        pass

                # Khởi động lại hàng đợi sạch sẽ & reset số lượng sản phẩm ca mới
                blister_queue.clear()
                passthrough_queue.clear()
                pending_hmi_updates.clear()
                armed_tracks.clear()
                triggered_tracks.clear()
                prev_track_samples.clear()
                prev_track_cap_ns.clear()
                pre_y_track_id = None
                pre_y_source = ""
                pre_y_in_flight = False
                pre_y_saw_state15 = False
                direct_return_y_track_id = None
                direct_return_y_mm = NOMINAL_Y_MM
                plc_armed_item = None
                plc_armed_pre_y_source = ""
                robot_launch_pre_y_source = ""
                startup_homing_to_pick = False
                waitpick_mode_detected = False
                saw_state55 = False
                state40_t0 = None
                current_robot_pos = "HOME"
                robot_busy = False
                idle_timer_start = time.time()
                stats["total"] = 0
                stats["ok_pass"] = 0
                stats["box_1_partial"] = 0
                stats["box_2_wrong"] = 0
                stats["box_3_empty"] = 0
                stats["missed"] = 0
                latest_pockets = {"pocket_ok": 0, "pocket_empty": 0, "pocket_wrong": 0}
                try:
                    write_d_words(300, [0, 0])
                    write_d_words(251, [0, 0, 0])
                    write_d_words(302, [0, 0, 0])
                    write_d_words(310, [1] * 10)
                except Exception:
                    pass

                # Tự động khởi động băng tải qua M14
                start_conveyor()
                print(f">>> [BĂNG TẢI KHỞI ĐỘNG] Lệnh M14 đã kích hoạt băng tải chạy liên tục ({current_speed_mm_min:.0f} mm/min)!")
                print(f">>> [HỆ THỐNG VÀO CA SẢN XUẤT] Sẵn sàng đón phôi vỉ thuốc trên băng tải!\n" + "=" * 72)

            # -------------------------------------------------------------
            # SỰ KIỆN 2: THAY ĐỔI TỐC ĐỘ ĐỘNG TRỰC TIẾP TRÊN HMI KHI ĐANG CHẠY
            # -------------------------------------------------------------
            if is_running and (
                (plc_speed_mm_min > 0 and abs(plc_speed_mm_min - current_speed_mm_min) >= 50.0)
                or abs(plc_robot_speed_mm_min - current_robot_speed_mm_min) >= 100.0
            ):
                if plc_speed_mm_min > 0:
                    current_speed_mm_min = plc_speed_mm_min
                current_robot_speed_mm_min = plc_robot_speed_mm_min
                active_speed_mm_min = current_speed_mm_min
                active_robot_speed_mm_min = current_robot_speed_mm_min
                v_belt_mm_s = current_speed_mm_min / 60.0
                spd_key = _sync_lead_times_for_speed(cal, current_speed_mm_min, current_robot_speed_mm_min)
                if plc_armed_item is not None:
                    cancel_plc_efire(clear_pre_y=False)
                    plc_armed_item = None
                print(
                    f"\n[HMI TỐC ĐỘ THAY ĐỔI -> {spd_key}_R{cal['y_axis_speed_mm_min']:.0f} ({v_belt_mm_s:.2f} mm/s)] "
                    f"Tự động nạp Lead Time: HOME={cal['home_lead_s']:.3f}s | PRE_Y={cal['plc_efire_pick_wait_lead_s']:.3f}s | "
                    f"PICK_WAIT={cal['waitpick_lead_s']:.3f}s | XYZ={cal['y_axis_speed_mm_min']:.0f} mm/min"
                )

            # -------------------------------------------------------------
            # SỰ KIỆN 3: NGƯỜI VẬN HÀNH BẤM NÚT OFF (X01 / STOP HMI)
            # D200 trở về 0 (IDLE / STOP)
            # -------------------------------------------------------------
            if d200 == 0 and is_running:
                is_running = False
                startup_homing_to_pick = False
                waitpick_mode_detected = False
                saw_state55 = False
                robot_busy = False
                prev_track_samples.clear()
                prev_track_cap_ns.clear()
                pending_hmi_updates.clear()
                pre_y_track_id = None
                pre_y_source = ""
                pre_y_in_flight = False
                pre_y_saw_state15 = False
                direct_return_y_track_id = None
                direct_return_y_mm = NOMINAL_Y_MM
                plc_armed_pre_y_source = ""
                robot_launch_pre_y_source = ""
                if plc_direct_return_y_active:
                    try:
                        write_m_bit(PLC_DIRECT_RETURN_Y_M, 0)
                    except Exception:
                        pass
                if plc_armed_item is not None:
                    cancel_plc_efire(clear_pre_y=True)
                    plc_armed_item = None
                print("\n" + "=" * 72)
                print(f">>> [LỆNH DỪNG NHẬN ĐƯỢC TỪ TỦ ĐIỆN / HMI]")
                print(f"    Trạng thái PLC D200 : {d200} (DỪNG AUTO)")
                stop_conveyor()
                print_stats(stats)
                if scada_bridge:
                    scada_bridge.close()
                    scada_bridge = None
                latest_adaptation = {
                    "pos_error_mm": 0.0,
                    "target_box": "HOME",
                    "lead_time": DEFAULT_LEAD_TIMES["HOME"],
                    "message": f"Chế độ CỐ ĐỊNH ({effective_distance_mm:.1f} mm) — Đã tắt AI tự chỉnh Lead Time."
                }
                print(">>> [MÁY ĐÃ DỪNG AN TOÀN] Băng tải dừng (M15), hệ thống trở về trạng thái Standby chờ lệnh ON tiếp theo...\n" + "=" * 72)

            # -------------------------------------------------------------
            # KHI MÁY ĐANG CHẠY AUTO (is_running = True)
            # -------------------------------------------------------------
            if is_running:
                # Gửi nhịp giữ tươi SCADA (tạm hoãn trong 40mm cận điểm phóng để không làm trễ xung M510)
                if scada_bridge and not pre_fire_lock:
                    scada_bridge.tick_heartbeat(
                        current_enc=curr_enc,
                        robot_pos=current_robot_pos,
                        queue_len=len(blister_queue) + len(passthrough_queue),
                        stats=stats,
                        latest_adaptation=latest_adaptation,
                        latest_pockets=latest_pockets
                    )

                if pending_hmi_updates and not pre_fire_lock:
                    flush_pending_hmi_updates(pending_hmi_updates)

                # =========================================================
                # BƯỚC 1: CAMERA VISION THỜI GIAN THỰC (BẮT VỈ QUA VẠCH ẢO)
                # Ưu tiên kênh Fast-UDP localhost (<0.5 ms), tự fallback active_status.json
                # =========================================================
                fast_batch = fast_vision_rx.poll_latest()
                if fast_batch is not None:
                    cam_objs, cam_inf_ms, cap_wall_ns = fast_batch
                else:
                    cam_objs, cam_inf_ms, cap_wall_ns = read_camera_live_batch()
                if cam_objs:
                    extra_lag_s, measured_lag_ms, lag_src = compute_vision_lag_compensation_s(
                        cap_wall_ns, enc_wall_ns, cam_inf_ms
                    )
                    vision_lag_comp_mm = (extra_lag_s * v_belt_mm_s) if (v_belt_mm_s > 0 and lag_src != "NONE") else 0.0
                    e_frame_comp = curr_enc - int(round(vision_lag_comp_mm * PULSES_PER_MM))

                    def _obj_v_sort_key(o):
                        xy_pair = _extract_valid_center_px(o)
                        return xy_pair[1] if xy_pair is not None else 99999.0

                    ordered_objs = sorted(
                        (o for o in cam_objs if isinstance(o, dict)),
                        key=_obj_v_sort_key,
                    )

                    for obj in ordered_objs:
                        if obj.get("track_state") != "CONFIRMED":
                            continue
                        tid = obj.get("track_id")
                        if tid is None:
                            continue
                        xy_pair = _extract_valid_center_px(obj)
                        if xy_pair is None:
                            continue
                        u_px, v = xy_pair

                        if v > (TRIGGER_LINE_V + HYSTERESIS_V) and tid not in triggered_tracks:
                            armed_tracks.add(tid)

                        if v > TRIGGER_LINE_V and tid not in triggered_tracks:
                            record_prev_track_sample(
                                prev_track_samples,
                                tid,
                                v,
                                e_frame_comp,
                                prev_track_cap_ns=prev_track_cap_ns,
                                cap_wall_ns=cap_wall_ns,
                                max_entries=200,
                            )

                        if (tid in armed_tracks or tid not in triggered_tracks) and v <= TRIGGER_LINE_V and tid not in triggered_tracks:
                            triggered_tracks.add(tid)
                            armed_tracks.discard(tid)
                            prev_sample = prev_track_samples.pop(tid, None)
                            prev_track_cap_ns.pop(tid, None)

                            # Lấy số lượng túi thuốc thực tế từ AI YOLO (không ép cứng 10 viên để nhận diện vỉ vỡ/bể)
                            pockets_list = obj.get("pockets") or []
                            parent_bbox = obj.get("bbox_xyxy_px")
                            raw_counts = obj.get("live_pocket_counts") or {}
                            pocket_ok = int(raw_counts.get("pocket_ok", 0))
                            pocket_empty = int(raw_counts.get("pocket_empty", 0))
                            pocket_wrong = int(raw_counts.get("pocket_wrong", 0))
                            total_pockets_found = pocket_ok + pocket_empty + pocket_wrong
                            cls_name = obj.get("raw_yolo_class", "unknown")
                            conf = obj.get("confidence", 0.0)

                            latest_pockets = {
                                "pocket_ok": pocket_ok,
                                "pocket_empty": pocket_empty,
                                "pocket_wrong": pocket_wrong
                            }

                            # Phân loại 4 đích chuẩn xác theo thứ tự ưu tiên:
                            # Sai viên (Box 2) -> Vỡ/Bể (Box 3) -> Thiếu 1..10 viên (Box 1) -> Đạt (Pass-through)
                            is_ok, target_box, is_broken, category_name, action_str = classify_blister_destination(
                                cls_name=cls_name,
                                pocket_ok=pocket_ok,
                                pocket_empty=pocket_empty,
                                pocket_wrong=pocket_wrong,
                            )

                            # Tạo mảng trạng thái 10 túi thuốc cho HMI:
                            # 0 = EMPTY, 1 = OK, 2 = WRONG, 3 = BROKEN
                            pocket_states = make_10_pocket_states(
                                pocket_ok=pocket_ok,
                                pocket_empty=pocket_empty,
                                pocket_wrong=pocket_wrong,
                                pockets_list=pockets_list,
                                parent_bbox=parent_bbox,
                                is_broken=is_broken
                            )

                            # Gom dữ liệu HMI (D302-D304, D310-D319 & xung đếm M511..M514) vào hàng đợi.
                            # Ngoài cửa sổ cận điểm phóng (not pre_fire_lock) sẽ đẩy xuống PLC ngay trong cùng vòng lặp;
                            # trong 40mm cận điểm phóng sẽ tạm hoãn vài ms để không bao giờ cản xung phóng M510!
                            hmi_counter_bit = (
                                511 if is_ok else (512 if target_box == 1 else (513 if target_box == 2 else (514 if target_box == 3 else None)))
                            )
                            pending_hmi_updates.append({
                                "d302": [pocket_ok, pocket_empty, pocket_wrong],
                                "d310": pocket_states,
                                "m_bit": hmi_counter_bit,
                            })

                            cycle_count += 1
                            # Nội suy tuyến tính 2 khung hình qua vạch Trigger ảo (fallback OVERSHOOT với SCALE_V_TO_X_MM=0.0827)
                            e_capture, interp_mode, pullback_mm = compute_crossing_encoder(
                                v, e_frame_comp, prev_sample=prev_sample
                            )
                            e_intercept = e_capture + int(effective_distance_mm * PULSES_PER_MM)
                            e_exit = e_capture + total_exit_pulses

                            # Tính bù ngang Y quanh tâm gắp chuẩn 78.4456 mm (78445.6 um - cặp 2 đầu hút)
                            delta_u = u_px - REF_U_PX
                            delta_y_mm = Y_SIGN * (delta_u * SCALE_U_TO_Y_MM)
                            target_y_mm = max(Y_MIN_SAFE_MM, min(Y_MAX_SAFE_MM, NOMINAL_Y_MM + Y_BIAS_MM + cal["y_bias_mm"] + delta_y_mm))

                            item = {
                                "id": tid,
                                "seq": cycle_count,
                                "class": cls_name,
                                "conf": conf,
                                "pockets": latest_pockets,
                                "category": category_name,
                                "target_box": target_box,
                                "is_ok": is_ok,
                                "e_capture": e_capture,
                                "e_intercept": e_intercept,
                                "e_exit": e_exit,
                                "u_px": u_px,
                                "v_px": v,
                                "interp_mode": interp_mode,
                                "lag_src": lag_src,
                                "lag_ms": measured_lag_ms,
                                "delta_y_mm": delta_y_mm,
                                "target_y_mm": target_y_mm
                            }

                            if is_ok:
                                passthrough_queue.append(item)
                                stats["ok_pass"] += 1
                            else:
                                blister_queue.append(item)
                                if target_box == 1:
                                    stats["box_1_partial"] += 1
                                elif target_box == 2:
                                    stats["box_2_wrong"] += 1
                                elif target_box == 3:
                                    stats["box_3_empty"] += 1

                            total_ng = stats["box_1_partial"] + stats["box_2_wrong"] + stats["box_3_empty"]
                            stats["total"] = stats["ok_pass"] + total_ng

                            idle_timer_start = time.time()

                            total_q = len(blister_queue) + len(passthrough_queue)
                            print("\n" + "#" * 72)
                            print(f"[VỈ MỚI #{cycle_count}] Track: {tid} | Loại: {category_name} ({conf*100:.1f}%)")
                            print(f"  Pockets: OK={pocket_ok}, Thiếu={pocket_empty}, Sai={pocket_wrong} | Tổng đếm: {total_pockets_found}/10")
                            print(f"  Hành động: {action_str}")
                            lag_note = f"{lag_src}={measured_lag_ms:.0f}ms" if measured_lag_ms is not None else "N/A"
                            print(f"  Xung chốt E0 = {e_capture} [{interp_mode}] (bù lố vạch: -{pullback_mm:.2f}mm, bù trễ {lag_note}: {-vision_lag_comp_mm:+.2f}mm) | Tọa độ Trục Y bù = {target_y_mm:.2f} mm (lệch {delta_y_mm:+.2f}mm)")
                            print(f"  Hàng đợi: {total_q} vỉ (Cần gắp: {len(blister_queue)}, Trôi thẳng: {len(passthrough_queue)}) | Robot tại: {current_robot_pos}")
                            print("#" * 72)

                    if pending_hmi_updates and not pre_fire_lock:
                        flush_pending_hmi_updates(pending_hmi_updates)

                # =========================================================
                # BƯỚC 2A: GIÁM SÁT VỈ ĐẠT TRÔI THẲNG (KHÔNG BLOCK ROBOT)
                # =========================================================
                while passthrough_queue and curr_enc >= passthrough_queue[0]["e_exit"]:
                    ok_item = passthrough_queue.pop(0)
                    print(f"\n>>> [PASS-THROUGH HOÀN TẤT] Vỉ ĐẠT #{ok_item['id']} đã trôi ra cuối băng tải an toàn!")
                    print_stats(stats)
                    if scada_bridge:
                        scada_bridge.report_sorted_product(ok_item, curr_enc)

                # =========================================================
                # BƯỚC 2B: ROBOT FLY-PICK EXECUTOR (CHUYÊN BIỆT CHO VỈ LỖI)
                # =========================================================
                # Phát hiện PLC Nhóm 1 / 1B (D275=1208/1209) đã tự phóng ở tốc độ scan PLC (~1-2 ms)
                if plc_nhom1_active and (not robot_busy) and (plc_armed_item is not None) and d200 in (20, 25, 30, 35, 40):
                    fired_item = plc_armed_item
                    plc_armed_item = None
                    pre_y_track_id = None
                    pre_y_source = ""
                    pre_y_in_flight = False
                    pre_y_saw_state15 = False
                    direct_return_y_track_id = None
                    direct_return_y_mm = NOMINAL_Y_MM
                    est_since_fire_s = 0.0
                    if v_belt_mm_s > 0 and curr_enc > plc_armed_fire_pulses:
                        est_since_fire_s = max(
                            0.0,
                            min(0.5, (curr_enc - plc_armed_fire_pulses) / (PULSES_PER_MM * v_belt_mm_s)),
                        )
                    launch_t0 = time.time() - est_since_fire_s
                    robot_busy = True
                    robot_target_item = fired_item
                    robot_launch_lead_s = plc_armed_lead_s
                    launch_base_lead_s = plc_armed_base_lead_s
                    launch_y_comp_s = plc_armed_y_comp_s
                    robot_launch_from = plc_armed_from
                    robot_launch_pre_y_source = plc_armed_pre_y_source
                    plc_armed_pre_y_source = ""
                    touchdown_logged = False
                    drop_logged = False
                    state40_t0 = None
                    saw_state55 = False
                    if d200 >= 25:
                        src_lbl = "BAY THẲNG TỪ BOX" if robot_launch_pre_y_source == "DIRECT_RETURN" else "STATE 15"
                        mode_tag = f"STATE 25 (ĐÃ PRE-Y [{src_lbl}] -> HẠ Z THẲNG)"
                    else:
                        mode_tag = "STATE 20 (XY + Z)"
                    print(
                        f"\n>>> [PLC TỰ PHÓNG E_FIRE #{fired_item['id']}] D200={d200} [{mode_tag}] | "
                        f"Xuất phát: {robot_launch_from} (Lead={robot_launch_lead_s:.3f}s)"
                    )

                # Theo dõi trạng thái đặt trước Trục Y (STATE 15 -> 10)
                if plc_nhom1_active and pre_y_in_flight:
                    if d200 == 15:
                        pre_y_saw_state15 = True
                    elif d200 == 10 and (pre_y_saw_state15 or (time.monotonic() - pre_y_sent_mono >= 0.08)):
                        pre_y_in_flight = False
                    elif d200 != 15 and (time.monotonic() - pre_y_sent_mono >= 1.5):
                        pre_y_in_flight = False
                        pre_y_track_id = None

                if not robot_busy:
                    # Tự về Home sau 10s không có vỉ lỗi mới (áp dụng cả khi đang chờ tại Điểm Gắp PICK_WAIT hay ở BOX1/2/3)
                    if len(blister_queue) == 0 and current_robot_pos != "HOME" and d200 == 10 and (not pre_y_in_flight) and (plc_armed_item is None):
                        if time.time() - idle_timer_start > IDLE_HOME_TIMEOUT_S:
                            print(f"\n>>> [TỰ ĐỘNG VỀ HOME] Không có vỉ lỗi mới trong {IDLE_HOME_TIMEOUT_S:.0f}s. Đưa Robot từ {current_robot_pos} về Home Point 4...")
                            send_robot_go_home()
                            current_robot_pos = "HOME"
                            pre_y_track_id = None
                            pre_y_in_flight = False
                            pre_y_saw_state15 = False
                            print(">>> [ROBOT ĐÃ VỀ HOME] Đang đỗ an toàn tại Point 4 (Home: 0, 0, 0).\n")

                    while blister_queue and not robot_busy:
                        head = blister_queue[0]
                        delta = curr_enc - head["e_capture"]
                        pos_mm = delta / PULSES_PER_MM

                        if d200 != 10:
                            # Cơ chế bảo vệ quá vùng đón an toàn (> 398mm) ngay cả khi PLC chưa về D200=10
                            if pos_mm > (effective_distance_mm + 30.0):
                                if plc_armed_item is not None and plc_armed_item["id"] == head["id"]:
                                    cancel_plc_efire(clear_pre_y=True)
                                    plc_armed_item = None
                                if pre_y_track_id == head["id"]:
                                    pre_y_track_id = None
                                    pre_y_in_flight = False
                                missed_item = blister_queue.pop(0)
                                stats["missed"] += 1
                                print(f"\n>>> [BỎ QUA AN TOÀN — TRÔI VỈ #{missed_item['id']}] Vỉ đã trôi tới {pos_mm:.1f}mm (>{effective_distance_mm + 30.0:.0f}mm do cấp sát nhau).")
                                print(f"    -> Tự động giải phóng Robot để đón vỉ lỗi tiếp theo đúng nhịp!")
                                if scada_bridge:
                                    scada_bridge.report_sorted_product(missed_item, curr_enc)
                                continue
                            break

                        # -------------------------------------------------
                        # NHÁNH A: PLC NHÓM 1 (D275 == 1208) -> PRE-Y + PLC E_FIRE
                        # -------------------------------------------------
                        if plc_nhom1_active:
                            if pre_y_in_flight:
                                break
                            if plc_armed_item is not None:
                                if plc_armed_item["id"] != head["id"]:
                                    cancel_plc_efire(clear_pre_y=True)
                                    plc_armed_item = None
                                else:
                                    late_mm = (curr_enc - plc_armed_fire_pulses) / PULSES_PER_MM
                                    if pos_mm > (effective_distance_mm + 30.0) or late_mm > (MAX_LATE_FIRE_MM + 5.0):
                                        cancel_plc_efire(clear_pre_y=True)
                                        plc_armed_item = None
                                        pre_y_track_id = None
                                        missed_item = blister_queue.pop(0)
                                        stats["missed"] += 1
                                        print(
                                            f"\n>>> [BỎ QUA AN TOÀN — HỦY E_FIRE #{missed_item['id']}] "
                                            f"Vỉ ở {pos_mm:.1f}mm (trễ {late_mm:+.1f}mm) nhưng PLC chưa phóng."
                                        )
                                        if scada_bridge:
                                            scada_bridge.report_sorted_product(missed_item, curr_enc)
                                        continue
                                    break

                            pre_y_ready = (
                                current_robot_pos == "PICK_WAIT"
                                and pre_y_track_id == head["id"]
                                and abs(pick_x_mm - PICK_X_MM) <= 0.05
                            )
                            if (
                                current_robot_pos == "PICK_WAIT"
                                and not pre_y_ready
                                and abs(pick_x_mm - PICK_X_MM) <= 0.05
                            ):
                                preview_lead_s, _, _ = compute_plc_efire_lead_time(
                                    "PICK_WAIT", head["target_y_mm"], cal, pre_y_done=True
                                )
                                preview_fire_dist_mm = effective_distance_mm - (v_belt_mm_s * preview_lead_s)
                                min_pre_y_dist_mm = compute_pre_y_min_distance_mm(head["target_y_mm"], v_belt_mm_s, cal)
                                if (preview_fire_dist_mm - pos_mm) >= min_pre_y_dist_mm:
                                    try:
                                        send_pre_position_y(head["target_y_mm"])
                                        pre_y_track_id = head["id"]
                                        pre_y_source = "STATE15"
                                        pre_y_in_flight = True
                                        pre_y_saw_state15 = False
                                        pre_y_sent_mono = time.monotonic()
                                        print(
                                            f"\n>>> [ĐẶT TRƯỚC TRỤC Y (STATE 15) #{head['id']}] "
                                            f"Di chuyển sẵn Y -> {head['target_y_mm']:.2f}mm (vỉ ở {pos_mm:.1f}mm, còn cách điểm phóng {preview_fire_dist_mm - pos_mm:.1f}mm >= ngưỡng {min_pre_y_dist_mm:.1f}mm)"
                                        )
                                    except Exception as ex:
                                        print(f"[CẢNH BÁO] Lỗi gửi Pre-Position Y: {ex}")
                                    break

                            act_lead_s, base_lead_s, y_comp_s = compute_plc_efire_lead_time(
                                current_robot_pos, head["target_y_mm"], cal, pre_y_done=pre_y_ready
                            )
                            act_lead_dist_mm = v_belt_mm_s * act_lead_s
                            act_fire_dist_mm = effective_distance_mm - act_lead_dist_mm
                            act_fire_pulses = head["e_capture"] + int(act_fire_dist_mm * PULSES_PER_MM)
                            launch_decision = evaluate_launch_window(
                                curr_enc, act_fire_pulses, pos_mm, effective_distance_mm
                            )

                            if launch_decision == "SKIP_OVERFLOW":
                                cancel_plc_efire(clear_pre_y=True)
                                pre_y_track_id = None
                                missed_item = blister_queue.pop(0)
                                stats["missed"] += 1
                                print(f"\n>>> [BỎ QUA AN TOÀN — TRÔI VỈ #{missed_item['id']}] Vỉ đã trôi tới {pos_mm:.1f}mm (>{effective_distance_mm + 30.0:.0f}mm do cấp sát nhau).")
                                print(f"    -> Tự động giải phóng Robot để đón vỉ lỗi tiếp theo đúng nhịp!")
                                if scada_bridge:
                                    scada_bridge.report_sorted_product(missed_item, curr_enc)
                                continue
                            if launch_decision == "SKIP_LATE":
                                cancel_plc_efire(clear_pre_y=True)
                                pre_y_track_id = None
                                late_mm = (curr_enc - act_fire_pulses) / PULSES_PER_MM
                                missed_item = blister_queue.pop(0)
                                stats["missed"] += 1
                                print(
                                    f"\n>>> [BỎ QUA AN TOÀN — LỐ ĐIỂM PHÓNG #{missed_item['id']}] "
                                    f"Vỉ đã đi {pos_mm:.1f}mm, trễ {late_mm:+.1f}mm so với điểm phóng {act_fire_dist_mm:.1f}mm (>{MAX_LATE_FIRE_MM:.1f}mm)."
                                )
                                print(f"    -> Bỏ qua không phóng hụt; giải phóng Robot đón vỉ lỗi tiếp theo đúng nhịp!")
                                if scada_bridge:
                                    scada_bridge.report_sorted_product(missed_item, curr_enc)
                                continue

                            try:
                                arm_plc_efire(
                                    e_fire_pulses=act_fire_pulses,
                                    box_id=head["target_box"],
                                    target_x_mm=pick_x_mm,
                                    target_y_mm=head["target_y_mm"],
                                    target_z_mm=20.0,
                                    pre_y_done=pre_y_ready,
                                )
                                plc_armed_item = head
                                plc_armed_lead_s = act_lead_s
                                plc_armed_base_lead_s = base_lead_s
                                plc_armed_y_comp_s = y_comp_s
                                plc_armed_from = current_robot_pos
                                plc_armed_pre_y_source = pre_y_source if pre_y_ready else ""
                                plc_armed_fire_pulses = act_fire_pulses
                                if pre_y_ready:
                                    src_tag = "BAY THẲNG TỪ BOX" if pre_y_source == "DIRECT_RETURN" else "STATE 15"
                                    pre_y_tag = f"ĐÃ PRE-Y ({src_tag}) -> HẠ Z THẲNG"
                                else:
                                    pre_y_tag = "CHƯA PRE-Y -> XY+Z DỰ PHÒNG"
                                print(
                                    f"\n>>> [NẠP SẴN PLC E_FIRE #{head['id']}] D234={act_fire_pulses} ({act_fire_dist_mm:.1f}mm, hiện tại {pos_mm:.1f}mm) | {pre_y_tag}"
                                )
                                print(
                                    f"    Xuất phát: {current_robot_pos} (Lead={act_lead_s:.3f}s = Gốc {base_lead_s:.3f}s + Bù Y {y_comp_s:+.3f}s) | "
                                    f"Mục tiêu: {head['category']} -> BOX {head['target_box']} (X={pick_x_mm:.2f}mm, Y={head['target_y_mm']:.2f}mm)"
                                )
                            except Exception as ex:
                                print(f"[CẢNH BÁO] Lỗi nạp PLC E_Fire: {ex}")
                            break

                        # -------------------------------------------------
                        # NHÁNH B: LEGACY 1B (Canh phóng trên PC + Sub-ms Precise Fire)
                        # -------------------------------------------------
                        act_lead_s, base_lead_s, y_comp_s = compute_pick_lead_time(current_robot_pos, head["target_y_mm"], cal)
                        act_lead_dist_mm = v_belt_mm_s * act_lead_s
                        act_fire_dist_mm = effective_distance_mm - act_lead_dist_mm
                        act_fire_pulses = head["e_capture"] + int(act_fire_dist_mm * PULSES_PER_MM)
                        launch_decision = evaluate_launch_window(
                            curr_enc, act_fire_pulses, pos_mm, effective_distance_mm
                        )

                        if launch_decision == "SKIP_OVERFLOW":
                            missed_item = blister_queue.pop(0)
                            stats["missed"] += 1
                            print(f"\n>>> [BỎ QUA AN TOÀN — TRÔI VỈ #{missed_item['id']}] Vỉ đã trôi tới {pos_mm:.1f}mm (>{effective_distance_mm + 30.0:.0f}mm do cấp sát nhau).")
                            print(f"    -> Tự động giải phóng Robot để đón vỉ lỗi tiếp theo đúng nhịp!")
                            if scada_bridge:
                                scada_bridge.report_sorted_product(missed_item, curr_enc)
                            continue
                        if launch_decision == "SKIP_LATE":
                            late_mm = (curr_enc - act_fire_pulses) / PULSES_PER_MM
                            missed_item = blister_queue.pop(0)
                            stats["missed"] += 1
                            print(
                                f"\n>>> [BỎ QUA AN TOÀN — LỐ ĐIỂM PHÓNG #{missed_item['id']}] "
                                f"Vỉ đã đi {pos_mm:.1f}mm, trễ {late_mm:+.1f}mm so với điểm phóng {act_fire_dist_mm:.1f}mm (>{MAX_LATE_FIRE_MM:.1f}mm)."
                            )
                            print(f"    -> Bỏ qua không phóng hụt; giải phóng Robot đón vỉ lỗi tiếp theo đúng nhịp!")
                            if scada_bridge:
                                scada_bridge.report_sorted_product(missed_item, curr_enc)
                            continue
                        if launch_decision == "WAIT":
                            precise_wait_s = compute_precise_fire_wait_s(curr_enc, act_fire_pulses, v_belt_mm_s)
                            if precise_wait_s is not None:
                                if precise_wait_s > 0.0:
                                    time.sleep(precise_wait_s)
                                launch_decision = "FIRE"
                        if launch_decision == "FIRE":
                            print(f"\n>>> [PHÓNG ROBOT FLY-PICK #{head['id']}] Vỉ đã đi {pos_mm:.1f}mm / Điểm phóng {act_fire_dist_mm:.1f}mm!")
                            if abs(y_comp_s) > 1e-6:
                                print(f"    Xuất phát từ: {current_robot_pos} (Lead Time: {act_lead_s:.3f}s = Gốc {base_lead_s:.3f}s + Bù Y {y_comp_s:+.3f}s, Bù trôi: {act_lead_dist_mm:.1f}mm)")
                            else:
                                print(f"    Xuất phát từ: {current_robot_pos} (Lead Time: {act_lead_s:.3f}s, Bù trôi: {act_lead_dist_mm:.1f}mm)")
                            print(f"    Mục tiêu: {head['category']} -> BOX {head['target_box']} (X={pick_x_mm:.2f}mm, Y={head['target_y_mm']:.2f}mm)")
                            print(f"    BĂNG TẢI TIẾP TỤC CHẠY ĐỒNG TỐC — ROBOT CẤT CÁNH ĐÓN ĐẦU!")

                            trigger_flypick_motion(
                                box_id=head["target_box"],
                                target_x_mm=pick_x_mm,
                                target_y_mm=head["target_y_mm"],
                                target_z_mm=20.0
                            )
                            launch_t0 = time.time()
                            robot_busy = True
                            robot_target_item = head
                            robot_launch_lead_s = act_lead_s
                            launch_base_lead_s = base_lead_s
                            launch_y_comp_s = y_comp_s
                            robot_launch_from = current_robot_pos
                            touchdown_logged = False
                            drop_logged = False
                            state40_t0 = None
                            saw_state55 = False
                            break
                        break

                if robot_busy:
                    # Giám sát trạng thái Robot đang bay
                    elapsed = time.time() - launch_t0
                    delta = curr_enc - robot_target_item["e_capture"]
                    pos_mm = delta / PULSES_PER_MM

                    # 1. Tiếp đất Point 5 (D200 == 30, hoặc D200 == 35/40 nếu chu kỳ Snap-Pick chuyển qua 30 rất nhanh)
                    if d200 in (30, 35, 40) and not touchdown_logged:
                        touchdown_logged = True
                        touchdown_time = elapsed
                        touchdown_pos = pos_mm
                        pos_error = touchdown_pos - effective_distance_mm

                        print("\n" + "=" * 72)
                        if d200 == 30:
                            print(f">>> [TIẾP ĐẤT POINT 5] Robot tới Điểm Gắp sau {touchdown_time:.3f}s bay từ {robot_launch_from}!")
                        else:
                            print(f">>> [TIẾP ĐẤT POINT 5 • SNAP-PICK] Đã chạm & đang rút Z lên (D200={d200}, sau {touchdown_time:.3f}s)!")
                        print(f"    Vị trí vỉ thuốc thực tế: {touchdown_pos:.2f} mm | Mục tiêu: {effective_distance_mm:.1f} mm")
                        print(f"    Sai số đón đầu (Delta) : {pos_error:+.2f} mm")

                        tuning_action = ""
                        if not AUTO_ADAPTIVE_ENABLED:
                            if robot_launch_from == "PICK_WAIT":
                                if plc_nhom1_active and abs(launch_y_comp_s) <= 1e-6:
                                    src_tag = "BAY THẲNG TỪ BOX" if robot_launch_pre_y_source == "DIRECT_RETURN" else "STATE 15"
                                    tuning_action = (
                                        f"[CHẾ ĐỘ CỐ ĐỊNH • PRE-Y ({src_tag}) -> HẠ Z THẲNG @ {current_speed_mm_min:.0f}_R{current_robot_speed_mm_min:.0f}] "
                                        f"Z-Lead={launch_base_lead_s:.3f}s "
                                        f"(chạm sớm -> bấm [Q] -0.01s; chạm trễ -> bấm [E] +0.01s)"
                                    )
                                elif plc_nhom1_active:
                                    tuning_action = (
                                        f"[CHẾ ĐỘ CỐ ĐỊNH • KHÔNG PRE-Y (XY+Z DỰ PHÒNG) @ {current_speed_mm_min:.0f}_R{current_robot_speed_mm_min:.0f}] "
                                        f"Gốc={launch_base_lead_s:.3f}s + Bù Y={launch_y_comp_s:.3f}s "
                                        f"(LƯU Ý: [Q]/[E] chỉ chỉnh cho nhánh PRE-Y Z-Lead={cal['plc_efire_pick_wait_lead_s']:.3f}s)"
                                    )
                                else:
                                    tuning_action = (
                                        f"[CHẾ ĐỘ CỐ ĐỊNH • PICK_WAIT @ {current_speed_mm_min:.0f}_R{current_robot_speed_mm_min:.0f}] "
                                        f"Gốc={launch_base_lead_s:.3f}s + Bù Y={launch_y_comp_s:.3f}s "
                                        f"(nếu chạm sớm -> bấm [Q] giảm 0.01s; nếu chạm trễ -> bấm [E] tăng 0.01s)"
                                    )
                            elif robot_launch_from == "HOME":
                                tuning_action = (
                                    f"[CHẾ ĐỘ CỐ ĐỊNH • HOME @ {current_speed_mm_min:.0f}_R{current_robot_speed_mm_min:.0f}] "
                                    f"Lead Time HOME={launch_base_lead_s:.3f}s "
                                    f"(nếu chạm sớm -> bấm [Z] giảm 0.01s; nếu chạm trễ -> bấm [C] tăng 0.01s)"
                                )
                            else:
                                fixed_lt = ADAPTIVE_LEAD_TIMES.get(robot_launch_from, DEFAULT_LEAD_TIMES.get("HOME", HOME_DEFAULT_LEAD_S))
                                tuning_action = f"[CHẾ ĐỘ CỐ ĐỊNH] Giữ nguyên Lead Time chuẩn {robot_launch_from}={fixed_lt:.3f}s (tắt AI tự chỉnh)."
                        elif d200 != 30:
                            tuning_action = f"[SNAP-PICK NHANH] Giữ nguyên Lead Time chuẩn để tránh lệch nhịp."
                        elif abs(pos_error) <= PERFECT_SYNC_TOLERANCE_MM:
                            tuning_action = f"[ĐỒNG TỐC HOÀN HẢO] Đón trúng tâm vỉ thuốc (sai số chỉ {pos_error:+.2f}mm)!"
                        elif abs(pos_error) <= 25.0:
                            # Tự học thích ứng trực tuyến (chỉ chạy khi AUTO_ADAPTIVE_ENABLED = True)
                            delta_lead = (pos_error / v_belt_mm_s) * ADAPTIVE_GAIN
                            current_lt = ADAPTIVE_LEAD_TIMES.get(robot_launch_from, 0.938)
                            new_lead = max(LEAD_TIME_MIN_S, min(LEAD_TIME_MAX_S, current_lt + delta_lead))
                            ADAPTIVE_LEAD_TIMES[robot_launch_from] = round(new_lead, 3)
                            speed_key, _, combo_key = _normalize_speed_keys(
                                cal, current_speed_mm_min, current_robot_speed_mm_min
                            )
                            cal.setdefault("learned_lead_times_by_combo", {})[combo_key] = dict(ADAPTIVE_LEAD_TIMES)
                            cal.setdefault("learned_lead_times_by_speed", {})[speed_key] = dict(ADAPTIVE_LEAD_TIMES)
                            save_calibration(cal)
                            if pos_error > 0:
                                tuning_action = f"[CHẬM NHỊP {pos_error:+.1f}mm] AI tự động bù Lead Time {robot_launch_from} lên {new_lead:.3f}s cho lần sau!"
                            else:
                                tuning_action = f"[SỚM NHỊP {abs(pos_error):.1f}mm] AI tự động giảm Lead Time {robot_launch_from} xuống {new_lead:.3f}s cho lần sau!"
                        else:
                            tuning_action = f"[CẢNH BÁO TRỄ DỒN HÀNG {pos_error:+.1f}mm] Giữ Lead Time chuẩn."

                        print(f"    -> {tuning_action}")
                        latest_adaptation = {
                            "pos_error_mm": round(pos_error, 2),
                            "target_box": robot_launch_from,
                            "lead_time": round(robot_launch_lead_s, 3),
                            "message": f"Sai số đón đầu (Delta) : {pos_error:+.2f} mm -> {tuning_action}"
                        }

                        print(f"    -> Van hút Y0 BẬT — Đang hút vỉ trên mặt băng tải đang chạy!")
                        print("=" * 72)

                        append_pick_telemetry_csv({
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                            "track_id": robot_target_item.get("id", ""),
                            "belt_speed_mm_min": round(float(current_speed_mm_min), 2),
                            "robot_speed_mm_min": round(float(current_robot_speed_mm_min), 2),
                            "launch_from": robot_launch_from,
                            "u_px": round(float(robot_target_item.get("u_px", 0.0)), 2),
                            "v_px": round(float(robot_target_item.get("v_px", 0.0)), 2),
                            "interp_mode": robot_target_item.get("interp_mode", ""),
                            "lag_src": robot_target_item.get("lag_src", ""),
                            "lag_ms": "" if robot_target_item.get("lag_ms") is None else round(float(robot_target_item["lag_ms"]), 2),
                            "delta_y_mm": round(float(robot_target_item.get("delta_y_mm", 0.0)), 3),
                            "base_lead_s": round(float(launch_base_lead_s), 4),
                            "y_comp_s": round(float(launch_y_comp_s), 4),
                            "touchdown_time_s": round(float(touchdown_time), 4),
                            "pos_error_mm": round(float(pos_error), 3),
                        })

                    # Ghi nhận thời điểm Robot bắt đầu chuyển sang State 40 (phóng sang Box) và State 55 (bay về Điểm Gắp)
                    if d200 == 40 and state40_t0 is None:
                        state40_t0 = time.time()
                    if d200 == 55:
                        saw_state55 = True
                        waitpick_mode_detected = True

                    # NHÓM 1B (D275=1209): Trong lúc Robot đang kẹp/bay ra Box (STATE 30/35/40, chưa vào STATE 50),
                    # nếu vỉ NG kế tiếp đã qua Camera -> gửi sẵn D232 + M523=1 để STATE 50->55 bay thẳng về đúng Y vỉ kế tiếp!
                    if (
                        plc_direct_return_y_active
                        and (direct_return_y_track_id is None)
                        and (not drop_logged)
                        and (d200 in (30, 35, 40))
                        and abs(pick_x_mm - PICK_X_MM) <= 0.05
                    ):
                        next_item = select_next_return_y_target(
                            blister_queue, robot_target_item, curr_enc, effective_distance_mm
                        )
                        if next_item is not None:
                            try:
                                send_direct_return_y(next_item["target_y_mm"])
                                direct_return_y_track_id = next_item["id"]
                                direct_return_y_mm = next_item["target_y_mm"]
                                next_pos_mm = (curr_enc - next_item["e_capture"]) / PULSES_PER_MM
                                print(
                                    f"\n>>> [VỀ THẲNG Y KẾ TIẾP (M523) #{next_item['id']}] Nạp sẵn Y={next_item['target_y_mm']:.2f}mm "
                                    f"(vỉ kế ở {next_pos_mm:.1f}mm) -> STATE 50->55 sẽ bay thẳng từ Box tới đúng hàng vỉ!"
                                )
                            except Exception as ex:
                                print(f"[CẢNH BÁO] Lỗi gửi Direct Return Y (M523): {ex}")

                    # 2. Xả vỉ vào Box thành công:
                    #    - PLC tự chuyển State 50, State 55 (về Điểm Gắp) hoặc State 10
                    #    - HOẶC Watchdog an toàn STATE40_WATCHDOG_S (nới lên 2.80s hỗ trợ khi giảm tốc độ Robot)
                    is_at_box = (d200 in (50, 55, 10)) or (d200 == 40 and state40_t0 is not None and (time.time() - state40_t0 >= STATE40_WATCHDOG_S))
                    if is_at_box and touchdown_logged and not drop_logged:
                        drop_logged = True
                        drop_t0 = time.time()
                        box_sorted = robot_target_item["target_box"]

                        # CHỦ ĐỘNG NGẮT GIÁC HÚT Y0: ĐẢM BẢO RELAY NHẢ 100% KỂ CẢ KHI LADDER CHƯA SỬA!
                        write_m_bit(1210, 0)
                        print(f"\n>>> [XẢ THÀNH CÔNG] Đã thả Vỉ #{robot_target_item['id']} vào BOX {box_sorted}! Van hút Y0 đã ngắt (Relay nhả vỉ).")
                        print_stats(stats)
                        if scada_bridge:
                            scada_bridge.report_sorted_product(robot_target_item, curr_enc)
                        # Ghi chú: M512, M513, M514 đã được phát xung tức thời ngay tại lúc Camera nhận diện vỉ lỗi (dòng 533)
                        # đồng bộ với xung M511 của Vỉ Đạt, do đó không phát xung lần 2 ở đây để tránh đếm trùng.

                        for idx, q_item in enumerate(blister_queue):
                            if q_item["id"] == robot_target_item["id"]:
                                blister_queue.pop(idx)
                                break

                    # 3. Chuẩn bị đón vỉ tiếp theo:
                    #    - Chu trình mới WAITPICK (D200 qua 55): chờ PLC bay về tới Điểm Gắp và tự về D200=10
                    #    - Chu trình cũ SNAPPICK (không có D200=55): đợi 0.20s tại Box rồi đứng chờ tại BOX{1/2/3}
                    if drop_logged:
                        if saw_state55:
                            wait_return_elapsed = time.time() - drop_t0
                            if d200 == 10 or wait_return_elapsed >= STATE55_WATCHDOG_S:
                                write_m_bit(1210, 0)
                                current_robot_pos = "PICK_WAIT"
                                direct_confirmed = False
                                confirmed_y_mm = NOMINAL_Y_MM
                                confirmed_tid = None
                                if d200 != 10:
                                    print(f"\n[CẢNH BÁO] Quá {STATE55_WATCHDOG_S:.1f}s chưa thấy D200=10 sau STATE 55, giải phóng chu kỳ an toàn.")
                                    write_d_words(200, [10])
                                elif plc_direct_return_y_active and direct_return_y_track_id is not None:
                                    try:
                                        d276_ack = read_d_words(PLC_DIRECT_RETURN_Y_ACK_REG, 1)[0]
                                    except Exception:
                                        d276_ack = 0
                                    if d276_ack == 1:
                                        direct_confirmed = True
                                        confirmed_tid = direct_return_y_track_id
                                        confirmed_y_mm = direct_return_y_mm
                                if direct_confirmed:
                                    pre_y_track_id = confirmed_tid
                                    pre_y_source = "DIRECT_RETURN"
                                    pre_y_in_flight = False
                                else:
                                    pre_y_track_id = None
                                    pre_y_source = ""
                                direct_return_y_track_id = None
                                direct_return_y_mm = NOMINAL_Y_MM
                                robot_busy = False
                                robot_target_item = None
                                drop_logged = False
                                state40_t0 = None
                                saw_state55 = False
                                idle_timer_start = time.time()
                                if direct_confirmed:
                                    print(
                                        f">>> [ROBOT ĐÃ VỀ THẲNG ĐÚNG Y VỈ #{confirmed_tid} (D276=1, M521=1)] "
                                        f"Tại X={pick_x_mm:.2f}mm, Y={confirmed_y_mm:.2f}mm (trong {wait_return_elapsed:.2f}s) — SẴN SÀNG HẠ Z THẲNG!"
                                    )
                                else:
                                    print(f">>> [ROBOT SẴN SÀNG TẠI ĐIỂM GẮP (PICK_WAIT)] Đã về chờ tại X={pick_x_mm:.2f}mm, Y={NOMINAL_Y_MM:.2f}mm (trong {wait_return_elapsed:.2f}s)!")
                        elif (time.time() - drop_t0 >= 0.20):
                            box_sorted = robot_target_item["target_box"]
                            current_robot_pos = f"BOX{box_sorted}"

                            # Đảm bảo van hút Y0 chắc chắn ngắt
                            write_m_bit(1210, 0)

                            if d200 != 10:
                                write_d_words(200, [10])

                            robot_busy = False
                            robot_target_item = None
                            drop_logged = False
                            state40_t0 = None
                            saw_state55 = False
                            idle_timer_start = time.time()
                            print(f">>> [ROBOT SẴN SÀNG TẠI {current_robot_pos}] Đang đứng chờ tại BOX {box_sorted}!")

                if time.time() - last_heartbeat_print > 3.0:
                    q_len = len(blister_queue) + len(passthrough_queue)
                    print(f"[{time.strftime('%H:%M:%S')}] Băng tải đang chạy ({current_speed_mm_min:.0f} mm/min, D400={curr_enc}). Hàng đợi: {q_len} vỉ | Vị trí Robot: {current_robot_pos}...", end="\r")
                    last_heartbeat_print = time.time()

            else:
                # KHI MÁY ĐANG STANDBY (CHỜ LỆNH BẬT NÚT X00)
                if time.time() - last_heartbeat_print > 5.0:
                    print(f"[{time.strftime('%H:%M:%S')}] [CHẾ ĐỘ CHỜ STANDBY] Đang chờ nhấn nút ON (X00) tủ điện hoặc START HMI... (D200={d200}, D58={plc_speed_mm_min:.0f} mm/min)", end="\r")
                    last_heartbeat_print = time.time()
                time.sleep(0.05)

    except KeyboardInterrupt:
        print("\n\n[DỪNG DAEMON] Người vận hành tắt dịch vụ.")
        if scada_bridge:
            scada_bridge.close()
    except Exception as ex:
        print(f"\n[LỖI HỆ THỐNG] Ngoại lệ ngoài ý muốn: {ex}")
        if scada_bridge:
            scada_bridge.close()
    finally:
        if plc_armed_item is not None:
            cancel_plc_efire(clear_pre_y=True)
        fast_vision_rx.close()
        _close_mc_socket()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BLISTER AI SYSTEM — Autonomous Industrial Daemon (PLC/HMI Driven)")
    parser.add_argument("--distance", type=float, default=NOMINAL_DISTANCE_MM, help="Cự ly vạch Camera đến Point 5 (mặc định: 374.0 mm)")
    parser.add_argument("--pick-x", type=float, default=PICK_X_MM, help="Tọa độ X Điểm Gắp Point 5 (mặc định: 130.0 mm)")
    args, _ = parser.parse_known_args()
    run_industrial_daemon(pick_x_mm=args.pick_x, distance_mm=args.distance)
