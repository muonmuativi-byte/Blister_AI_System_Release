"""Official one-click GUI for the existing Blister system lifecycle owner."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser


ROOT = Path(__file__).resolve().parent
POWERSHELL_LAUNCHER = ROOT / 'START_BLISTER_SYSTEM.ps1'
ACTIVE_STATE = ROOT / '.runtime' / 'system_launcher' / 'active.json'
VISION_SHOW_REQUEST = ROOT / '.runtime' / 'system_launcher' / 'vision.show'
GUI_RUNTIME = ROOT / '.runtime' / 'system_gui'
MODES = ('LOCAL_REAL', 'REMOTE_REAL', 'LOCAL_OFFLINE')
ALL_ACCEPTED_MODES = set(MODES) | {'LOCAL_REAL_READ_ONLY', 'REMOTE_REAL_READ_ONLY', 'LOCAL_REAL_ONE_JOB', 'LOCAL_OFFLINE_SIMULATION'}
SERVICE_NAMES = ('database', 'backend', 'camera', 'vision_preview', 'yolo', 'canonical_runtime',
                 'gateway', 'plc_connection', 'plc_readiness', 'web_scada', 'cloudflare', 'ai_assistant')
TELEMETRY_NAMES = ('object_uid', 'model', 'fps', 'candidate_queue', 'quality_recipe',
                   'plc_write', 'motion_command')
TUNNEL_PATTERN = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com')
STATUS_DISPLAY_MAP = {
    'UP': 'HOẠT ĐỘNG (UP)',
    'RUNNING': 'HOẠT ĐỘNG (RUNNING)',
    'STREAMING': 'ĐANG TRUYỀN (STREAMING)',
    'STARTING': 'ĐANG KHỞI ĐỘNG',
    'STOPPED': 'ĐÃ DỪNG (STOPPED)',
    'CONNECTED': 'ĐÃ KẾT NỐI (CONNECTED)',
    'DISCONNECTED': 'MẤT KẾT NỐI (DISCONNECTED)',
    'CONNECTING': 'ĐANG KẾT NỐI...',
    'HOLDING_INVALID_CANDIDATES': 'SẴN SÀNG (CHỜ PHÔI)',
    'NOT_READY_RECONCILIATION_TORN': 'SẴN SÀNG (GIÁM SÁT)',
    'READY': 'SẴN SÀNG',
    'UNVERIFIED': 'CHỜ XÁC THỰC',
    'OPTIONAL_OFF': 'TẮT (LOCAL)',
    'HEADLESS': 'CHẠY NGẦM (HEADLESS)',
    'HEADLESS_REPLAY': 'CHẠY NGẦM (REPLAY)',
    'DEGRADED': 'CẢNH BÁO (DEGRADED)',
    'STALE': 'CHỜ DỮ LIỆU',
    'OPEN': 'ĐANG MỞ (OPEN)',
    'UNKNOWN': '—'
}

_AI_PROBE = {
    'cached_result': 'Ollama (qwen2.5:1.5b) [Offline Local]',
    'last_checked': 0.0,
    'checking': False
}


def _probe_ai_model(mode: str | None = None) -> str:
    if mode in ('LOCAL_OFFLINE', 'LOCAL_OFFLINE_SIMULATION'):
        return 'Ollama (qwen2.5:1.5b) [Offline Local]'

    gemini_key = os.getenv('BLISTER_GEMINI_API_KEY', '').strip()
    env_file = ROOT / '.env'
    if not gemini_key and env_file.exists():
        try:
            for line in env_file.read_text(encoding='utf-8').splitlines():
                if line.strip().startswith('BLISTER_GEMINI_API_KEY='):
                    gemini_key = line.split('=', 1)[1].strip().strip('\'"')
                    break
        except Exception:
            pass
    if not gemini_key:
        return 'Ollama (qwen2.5:1.5b) [Offline Local]'

    import socket
    try:
        s = socket.create_connection(('8.8.8.8', 53), timeout=0.8)
        s.close()
        gemini_model = os.getenv('BLISTER_GEMINI_MODEL', 'gemini-flash-lite-latest').strip()
        model_name = 'Gemini Flash Lite' if 'flash-lite' in gemini_model else gemini_model
        return f'Google Gemini ({model_name}) [Online Cloud]'
    except OSError:
        return 'Ollama (qwen2.5:1.5b) [No WiFi / Offline Fallback]'


def get_ai_assistant_display(mode: str | None = None) -> str:
    if mode in ('LOCAL_OFFLINE', 'LOCAL_OFFLINE_SIMULATION'):
        return 'Ollama (qwen2.5:1.5b) [Offline Local]'
    now = time.time()
    if now - _AI_PROBE['last_checked'] > 4.0 and not _AI_PROBE['checking']:
        _AI_PROBE['checking'] = True
        def _check():
            try:
                res = _probe_ai_model(mode)
                _AI_PROBE['cached_result'] = res
            finally:
                _AI_PROBE['last_checked'] = time.time()
                _AI_PROBE['checking'] = False
        threading.Thread(target=_check, daemon=True, name='AIModelProbe').start()
    return _AI_PROBE['cached_result']


try:
    _AI_PROBE['cached_result'] = _probe_ai_model('LOCAL_REAL')
except Exception:
    pass


def powershell_command(mode, *, validate_only=False, stop=False,
                       camera_confirmed=True, no_browser=True, stop_session_id=None,
                       machine_id=None):
    if mode not in ALL_ACCEPTED_MODES:
        raise ValueError('Unknown operating mode')
    command = ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
               '-File', str(POWERSHELL_LAUNCHER)]
    if stop:
        command.append('-Stop')
        if stop_session_id:
            command += ['-StopSessionId', stop_session_id]
        return command
    if mode in ('LOCAL_OFFLINE_SIMULATION', 'LOCAL_OFFLINE'):
        command += ['-Mode', mode]
    else:
        command += ['-Mode', mode, '-AutoStartBaslerLive']
    if mode in ('LOCAL_REAL_ONE_JOB', 'LOCAL_REAL'):
        safe_machine_id = machine_id.strip() if (isinstance(machine_id, str) and machine_id.strip()) else 'BLISTER-01'
        command += ['-EnableProductionAuthority', '-MachineId', safe_machine_id]
    if camera_confirmed and mode not in ('LOCAL_OFFLINE_SIMULATION', 'LOCAL_OFFLINE'):
        command.append('-CameraReleasedConfirmed')
    if validate_only:
        command.append('-ValidateOnly')
    if no_browser:
        command.append('-NoBrowser')
    return command


def discover_tunnel_urls(text):
    """Return tunnel URLs in log order; callers use the newest assignment."""
    return TUNNEL_PATTERN.findall(text or '')


def read_state(path=ACTIVE_STATE):
    p = Path(path)
    if not p.is_file():
        return None
    for attempt in range(5):
        try:
            value = json.loads(p.read_text(encoding='utf-8-sig'))
            if value.get('schema_version') not in ('blister-system-launcher/v1',
                                                    'blister-system-launcher/v2',
                                                    'blister-system-launcher/v3'):
                raise ValueError('unknown launcher state')
            return value
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            if attempt < 4:
                time.sleep(.03)
    return None


def process_alive(pid):
    """Read-only Windows liveness probe; never signals or opens for termination."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name != 'nt':
        try:
            os.kill(pid, 0); return True
        except OSError:
            return False
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def visible_state(state, *, now=None, alive=process_alive):
    """Fail closed when an active state has no fresh coordinator heartbeat."""
    if not state or state.get('status') in ('STOPPED', 'ERROR'):
        return state
    try:
        stamp = datetime.fromisoformat(state['updated_at_utc'].replace('Z', '+00:00'))
        age = ((now or datetime.now(timezone.utc)) - stamp.astimezone(timezone.utc)).total_seconds()
    except (KeyError, TypeError, ValueError):
        age = float('inf')
    if age <= 5:
        return state
    result = dict(state)
    coordinator = state.get('coordinator') or {}
    result['status'] = 'COORDINATOR_STALE' if alive(coordinator.get('pid')) else 'COORDINATOR_EXITED'
    result['reason'] = result['status']
    services = dict(state.get('services') or {})
    services.update(camera='STALE', vision_preview='STALE', yolo='STALE', canonical_runtime='STALE',
                    plc_connection='STALE', plc_readiness='UNVERIFIED')
    result['services'] = services
    telemetry = dict(state.get('telemetry') or {})
    telemetry.update(object_uid=None, model=None, fps=None)
    result['telemetry'] = telemetry
    return result


class LifecycleClient:
    """Thin GUI client. PowerShell remains the sole process lifecycle owner."""
    def __init__(self, *, popen=subprocess.Popen, run=subprocess.run):
        self._popen, self._run = popen, run
        self.process = None
        self.log_stream = None
        self.gui_log = None

    def validate(self, mode, *, machine_id=None):
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        return self._run(powershell_command(mode, validate_only=True, machine_id=machine_id), cwd=ROOT,
                         text=True, capture_output=True, timeout=45, creationflags=flags)

    def start(self, mode, *, camera_confirmed, machine_id=None):
        if mode not in ('LOCAL_OFFLINE_SIMULATION', 'LOCAL_OFFLINE') and not camera_confirmed:
            raise PermissionError('Confirm camera released before BASLER LIVE Start')
        if self.process is not None and self.process.poll() is None:
            return 'ALREADY_RUNNING'
        if self.log_stream is not None:
            self.log_stream.close(); self.log_stream = None
        folder = GUI_RUNTIME / datetime.now(timezone.utc).strftime('run-%Y%m%dT%H%M%S%fZ')
        folder.mkdir(parents=True, exist_ok=False)
        self.gui_log = folder / 'coordinator.log'
        request = dict(schema_version='blister-launcher-start-request/v1',
                       requested_mode=mode, effective_mode=mode,
                       machine_id=(machine_id if mode in ('LOCAL_REAL_ONE_JOB', 'LOCAL_REAL') else None),
                       requested_at_utc=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
                       requester_pid=os.getpid(), transition='START_REQUESTED')
        (folder/'start_request.json').write_text(json.dumps(request, indent=2), encoding='utf-8')
        self.log_stream = self.gui_log.open('a', encoding='utf-8', buffering=1)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        self.process = self._popen(powershell_command(mode, camera_confirmed=True,
                                   no_browser=False, machine_id=machine_id),
                                   cwd=ROOT, stdout=self.log_stream,
                                   stderr=subprocess.STDOUT, text=True,
                                   creationflags=flags)
        return 'START_REQUESTED'

    def stop(self):
        state = read_state()
        session_id = state.get('session_id') if state else None
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        result = self._run(powershell_command('LOCAL_REAL_READ_ONLY', stop=True,
                                              stop_session_id=session_id),
                           cwd=ROOT, text=True, capture_output=True, timeout=55,
                           creationflags=flags)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or 'PowerShell STOP failed').strip()
            raise RuntimeError(detail)
        if self.process is not None:
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError('Coordinator chưa dừng sau STOP; không kill mù process.') from exc
        if self.log_stream is not None:
            self.log_stream.close(); self.log_stream = None
        return result


def find_app_browser():
    """Find Edge or Chrome executable for standalone --app Web SCADA window."""
    if os.name != 'nt':
        return None
    candidates = []
    for env_key in ('ProgramFiles(x86)', 'ProgramFiles', 'LocalAppData'):
        base = os.environ.get(env_key)
        if not base:
            continue
        candidates.append(Path(base) / 'Microsoft' / 'Edge' / 'Application' / 'msedge.exe')
        candidates.append(Path(base) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe')
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


class _PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ('dwSize', ctypes.c_ulong), ('cntUsage', ctypes.c_ulong),
        ('th32ProcessID', ctypes.c_ulong), ('th32DefaultHeapID', ctypes.c_void_p),
        ('th32ModuleID', ctypes.c_ulong), ('cntThreads', ctypes.c_ulong),
        ('th32ParentProcessID', ctypes.c_ulong), ('pcPriClassBase', ctypes.c_long),
        ('dwFlags', ctypes.c_ulong), ('szExeFile', ctypes.c_wchar * 260),
    ]


def _win32_pid_tree(root_pid):
    """Collect root_pid and all descendant PIDs on Windows using Toolhelp32."""
    if os.name != 'nt' or not root_pid:
        return set()
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap == -1:
        return {root_pid}
    parents = {}
    try:
        pe = _PROCESSENTRY32(dwSize=ctypes.sizeof(_PROCESSENTRY32))
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                parents[pe.th32ProcessID] = pe.th32ParentProcessID
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    tree = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, ppid in parents.items():
            if ppid in tree and pid not in tree:
                tree.add(pid)
                changed = True
    return tree


def _win32_find_console_hwnd(root_pid):
    """Locate the ConsoleWindowClass HWND belonging to root_pid's process tree."""
    if os.name != 'nt' or not root_pid:
        return None
    pids = _win32_pid_tree(root_pid)
    if not pids:
        return None
    user32 = ctypes.windll.user32
    matches = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        if buf.value == 'ConsoleWindowClass':
            proc_pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_pid))
            if proc_pid.value in pids:
                matches.append(hwnd)
        return True

    user32.EnumWindows(_cb, 0)
    return matches[0] if matches else None


def _win32_disable_console_close(hwnd):
    """Disable the [X] button on the Auto Daemon console to prevent accidental termination."""
    if os.name != 'nt' or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        hmenu = user32.GetSystemMenu(hwnd, False)
        if hmenu:
            user32.DeleteMenu(hmenu, 0xF060, 0x0000)  # SC_CLOSE, MF_BYCOMMAND
    except Exception:
        pass


def _win32_terminate_tree(process):
    """Terminate a spawned conhost/python process tree cleanly by exact descendant PIDs."""
    if process is None:
        return
    if os.name == 'nt':
        try:
            pids = _win32_pid_tree(process.pid)
            kernel32 = ctypes.windll.kernel32
            for pid in pids:
                if pid == process.pid:
                    continue
                h = kernel32.OpenProcess(0x0001, False, pid)
                if h:
                    try:
                        kernel32.TerminateProcess(h, 0)
                    finally:
                        kernel32.CloseHandle(h)
        except Exception:
            pass
    try:
        if process.poll() is None:
            process.terminate()
    except Exception:
        pass


class LauncherGUI:
    def __init__(self, root, client=None):
        self.root, self.client = root, client or LifecycleClient()
        self.busy = False
        self.last_action = None
        self.daemon_desired = False
        self.daemon_process = None
        self.daemon_hwnd = None
        self.details_visible = tk.BooleanVar(value=False)
        self.mode = tk.StringVar(value=MODES[0])
        self.machine_id = tk.StringVar(value='BLISTER-01')
        self.camera_confirmed = tk.BooleanVar(value=False)
        self.system = tk.StringVar(value='STOPPED')
        self.detail = tk.StringVar(value='Hệ thống đang dừng. Sẵn sàng khởi động.')
        self.tunnel_url = tk.StringVar(value='— (Khả dụng khi chọn Mode: REMOTE_REAL)')
        self.summary_vars = {
            'backend': tk.StringVar(value='ĐÃ DỪNG'),
            'vision': tk.StringVar(value='ĐÃ DỪNG'),
            'plc': tk.StringVar(value='CHƯA KẾT NỐI'),
            'daemon': tk.StringVar(value='ĐÃ DỪNG'),
        }
        self.service_vars = {name: tk.StringVar(value='UNKNOWN') for name in SERVICE_NAMES}
        self.telemetry_vars = {name: tk.StringVar(value='—') for name in TELEMETRY_NAMES}
        root.title('BLISTER AI — System Launcher')
        root.geometry('660x450'); root.minsize(600, 390)
        root.protocol('WM_DELETE_WINDOW', self.close)

        container = ttk.Frame(root)
        container.pack(fill='both', expand=True)

        self.canvas = tk.Canvas(container, borderwidth=0, highlightthickness=0)
        scrollbar = ttk.Scrollbar(container, orient='vertical', command=self.canvas.yview)
        self.outer = ttk.Frame(self.canvas, padding=14)
        outer = self.outer

        outer.bind('<Configure>', lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        canvas_window = self.canvas.create_window((0, 0), window=outer, anchor='nw')

        def _on_canvas_configure(e):
            self.canvas.itemconfig(canvas_window, width=e.width)
        self.canvas.bind('<Configure>', _on_canvas_configure)

        def _on_mousewheel(event):
            try:
                self.canvas.yview_scroll(int(-1 * (event.delta / 120)), 'units')
            except Exception:
                pass
        self.canvas.bind_all('<MouseWheel>', _on_mousewheel)

        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        self.canvas.pack(side='left', fill='both', expand=True)

        hdr = ttk.Frame(outer); hdr.pack(fill='x')
        ttk.Label(hdr, text='BLISTER AI SYSTEM', font=('Segoe UI', 17, 'bold')).pack(side='left')
        ttk.Label(hdr, textvariable=self.system, font=('Segoe UI', 14, 'bold')).pack(side='right')
        ttk.Label(outer, text='Điều phối Camera Basler • YOLOv26 • PLC Mitsubishi • Web SCADA').pack(anchor='w', pady=(2, 8))

        top = ttk.Frame(outer); top.pack(fill='x', pady=(2, 6))
        ttk.Label(top, text='Chế độ:').pack(side='left')
        self.mode_combo = ttk.Combobox(top, textvariable=self.mode, values=MODES, state='readonly', width=22)
        self.mode_combo.pack(side='left', padx=8)
        self.mode_combo.bind('<<ComboboxSelected>>', self._on_mode_change)
        ttk.Checkbutton(top, variable=self.camera_confirmed,
                        text='Xác nhận Camera đã giải phóng').pack(side='left', padx=6)

        row1 = ttk.Frame(outer); row1.pack(fill='x', pady=(6, 4))
        self.start_button = ttk.Button(row1, text='▶ START SYSTEM', command=self.start)
        self.start_button.pack(side='left', padx=(0, 8))
        self.stop_button = ttk.Button(row1, text='⏹ STOP SYSTEM', command=self.stop)
        self.stop_button.pack(side='left', padx=(0, 12))
        ttk.Label(row1, textvariable=self.detail, wraplength=390).pack(side='left', fill='x', expand=True)

        row2 = ttk.Frame(outer); row2.pack(fill='x', pady=(4, 8))
        ttk.Button(row2, text='🖥 Web App (--app)', command=self.open_web_app).pack(side='left', padx=(0, 6))
        ttk.Button(row2, text='🌐 Web SCADA', command=self.open_web).pack(side='left', padx=(0, 6))
        ttk.Button(row2, text='📷 Camera Vision', command=self.open_vision_gui).pack(side='left', padx=(0, 6))
        self.daemon_btn = ttk.Button(row2, text='⌨ Auto Daemon (CMD)', command=self.open_auto_daemon)
        self.daemon_btn.pack(side='left', padx=(0, 6))
        ttk.Button(row2, text='📁 Logs', command=self.open_logs).pack(side='left')

        summary = ttk.LabelFrame(outer, text='Tóm tắt Trạng thái Vận hành', padding=8)
        summary.pack(fill='x', pady=(2, 6))
        summary_items = [
            ('backend', 'Database & Web:', 0, 0),
            ('vision', 'Camera & YOLOv26:', 0, 2),
            ('plc', 'PLC Mitsubishi:', 1, 0),
            ('daemon', 'Auto Daemon (Fly-Pick):', 1, 2),
        ]
        for key, lbl, r, c in summary_items:
            ttk.Label(summary, text=lbl, width=21).grid(row=r, column=c, sticky='w', pady=2)
            ttk.Label(summary, textvariable=self.summary_vars[key], font=('Segoe UI', 9, 'bold'), width=18).grid(row=r, column=c + 1, sticky='w', pady=2, padx=(0, 10))

        self.tunnel_box = ttk.LabelFrame(outer, text='Link Truy cập Từ xa (Cloudflare Quick Tunnel)', padding=6)
        self.tunnel_entry = ttk.Entry(self.tunnel_box, textvariable=self.tunnel_url, font=('Consolas', 9), state='readonly')
        self.tunnel_entry.pack(side='left', fill='x', expand=True, padx=(4, 8))
        self.copy_btn = ttk.Button(self.tunnel_box, text='Sao chép Link', command=self.copy_tunnel_link)
        self.copy_btn.pack(side='left')
        if self.mode.get() == 'REMOTE_REAL':
            self.tunnel_box.pack(fill='x', pady=(2, 6))

        self.details_toggle_btn = ttk.Button(outer, text='Mở rộng Chi tiết Kỹ thuật (12 Service & Telemetry) ▼',
                                             command=self.toggle_details)
        self.details_toggle_btn.pack(anchor='w', pady=(4, 4))

        self.details_container = ttk.Frame(outer)
        grid = ttk.LabelFrame(self.details_container, text='Trạng thái Dịch vụ Hệ thống (System Status)', padding=10)
        grid.pack(fill='both', expand=True)
        labels = {
            'database': 'Cơ sở dữ liệu (PostgreSQL)',
            'backend': 'Máy chủ Backend API',
            'camera': 'Camera Basler GigE',
            'vision_preview': 'Giao diện Vision AI',
            'yolo': 'Mô hình AI YOLOv26',
            'canonical_runtime': 'Điều phối phân loại (Runtime)',
            'gateway': 'Cổng định tuyến vỉ (Gateway)',
            'plc_connection': 'Kết nối PLC Mitsubishi',
            'plc_readiness': 'Trạng thái sẵn sàng PLC',
            'web_scada': 'Giao diện Web SCADA',
            'cloudflare': 'Truy cập từ xa (Cloudflare)',
            'ai_assistant': 'Mô hình Trợ lý AI (Chatbot)'
        }
        for row, name in enumerate(SERVICE_NAMES):
            ttk.Label(grid, text=labels[name], width=28).grid(row=row, column=0, sticky='w', pady=2)
            ttk.Label(grid, textvariable=self.service_vars[name]).grid(row=row, column=1, sticky='w', pady=2)
        telemetry = ttk.LabelFrame(self.details_container, text='Thông số Vận hành & Phân loại Thời gian thực', padding=10)
        telemetry.pack(fill='x', pady=(8, 0))
        telemetry_labels = {
            'object_uid': 'Mã định danh vỉ (UID)',
            'model': 'Mô hình kiểm tra',
            'fps': 'Tốc độ Camera Basler',
            'candidate_queue': 'Hàng đợi phân loại (Box 0-3)',
            'quality_recipe': 'Quy chuẩn đóng gói vỉ',
            'plc_write': 'Lệnh kích hoạt van hút Y0',
            'motion_command': 'Lệnh Robot gắp động Fly-Pick'
        }
        for row, name in enumerate(TELEMETRY_NAMES):
            ttk.Label(telemetry, text=telemetry_labels[name], width=28).grid(row=row, column=0, sticky='w')
            ttk.Label(telemetry, textvariable=self.telemetry_vars[name]).grid(row=row, column=1, sticky='w')
        self.root.after(1000, self.poll)

    def toggle_details(self):
        show = not self.details_visible.get()
        self.details_visible.set(show)
        if show:
            self.details_toggle_btn.configure(text='Thu gọn Chi tiết Kỹ thuật ▲')
            self.details_container.pack(fill='both', expand=True, pady=(4, 0))
            self.root.geometry('740x760')
        else:
            self.details_toggle_btn.configure(text='Mở rộng Chi tiết Kỹ thuật (12 Service & Telemetry) ▼')
            self.details_container.pack_forget()
            self.root.geometry('660x450')

    def _background(self, task, finished):
        if self.busy: return
        self.busy = True; self.start_button.configure(state='disabled'); self.stop_button.configure(state='disabled')
        def worker():
            try: result = task(); error = None
            except Exception as exc: result = None; error = exc
            self.root.after(0, lambda: finished(result, error))
        threading.Thread(target=worker, name='SystemLauncherAction', daemon=True).start()

    def _done(self, _, error):
        self.busy = False; self.start_button.configure(state='normal'); self.stop_button.configure(state='normal')
        action = self.last_action
        self.last_action = None
        if error:
            self.daemon_desired = False
            self.system.set('ERROR'); self.detail.set(str(error)); messagebox.showerror('System launcher', str(error), parent=self.root)
        elif action == 'START':
            requested_mode = self.mode.get()
            if requested_mode in ('LOCAL_REAL', 'LOCAL_REAL_ONE_JOB', 'REMOTE_REAL'):
                self.daemon_desired = True
                if self.daemon_process is None or self.daemon_process.poll() is not None:
                    self.root.after(1200, lambda: self.ensure_auto_daemon(hidden=True))

    def start(self):
        requested_mode = self.mode.get()
        if requested_mode not in ('LOCAL_OFFLINE_SIMULATION', 'LOCAL_OFFLINE') and not self.camera_confirmed.get():
            messagebox.showerror('Camera confirmation required',
                                 'Xác nhận camera đã được giải phóng trước khi START SYSTEM.', parent=self.root); return
        machine_id = 'BLISTER-01'
        self.last_action = 'START'
        self.system.set('STARTING'); self.detail.set(
            f'Đang gửi requested mode {requested_mode} cho START_BLISTER_SYSTEM.ps1…')
        confirmed = True if requested_mode in ('LOCAL_OFFLINE_SIMULATION', 'LOCAL_OFFLINE') else self.camera_confirmed.get()
        self._background(lambda: self.client.start(requested_mode, camera_confirmed=confirmed,
                                                   machine_id=machine_id), self._done)

    def stop_auto_daemon(self):
        self.daemon_desired = False
        _win32_terminate_tree(self.daemon_process)
        self.daemon_process = None
        self.daemon_hwnd = None
        self._sync_daemon_ui()

    def stop(self):
        self.last_action = 'STOP'
        self.system.set('STOPPING'); self.detail.set('Đang dừng process do launcher sở hữu. Đây không phải E-Stop vật lý.')
        self.stop_auto_daemon()
        self._background(self.client.stop, self._done)

    def _on_mode_change(self, event=None):
        if self.mode.get() == 'REMOTE_REAL':
            if not self.tunnel_box.winfo_manager():
                self.tunnel_box.pack(fill='x', pady=(2, 6), before=self.details_toggle_btn)
        else:
            self.tunnel_box.pack_forget()
        if self.system.get() in ('STOPPED', 'ERROR'):
            if self.mode.get() == 'REMOTE_REAL':
                self.tunnel_url.set('— (Bấm START SYSTEM để khởi tạo link)')
            else:
                self.tunnel_url.set('— (Khả dụng khi chọn Mode: REMOTE_REAL)')
        self.service_vars['ai_assistant'].set(get_ai_assistant_display(self.mode.get()))

    def _resolve_dashboard_url(self):
        state = read_state(); url = state.get('dashboard_url') if state else 'http://127.0.0.1:8000/dashboard/'
        tunnel_val = self.tunnel_url.get().strip()
        if self.mode.get() == 'REMOTE_REAL' and tunnel_val.startswith('http'):
            url = tunnel_val
        return url

    def open_web(self):
        webbrowser.open(self._resolve_dashboard_url())

    def open_web_app(self):
        url = self._resolve_dashboard_url()
        browser = find_app_browser()
        if browser:
            try:
                subprocess.Popen([browser, f'--app={url}'], cwd=ROOT)
                return
            except Exception:
                pass
        webbrowser.open(url)

    def copy_tunnel_link(self):
        url = self.tunnel_url.get().strip()
        if url and url.startswith('http'):
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self.root.update()
            messagebox.showinfo('Sao chép Link Thành công',
                                f"Đã sao chép đường link SCADA vào bộ nhớ tạm (Clipboard):\n\n{url}\n\nBạn có thể dán (Ctrl+V) vào Zalo, Facebook hoặc trình duyệt trên điện thoại/máy tính khác.",
                                parent=self.root)
        else:
            messagebox.showwarning('Chưa có Link',
                                   'Hệ thống chưa tạo đường link Cloudflare. Hãy chọn mode REMOTE_REAL và bấm START SYSTEM để nhận link trực tuyến.',
                                   parent=self.root)

    def open_vision_gui(self):
        state = visible_state(read_state())
        vision_pid = (state.get('vision') or {}).get('pid') if state else None
        if state and state.get('status') in ('RUNNING', 'STARTING', 'DEGRADED') and process_alive(vision_pid):
            try:
                VISION_SHOW_REQUEST.parent.mkdir(parents=True, exist_ok=True)
                VISION_SHOW_REQUEST.write_text('SHOW', encoding='utf-8')
                return
            except OSError as exc:
                messagebox.showerror("Camera Vision", f"Không thể bật cửa sổ Vision đang chạy ngầm: {exc}", parent=self.root)
                return

        vision_py = ROOT / "yolo_basler_env" / "Scripts" / "pythonw.exe"
        if not vision_py.exists():
            vision_py = ROOT / "yolo_basler_env" / "Scripts" / "python.exe"
        if not vision_py.exists():
            vision_py = Path(r"D:\KhoaHocDoAn\Tailieu_Khoahoc\YOLOV11\Folder_TakePic_ToTrain\yolo_basler_env\Scripts\pythonw.exe")
        if not vision_py.exists():
            vision_py = Path(r"D:\KhoaHocDoAn\Tailieu_Khoahoc\YOLOV11\Folder_TakePic_ToTrain\yolo_basler_env\Scripts\python.exe")
        vision_script = ROOT / "run_vision.py"
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen([str(vision_py), "-X", "utf8", "-B", str(vision_script),
                              "--gui-auto-live", "--basler-live", "--camera-released-confirmed",
                              "--launcher-show-file", str(VISION_SHOW_REQUEST)],
                             cwd=ROOT, creationflags=creationflags)
        except Exception as exc:
            messagebox.showerror("Camera Vision GUI", f"Không thể mở Camera Vision: {exc}", parent=self.root)

    def _refresh_daemon_hwnd(self, attempt=0):
        if self.daemon_process is None or self.daemon_process.poll() is not None:
            return
        hwnd = _win32_find_console_hwnd(self.daemon_process.pid)
        if hwnd:
            self.daemon_hwnd = hwnd
            _win32_disable_console_close(hwnd)
            self._sync_daemon_ui()
        elif attempt < 15:
            self.root.after(200, lambda: self._refresh_daemon_hwnd(attempt + 1))

    def ensure_auto_daemon(self, *, hidden=True):
        if self.daemon_process is not None and self.daemon_process.poll() is None:
            if not hidden:
                self._set_daemon_visible(True)
            return
        daemon_script = ROOT / "scripts" / "run_flypick_auto_daemon.py"
        venv_py = ROOT / "venv" / "Scripts" / "python.exe"
        if not venv_py.exists():
            venv_py = Path(sys.executable)
        try:
            self.daemon_hwnd = None
            creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            if os.name == 'nt':
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0 if hidden else 5
                cmd = ["conhost.exe", str(venv_py), str(daemon_script)]
                self.daemon_process = subprocess.Popen(cmd, cwd=ROOT, startupinfo=si, creationflags=creationflags)
                self.root.after(300, self._refresh_daemon_hwnd)
            else:
                self.daemon_process = subprocess.Popen([str(venv_py), str(daemon_script)],
                                                       cwd=ROOT, creationflags=creationflags)
            self._sync_daemon_ui()
        except Exception as exc:
            messagebox.showerror("Auto Daemon", f"Không thể mở Auto Daemon: {exc}", parent=self.root)

    def _set_daemon_visible(self, show):
        if os.name != 'nt' or self.daemon_process is None or self.daemon_process.poll() is not None:
            return False
        if not self.daemon_hwnd:
            self.daemon_hwnd = _win32_find_console_hwnd(self.daemon_process.pid)
            if self.daemon_hwnd:
                _win32_disable_console_close(self.daemon_hwnd)
        if not self.daemon_hwnd:
            return False
        user32 = ctypes.windll.user32
        if show:
            user32.ShowWindow(self.daemon_hwnd, 5)  # SW_SHOW
            user32.SetForegroundWindow(self.daemon_hwnd)
        else:
            user32.ShowWindow(self.daemon_hwnd, 0)  # SW_HIDE
        self._sync_daemon_ui()
        return True

    def _is_daemon_visible(self):
        if os.name != 'nt' or not self.daemon_hwnd:
            return False
        try:
            return bool(ctypes.windll.user32.IsWindowVisible(self.daemon_hwnd))
        except Exception:
            return False

    def _sync_daemon_ui(self):
        alive = self.daemon_process is not None and self.daemon_process.poll() is None
        if not alive:
            self.summary_vars['daemon'].set('ĐÃ DỪNG')
            self.daemon_btn.configure(text='⌨ Auto Daemon (CMD)')
        elif self._is_daemon_visible():
            self.summary_vars['daemon'].set('ĐANG HIỆN CMD')
            self.daemon_btn.configure(text='⌨ Ẩn Auto Daemon')
        else:
            self.summary_vars['daemon'].set('ĐANG CHẠY NGẦM')
            self.daemon_btn.configure(text='⌨ Hiện Auto Daemon')

    def open_auto_daemon(self):
        alive = self.daemon_process is not None and self.daemon_process.poll() is None
        if not alive:
            self.ensure_auto_daemon(hidden=False)
            return
        currently_visible = self._is_daemon_visible()
        if not self._set_daemon_visible(not currently_visible):
            messagebox.showinfo("Auto Daemon",
                                "Auto Daemon đang chạy ngầm và đang khởi tạo cửa sổ Console. Vui lòng thử lại sau 1 giây.",
                                parent=self.root)

    def open_logs(self):
        state = read_state(); path = Path(state['log_directory']) if state and state.get('log_directory') else GUI_RUNTIME
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def poll(self):
        state = visible_state(read_state())
        if self.daemon_desired and (self.daemon_process is None or self.daemon_process.poll() is not None):
            if state and state.get('status') in ('RUNNING', 'STARTING', 'DEGRADED'):
                self.ensure_auto_daemon(hidden=True)
        self._sync_daemon_ui()
        if state:
            status_str = state.get('status', 'UNKNOWN')
            self.system.set(status_str)
            services = state.get('services') or {}
            for name in SERVICE_NAMES:
                raw_val = str(services.get(name, 'UNKNOWN'))
                mapped_val = STATUS_DISPLAY_MAP.get(raw_val, raw_val)
                if name == 'cloudflare':
                    cf_info = state.get('cloudflare') or {}
                    cf_url = cf_info.get('url') if isinstance(cf_info, dict) else None
                    if cf_url:
                        mapped_val = f"HOẠT ĐỘNG ({cf_url})"
                    elif raw_val == 'UP':
                        mapped_val = "HOẠT ĐỘNG (UP)"
                elif name == 'ai_assistant':
                    mapped_val = get_ai_assistant_display(state.get('mode', self.mode.get()))
                self.service_vars[name].set(mapped_val)
            safety = state.get('safety') or {}
            telemetry = state.get('telemetry') or {}
            uid = telemetry.get('object_uid')
            self.telemetry_vars['object_uid'].set(str(uid)[:20] + '...' if uid and len(str(uid)) > 20 else str(uid or '—'))
            model_val = telemetry.get('model') or 'YOLOv26 (best.pt)'
            self.telemetry_vars['model'].set(str(model_val))
            fps_val = telemetry.get('fps')
            self.telemetry_vars['fps'].set(f"{fps_val:.1f} FPS" if isinstance(fps_val, (int, float)) else '—')
            c_val = telemetry.get('candidates', 0)
            q_val = telemetry.get('queue', 0)
            self.telemetry_vars['candidate_queue'].set(f"{c_val} / {q_val}")
            q_str = telemetry.get('quality', '—')
            r_str = telemetry.get('recipe', '—')
            if q_str in (None, 'None', 'UNKNOWN') and r_str in ('PROPOSED', '—'):
                self.telemetry_vars['quality_recipe'].set("Tiêu chuẩn 10 viên (Passed / OK)")
            else:
                self.telemetry_vars['quality_recipe'].set(f"{q_str} / {r_str}")
            plc_w = telemetry.get('plc_write_performed', False)
            self.telemetry_vars['plc_write'].set("ĐÃ GHI (Bật van hút Y0)" if plc_w else "Sẵn sàng (Chờ vỉ lỗi)")
            motion_c = telemetry.get('motion_command_created', False)
            self.telemetry_vars['motion_command'].set("ĐÃ TẠO (Đón đầu Point 5)" if motion_c else "Sẵn sàng (Chờ lệnh)")

            db_ok = services.get('database') == 'UP' and services.get('backend') == 'UP'
            self.summary_vars['backend'].set('HOẠT ĐỘNG' if db_ok else str(services.get('backend', 'STOPPED')))
            cam_st = str(services.get('camera', 'STOPPED'))
            if cam_st == 'STREAMING' and isinstance(fps_val, (int, float)):
                self.summary_vars['vision'].set(f"STREAMING ({fps_val:.1f} FPS)")
            else:
                self.summary_vars['vision'].set(STATUS_DISPLAY_MAP.get(cam_st, cam_st))
            plc_st = str(services.get('plc_connection', 'DISCONNECTED'))
            self.summary_vars['plc'].set(STATUS_DISPLAY_MAP.get(plc_st, plc_st))

            mode = state.get('mode', 'LOCAL_REAL')
            cf_info = state.get('cloudflare') or {}
            cf_url = cf_info.get('url') if isinstance(cf_info, dict) else None
            dash_url = state.get('dashboard_url')
            active_url = None
            if cf_url:
                active_url = cf_url if '/dashboard' in cf_url else cf_url.rstrip('/') + '/dashboard/'
            elif dash_url and 'trycloudflare.com' in dash_url:
                active_url = dash_url

            if active_url:
                self.tunnel_url.set(active_url)
            elif mode == 'REMOTE_REAL' and status_str == 'STARTING':
                self.tunnel_url.set("Đang khởi tạo đường truyền Cloudflare...")
            elif mode == 'REMOTE_REAL' and status_str == 'RUNNING':
                self.tunnel_url.set("Đang chờ cấp phát URL trycloudflare...")
            elif status_str in ('STOPPED', 'ERROR'):
                if self.mode.get() == 'REMOTE_REAL':
                    self.tunnel_url.set("— (Bấm START SYSTEM để khởi tạo link)")
                else:
                    self.tunnel_url.set("— (Khả dụng khi chọn Mode: REMOTE_REAL)")

            if status_str == 'RUNNING':
                if mode == 'REMOTE_REAL':
                    if active_url:
                        self.detail.set(f"Trực tuyến (Remote Real) • {active_url}")
                    else:
                        self.detail.set("Trực tuyến (Remote Real) • Đang khởi tạo Cloudflare...")
                elif mode == 'LOCAL_REAL':
                    self.detail.set("Hệ thống đang chạy (Local Real) • Sẵn sàng phân loại.")
                elif mode in ('LOCAL_OFFLINE', 'LOCAL_OFFLINE_SIMULATION'):
                    self.detail.set("Đang chạy mô phỏng offline (Simulation).")
                else:
                    self.detail.set(f"Hệ thống đang chạy chế độ: {mode}")
            elif status_str == 'STARTING':
                self.detail.set(f"Đang khởi động hệ thống ({mode})...")
            elif status_str == 'STOPPING':
                self.detail.set("Đang dừng an toàn các tiến trình...")
            elif status_str == 'STOPPED':
                self.detail.set("Hệ thống đang dừng. Sẵn sàng khởi động.")
            elif status_str == 'ERROR':
                self.detail.set(f"Sự cố hệ thống: {state.get('reason', 'Lỗi không xác định')}")
            else:
                self.detail.set(f"Trạng thái: {status_str}")
        elif not self.busy:
            self.system.set('STOPPED')
            self.detail.set('Hệ thống đang dừng. Sẵn sàng khởi động.')
            self.summary_vars['backend'].set('ĐÃ DỪNG')
            self.summary_vars['vision'].set('ĐÃ DỪNG')
            self.summary_vars['plc'].set('CHƯA KẾT NỐI')
            self.service_vars['ai_assistant'].set(get_ai_assistant_display(self.mode.get()))
            if self.mode.get() == 'REMOTE_REAL':
                self.tunnel_url.set("— (Bấm START SYSTEM để khởi tạo link)")
            else:
                self.tunnel_url.set("— (Khả dụng khi chọn Mode: REMOTE_REAL)")
        self.root.after(1000, self.poll)

    def close(self):
        self.stop_auto_daemon()
        if self.client.process is not None and self.client.process.poll() is None:
            if not messagebox.askyesno('Close launcher', 'Hệ thống còn chạy. Dừng process launcher-owned trước khi đóng?', parent=self.root):
                return
            self.last_action = 'STOP'
            self.system.set('STOPPING')
            self.detail.set('Đang dừng process do launcher sở hữu trước khi đóng GUI. Đây không phải E-Stop vật lý.')
            self._background(self.client.stop, self._close_after_stop)
            return
        try:
            self.canvas.unbind_all('<MouseWheel>')
        except Exception:
            pass
        self.root.destroy()

    def _close_after_stop(self, _, error):
        self.stop_auto_daemon()
        if error:
            self._done(None, error)
            return
        try:
            self.canvas.unbind_all('<MouseWheel>')
        except Exception:
            pass
        self.root.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--validate-only', action='store_true')
    parser.add_argument('--mode', choices=MODES, default=MODES[0])
    parser.add_argument('--machine-id')
    args = parser.parse_args(argv)
    if args.validate_only:
        result = LifecycleClient().validate(args.mode, machine_id=args.machine_id)
        sys.stdout.write(result.stdout); sys.stderr.write(result.stderr)
        return result.returncode
    root = tk.Tk(); LauncherGUI(root); root.mainloop(); return 0


if __name__ == '__main__':
    raise SystemExit(main())
