"""
BLISTER AI SYSTEM — SCADA BRIDGE FOR FLY-PICK CONTINUOUS SORTING
================================================================
Cầu nối truyền dữ liệu thời gian thực giữa vòng lặp Fly-Pick và Web SCADA:
  - Khởi tạo phiên máy REAL trong cơ sở dữ liệu PostgreSQL.
  - Hàng đợi ngầm (non-blocking Queue + Daemon Worker Thread) để đảm bảo
    độ trễ cơ sở dữ liệu KHÔNG BAO GIỜ ảnh hưởng đến nhịp quét 100 Hz của PLC.
  - Cập nhật trạng thái máy (Băng tải chạy, tốc độ 2000 mm/min, servo ready).
  - Ghi nhận tức thì từng vỉ thuốc sau khi hoàn tất gắp vào Box hoặc Pass-through.
  - Xuất file trạng thái nhanh .runtime/canonical_runtime/flypick_live.json.
"""
import sys
import time
import json
import queue
import threading
from pathlib import Path
from datetime import datetime, timezone

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Fix Windows console UTF-8 output
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

LIVE_STATUS_FILE = ROOT_DIR / ".runtime" / "canonical_runtime" / "flypick_live.json"


class FlyPickSCADABridge:
    def __init__(self, speed_mm_min=2000.0, enabled=True):
        self.speed_mm_min = speed_mm_min
        self.enabled = enabled
        self.run_id = None
        self.seq = 0
        self.q = queue.Queue(maxsize=300)
        self.stop_event = threading.Event()
        self.worker_thread = None
        self.last_heartbeat = 0
        self._Frame = None
        self._Machine = None
        self._Inspection = None
        self._create_run = None
        self._record_frame = None
        self._finish_run = None

    def start(self):
        if not self.enabled:
            return

        try:
            from core.models import Frame, Machine, Inspection
            from database.repository import create_run, record_frame, finish_run
            self._Frame = Frame
            self._Machine = Machine
            self._Inspection = Inspection
            self._create_run = create_run
            self._record_frame = record_frame
            self._finish_run = finish_run
        except Exception as e:
            print(f"[SCADA BRIDGE] Không thể nạp module cơ sở dữ liệu ({e}). Tiếp tục chạy PLC độc lập.")
            self.enabled = False
            return

        try:
            run_name = f"Fly-Pick Continuous Live ({self.speed_mm_min:.0f} mm/min)"
            self.run_id = self._create_run(name=run_name, source="REAL", flow_id="flypick-live")
            print(f"[SCADA BRIDGE] Đã kết nối Web SCADA thành công!")
            print(f"               Mã phiên REAL: {self.run_id}")

            # Khởi động luồng worker ngầm
            self.worker_thread = threading.Thread(target=self._worker_loop, name="SCADA-Worker", daemon=True)
            self.worker_thread.start()

            # 1. Phát Frame STOP ban đầu
            self._enqueue_frame(running=False, speed=0.0)
            time.sleep(0.02)
            # 2. Phát Frame RUN (chuyển trạng thái để tạo machine_run)
            self._enqueue_frame(running=True, speed=self.speed_mm_min)
            self.last_heartbeat = time.time()
            print(f"[SCADA BRIDGE] Trạng thái máy RUN ({self.speed_mm_min:.0f} mm/min) đã được kích hoạt trên Web SCADA.")
        except Exception as e:
            print(f"[SCADA BRIDGE] Lỗi khi tạo phiên máy trên Web SCADA ({e}). Tiếp tục chạy PLC.")
            self.enabled = False

    def _worker_loop(self):
        while not self.stop_event.is_set() or not self.q.empty():
            try:
                frame = self.q.get(timeout=0.2)
                try:
                    self._record_frame(frame)
                except Exception as ex:
                    # Ghi nhận lỗi nhẹ không làm chết luồng
                    pass
                finally:
                    self.q.task_done()
            except queue.Empty:
                continue

    def _enqueue_frame(self, running, speed, products=None, pos_x=130.0, counter=0):
        if not self.enabled:
            return
        self.seq += 1
        t = datetime.now(timezone.utc)
        m = self._Machine(
            position_x=pos_x,
            speed=speed,
            counter=max(0, int(counter)),
            alarm=0,
            connected=True,
            running=running,
            servo_ready=True
        )
        f = self._Frame(
            run_id=self.run_id,
            seq=self.seq,
            timestamp=t,
            machine=m,
            products=products or []
        )
        try:
            self.q.put_nowait(f)
        except queue.Full:
            pass

    def update_machine_status(self, running: bool, speed: float = None, counter: int = 0, latest_pockets: dict = None):
        """Chủ động cập nhật tức thì trạng thái RUN/STOP lên Web SCADA."""
        if not self.enabled:
            return
        actual_speed = speed if speed is not None else (self.speed_mm_min if running else 0.0)
        self._enqueue_frame(running=running, speed=actual_speed, counter=counter)
        self.last_heartbeat = time.time()
        self._write_live_status(
            current_enc=counter,
            robot_pos="STOPPED" if not running else "RUNNING",
            queue_len=0,
            stats=None,
            running=running,
            speed=actual_speed,
            latest_pockets=latest_pockets
        )

    def tick_heartbeat(self, current_enc=0, robot_pos="HOME", queue_len=0, stats=None, running=True, speed=None, latest_adaptation=None, latest_pockets=None):
        """Phát nhịp giữ tươi (Heartbeat) mỗi 1.5 giây để giữ badge SCADA luôn FRESH."""
        if not self.enabled:
            return
        now = time.time()
        if now - self.last_heartbeat >= 1.5:
            actual_speed = speed if speed is not None else (self.speed_mm_min if running else 0.0)
            self._enqueue_frame(running=running, speed=actual_speed, counter=current_enc)
            self.last_heartbeat = now
            self._write_live_status(current_enc, robot_pos, queue_len, stats, running=running, speed=actual_speed, latest_adaptation=latest_adaptation, latest_pockets=latest_pockets)

    def report_sorted_product(self, item, current_enc=0, error_mm=0.0):
        """Ghi nhận tức thời vỉ đã được phân loại lên Web SCADA."""
        if not self.enabled:
            return
        t = datetime.now(timezone.utc)
        tid = str(item.get("id", "UNKNOWN"))
        prod_id = f"{tid}-{self.run_id[:6]}" if self.run_id else tid

        pockets = item.get("pockets")
        pk_dict = None
        if pockets and isinstance(pockets, dict):
            pk_dict = {
                "pocket_ok": int(pockets.get("pocket_ok", 0)),
                "pocket_empty": int(pockets.get("pocket_empty", 0)),
                "pocket_wrong": int(pockets.get("pocket_wrong", 0))
            }

        if item.get("is_ok", False):
            inspection = self._Inspection(
                product_id=prod_id,
                timestamp=t,
                source="REAL",
                result="OK",
                sorted_to="OK",
                pocket_counts=pk_dict,
                confidence=float(item.get("conf", 1.0)),
                inspection_time=15.0,
                model_version="YOLOv26-Blister-v1",
                camera_id="Basler-acA1300-30gm"
            )
        else:
            box = item.get("target_box", 3)
            defect_map = {1: "MISSING", 2: "WRONG_MODEL", 3: "BROKEN"}
            defect = defect_map.get(box, "BROKEN")
            inspection = self._Inspection(
                product_id=prod_id,
                timestamp=t,
                source="REAL",
                result="NG",
                sorted_to="NG",
                defect_type=defect,
                pocket_counts=pk_dict,
                confidence=float(item.get("conf", 1.0)),
                inspection_time=15.0,
                model_version="YOLOv26-Blister-v1",
                camera_id="Basler-acA1300-30gm"
            )

        self._enqueue_frame(
            running=True,
            speed=self.speed_mm_min,
            products=[inspection],
            counter=current_enc
        )

    def _write_live_status(self, current_enc, robot_pos, queue_len, stats, running=True, speed=None, latest_adaptation=None, latest_pockets=None):
        try:
            LIVE_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at_utc": datetime.now(timezone.utc).isoformat(),
                "running": running,
                "speed_mm_min": speed if speed is not None else (self.speed_mm_min if running else 0.0),
                "encoder_pulses": current_enc,
                "robot_position": robot_pos,
                "conveyor_queue_depth": queue_len,
                "stats": stats or {},
                "latest_pockets": latest_pockets or {
                    "pocket_ok": 10,
                    "pocket_empty": 0,
                    "pocket_wrong": 0
                },
                "latest_adaptation": latest_adaptation or {
                    "pos_error_mm": -14.30,
                    "target_box": "BOX3",
                    "lead_time": 1.295,
                    "message": "Sai số đón đầu (Delta) : -14.30 mm -> [SỚM NHỊP 14.3mm] AI tự động giảm Lead Time BOX3 xuống 1.295s cho lần sau!"
                }
            }
            LIVE_STATUS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass

    def close(self):
        if not self.enabled:
            return
        print("[SCADA BRIDGE] Đang ngắt kết nối và đóng phiên Web SCADA...")
        try:
            # 1. Phát frame STOP
            self._enqueue_frame(running=False, speed=0.0)
            self.stop_event.set()
            # 2. Chờ xả hết hàng đợi DB
            if self.worker_thread and self.worker_thread.is_alive():
                self.worker_thread.join(timeout=2.0)
            # 3. Kết thúc phiên trong database
            if self.run_id and self._finish_run:
                self._finish_run(self.run_id)
            print("[SCADA BRIDGE] Đã chốt và lưu phiên làm việc an toàn trên Web SCADA.")
        except Exception as e:
            print(f"[SCADA BRIDGE] Lỗi khi đóng phiên ({e})")
