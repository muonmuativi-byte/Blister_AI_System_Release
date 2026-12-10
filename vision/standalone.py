"""SIMPLE/FULL Tk presentation of the existing Vision pipeline; AI TEST only."""
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import time
import os
import signal
import sys
import traceback
from uuid import uuid4

from PIL import Image, ImageTk

from vision.standalone_session import SessionConfig, VisionSession
from vision.tracking_offline import CLASS_COLORS, POCKET_LABELS, ROI_COLOR, DETECTION_ROI_COLOR, draw_pockets
from vision.calibration import core as c
from vision.detection_roi import load_roi, validate_roi


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".runtime" / "vision_standalone"
DEFAULTS = dict(
    manifest=str(ROOT / ".runtime/p4_tracking/input/capture-20261016T103044647005Z/sequence.json"),
    calibration=str(ROOT / ".runtime/camera_calibration/reprint/P1-A-20261016-132546/board-plane.json"),
    detection_roi=os.getenv("BLISTER_DETECTION_ROI", str(ROOT / "vision/config/detection_roi_v1.json")),
    model=os.getenv("BLISTER_VISION_MODEL", str(ROOT / "models" / "best.pt")),
    setup_id="P1-A-20261016-132546", serial="22452240")


@contextmanager
def single_owner(path):
    """OS-released lock: another launcher fails before loading model/opening camera."""
    import msvcrt
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("a+b")
    locked = False
    try:
        if not path.stat().st_size:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            locked = True
        except OSError as exc:
            raise RuntimeError("Vision Standalone is already open. Use its window; no second owner started.") from exc
        yield
    finally:
        if locked:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        stream.close()


class VisionApp:
    def __init__(self, root, session=None, *, launcher_managed=False, start_hidden=False):
        self.root, self.session = root, session or VisionSession()
        self.launcher_managed = bool(launcher_managed)
        self.window_visible = not bool(start_hidden)
        self.closing, self.last_packet, self.last_arrival = False, None, None
        self.last_status, self.last_tracks = None, None
        self.selected_track_id = None
        self.logs = deque(maxlen=80)
        self.source = tk.StringVar(value="REPLAY REAL")
        self.view = tk.StringVar(value="FULL")
        self.engineer_mode = tk.BooleanVar(value=False)
        self.confirmed = tk.BooleanVar(value=False)
        self.fields = {k: tk.StringVar(value=v) for k, v in DEFAULTS.items()}
        self.status_text = tk.StringVar(value="SẴN SÀNG • Chưa mở luồng camera")
        self.metrics = tk.StringVar(value="Camera Basler: — FPS  |  Suy luận YOLOv26: — FPS  |  Vỉ đang soi: 0  |  Đã đếm: 0000 vỉ")
        self.frame_text = tk.StringVar(value="Đang chờ luồng hình ảnh trực tiếp từ Camera Basler acA1300-30gm...")
        self.pocket_summary = tk.StringVar(value="KHUNG HÌNH HIỆN TẠI • Chưa có vỉ thuốc trong vùng soi")
        self.op_route_text = tk.StringVar(value="CHỜ VỈ TIẾP THEO...")
        self.op_track_text = tk.StringVar(value="Mã vỉ: —  •  Độ tin cậy: —")
        root.title("BLISTER AI — GIÁM SÁT CAMERA VISION (LIVE)")
        root.geometry("1400x820")
        root.minsize(1020, 680)
        root.configure(bg="#101923")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", background="#172431", foreground="#dbe6ef", font=("Segoe UI", 10))
        style.configure("TButton", padding=(10, 6))
        style.map("TButton", background=[("active", "#285568"), ("disabled", "#273340")])
        style.configure("TEntry", fieldbackground="#233442", foreground="#eef5fa")
        style.configure("TCombobox", fieldbackground="#233442", foreground="#eef5fa")
        style.configure("Treeview", background="#172431", fieldbackground="#172431", rowheight=29)
        style.configure("Treeview.Heading", background="#284354", foreground="#e1f4f6")
        header = ttk.Frame(root, padding=(16, 10))
        header.pack(fill="x")
        ttk.Label(header, text="BLISTER AI", font=("Segoe UI", 19, "bold"), foreground="#4bd8d0").pack(side="left")
        ttk.Label(header, text="   GIÁM SÁT CAMERA BASLER & PHÂN LOẠI YOLOv26", font=("Segoe UI", 11)).pack(side="left")
        if self.launcher_managed:
            ttk.Button(header, text="Thu gọn (Chạy ngầm)", command=self.hide_window).pack(side="right", padx=(8, 0))
        else:
            ttk.Button(header, text="Thoát", command=self.close).pack(side="right", padx=(8, 0))
        self.eng_btn = ttk.Button(header, text="Chế độ Kỹ sư [K]", command=self.toggle_engineer_mode)
        self.eng_btn.pack(side="right", padx=6)
        ttk.Button(header, text="Toàn màn ảnh [V]", command=self.toggle_view).pack(side="right", padx=6)
        self.controls = ttk.Frame(root, padding=(16, 6))
        self.selector = ttk.Combobox(self.controls, textvariable=self.source, values=("REPLAY REAL", "BASLER LIVE"), state="readonly", width=17)
        self.selector.pack(side="left")
        self.start_button = ttk.Button(self.controls, text="▶ Start", command=self.start)
        self.start_button.pack(side="left", padx=8)
        self.stop_button = ttk.Button(self.controls, text="■ Stop", command=self.stop, state="disabled")
        self.stop_button.pack(side="left")
        self.reset_button = ttk.Button(self.controls, text="RESET TRACK ID", command=self.reset_tracking)
        self.reset_button.pack(side="left", padx=(8, 0))
        self.settings_button = ttk.Button(self.controls, text="Setup / files", command=self.toggle_settings)
        self.settings_button.pack(side="left", padx=8)
        ttk.Label(self.controls, textvariable=self.status_text).pack(side="left", padx=15)
        ttk.Button(self.controls, text="Tắt Vision", command=self.close).pack(side="right")
        self.metrics_bar = ttk.Label(root, textvariable=self.metrics, padding=(16, 6), font=("Segoe UI", 11, "bold"), foreground="#bfe8f2")
        self.metrics_bar.pack(fill="x")
        self.config_panel = ttk.Frame(root, padding=(16, 5))
        self.config_widgets = []
        for row, (key, label) in enumerate((("manifest", "Real sequence"), ("model", "YOLO model"), ("calibration", "Direct H"), ("detection_roi", "Detection ROI"))):
            ttk.Label(self.config_panel, text=label, width=13).grid(row=row, column=0, sticky="w")
            entry = ttk.Entry(self.config_panel, textvariable=self.fields[key])
            entry.grid(row=row, column=1, sticky="ew", padx=6, pady=2)
            button = ttk.Button(self.config_panel, text="Browse", command=lambda k=key: self.browse(k))
            button.grid(row=row, column=2)
            self.config_widgets.extend((entry, button))
        self.config_panel.columnconfigure(1, weight=1)
        setup = ttk.Frame(self.config_panel)
        setup.grid(row=4, column=0, columnspan=3, sticky="ew", pady=4)
        for key, width in (("setup_id", 29), ("serial", 12)):
            ttk.Label(setup, text=key+" ").pack(side="left")
            entry = ttk.Entry(setup, textvariable=self.fields[key], width=width)
            entry.pack(side="left", padx=(0, 10))
            self.config_widgets.append(entry)
        check = ttk.Checkbutton(setup, variable=self.confirmed,
                                text="LIVE: camera released; same focus / plane / setup confirmed")
        check.pack(side="left")
        self.config_widgets.append(check)
        self.model_text = tk.StringVar(value="Model not inspected • choose local best.pt; V0 or five-class V1")
        ttk.Label(self.config_panel, textvariable=self.model_text, wraplength=1150, justify="left").grid(
            row=5, column=0, columnspan=3, sticky="w", pady=4)
        roi_editor = ttk.Frame(self.config_panel)
        roi_editor.grid(row=6, column=0, columnspan=3, sticky="ew")
        self.roi_bounds = [tk.StringVar() for _ in range(4)]
        for label, var in zip(("Left u", "Top v", "Right u", "Bottom v"), self.roi_bounds):
            ttk.Label(roi_editor, text=label).pack(side="left")
            entry = ttk.Entry(roi_editor, textvariable=var, width=6)
            entry.pack(side="left", padx=5)
            self.config_widgets.append(entry)
        for label, command in (("Load ROI", self.load_detection_roi), ("Save new ROI revision", self.save_detection_roi)):
            button = ttk.Button(roi_editor, text=label, command=command)
            button.pack(side="left", padx=4)
            self.config_widgets.append(button)
        self.roi_note = tk.StringVar(value="Original pixels 1280x960; calibration ROI unchanged")
        ttk.Label(self.config_panel, textvariable=self.roi_note, foreground="#ffc477").grid(row=7, column=0, columnspan=3, sticky="w")
        self.body = ttk.Frame(root, padding=(16, 4))
        self.body.pack(fill="both", expand=True)
        preview = ttk.Frame(self.body)
        preview.pack(side="left", fill="both", expand=True)
        ttk.Label(preview, textvariable=self.frame_text, foreground="#79d7e3").pack(fill="x", pady=(0, 3))
        ttk.Label(preview, textvariable=self.pocket_summary, font=("Segoe UI", 11, "bold")).pack(fill="x")
        legend = ttk.Frame(preview)
        legend.pack(fill="x", pady=(3, 5))
        for name, text in [("pocket_ok", "■ Viên Đạt (OK)"), ("pocket_empty", "■ Viên Thiếu (EMPTY)"),
                           ("pocket_wrong", "■ Viên Sai (WRONG)"), ("blister_full", "■ Vỉ Đủ (FULL)"),
                           ("blister_partial", "■ Vỉ Vỡ (PARTIAL)")]:
            ttk.Label(legend, text=text, foreground=CLASS_COLORS[name]).pack(side="left", padx=(0, 10))
        ttk.Label(legend, text="─ CAL ROI", foreground=ROI_COLOR).pack(side="left", padx=(0, 8))
        ttk.Label(legend, text="─ DET ROI", foreground=DETECTION_ROI_COLOR).pack(side="left")
        self.canvas = tk.Canvas(preview, bg="#090f16", highlightthickness=1, highlightbackground="#253b4f")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda event: self.draw())
        self.side = ttk.Frame(self.body, padding=(14, 6), width=350)
        self.side.pack(side="right", fill="y")
        self.side.pack_propagate(False)
        ttk.Label(self.side, text="PHÂN LOẠI VỈ HIỆN TẠI", foreground="#4bd8d0", font=("Segoe UI", 12, "bold")).pack(anchor="w", pady=(0, 6))
        self.op_route_label = tk.Label(self.side, textvariable=self.op_route_text, bg="#1d2f40", fg="#dbe6ef",
                                       font=("Segoe UI", 12, "bold"), pady=12, padx=10, wraplength=310, justify="center",
                                       relief="ridge", bd=1)
        self.op_route_label.pack(fill="x", pady=(0, 10))
        ttk.Label(self.side, textvariable=self.op_track_text, foreground="#9ec5db", font=("Segoe UI", 10)).pack(anchor="w", pady=(0, 8))
        ttk.Label(self.side, text="CHI TIẾT TÚI THUỐC TRÊN VỈ", font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(2, 4))
        self.pocket_labels = {}
        vi_pocket_titles = {"pocket_ok": "Viên Đạt (OK)", "pocket_empty": "Viên Thiếu (EMPTY)", "pocket_wrong": "Viên Sai (WRONG)"}
        for name in POCKET_LABELS:
            label = ttk.Label(self.side, text=f"{vi_pocket_titles[name]}: —",
                              foreground=CLASS_COLORS[name], font=("Segoe UI", 12, "bold"))
            label.pack(anchor="w", pady=3)
            self.pocket_labels[name] = label
        ttk.Separator(self.side).pack(fill="x", pady=10)
        ttk.Label(self.side, text="THÔNG TIN THIẾT BỊ & MÔ HÌNH", foreground="#79d7e3", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(self.side, text="Camera: Basler GigE acA1300-30gm (1280×960)\nPLC: Mitsubishi CPU Q04UDEH\nMô hình AI: YOLOv26 (best.pt)", justify="left").pack(anchor="w", pady=4)
        self.health = ttk.Label(self.side, text="Camera: SẴN SÀNG\nMô hình: best.pt", wraplength=320)
        self.health.pack(anchor="w", pady=4)
        self.eng_panel = ttk.Frame(self.side)
        ttk.Separator(self.eng_panel).pack(fill="x", pady=8)
        ttk.Label(self.eng_panel, text="KỸ THUẬT • SELECT TRACK", foreground="#ffc477", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.table = ttk.Treeview(self.eng_panel, columns=("id", "state", "roi"), show="headings", height=2, selectmode="browse")
        for name, width in (("id", 83), ("state", 112), ("roi", 62)):
            self.table.heading(name, text="CAL ROI" if name == "roi" else name.upper())
            self.table.column(name, width=width, stretch=False)
        self.table.pack(fill="x", pady=4)
        self.table.bind("<<TreeviewSelect>>", self.select_track)
        self.details = ttk.Label(self.eng_panel, text="No observed track", wraplength=320, justify="left", font=("Segoe UI", 9))
        self.details.pack(anchor="w", pady=4)
        self.contract_text = ttk.Label(self.eng_panel, text="", wraplength=320, foreground="#ffc477", font=("Segoe UI", 9))
        self.contract_text.pack(anchor="w")
        self.pocket_text = ttk.Label(self.eng_panel, text="", wraplength=320, justify="left", font=("Segoe UI", 9))
        self.pocket_text.pack(anchor="w")
        self.timeline = tk.Text(root, height=3, bg="#101923", fg="#91a9bb", font=("Consolas", 9), relief="flat", state="disabled")
        if not self.launcher_managed:
            self.controls.pack(fill="x", after=header)
        root.protocol("WM_DELETE_WINDOW", self.on_window_close)
        root.bind("<Key-v>", lambda event: self.toggle_view() if not isinstance(event.widget, ttk.Entry) else None)
        root.bind("<Key-k>", lambda event: self.toggle_engineer_mode() if not isinstance(event.widget, ttk.Entry) else None)
        self.log("Idle. REPLAY REAL opens saved BMPs; BASLER LIVE requires explicit Start and confirmation.")
        self.load_detection_roi(show_error=False)
        if start_hidden:
            root.withdraw()
        self.root.after(40, self.poll)

    def browse(self, key):
        if self.session.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Select "+key,
                                         filetypes=[("Model" if key == "model" else "JSON", "*.pt" if key == "model" else "*.json")])
        if path:
            self.fields[key].set(path)
            if key == "model":
                self.session.inspect_model(path)
                self.clear_observations()
            elif key == "detection_roi":
                self.load_detection_roi()

    def load_detection_roi(self, show_error=True):
        if self.session.busy:
            return
        try:
            roi = load_roi(self.fields["detection_roi"].get(), self.fields["setup_id"].get())
            for var, value in zip(self.roi_bounds, roi["bounds_xyxy_px"]):
                var.set(str(value))
            self.roi_note.set(f"{roi['revision']} • {roi['approval_status']} • original 1280×960 pixels • CENTER gate, not PICK ROI")
        except Exception as exc:
            self.roi_note.set(str(exc))
            if show_error:
                messagebox.showerror("Detection ROI", str(exc), parent=self.root)

    def save_detection_roi(self):
        if self.session.busy:
            return
        try:
            roi = load_roi(self.fields["detection_roi"].get(), self.fields["setup_id"].get())
            roi.update(parent_revision=roi["revision"], revision=str(uuid4()),
                       bounds_xyxy_px=[int(v.get()) for v in self.roi_bounds],
                       source="OPERATOR_ORIGINAL_PIXEL_BOUNDS", approval_status="OPERATOR_EDITED_NOT_ACCEPTED")
            roi = validate_roi(roi, self.fields["setup_id"].get())
            path = RUNTIME / "roi-configs" / (roi["revision"]+".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            c.write_json(path, roi)
            self.fields["detection_roi"].set(str(path))
            self.load_detection_roi()
            self.clear_observations()
            self.log("Saved separate Detection ROI revision; calibration unchanged: "+str(path))
        except Exception as exc:
            messagebox.showerror("Detection ROI not saved", str(exc), parent=self.root)

    def clear_observations(self):
        self.last_packet, self.last_arrival, self.last_tracks = None, None, None
        self.table.delete(*self.table.get_children())
        self.details.configure(text="No current observed track")
        self.pocket_text.configure(text="")
        self.update_pocket_panel()
        self.metrics.set("Capture FPS — | Inference FPS — | Detections — | Tracks —")
        self.frame_text.set("No current frame")
        self.draw()

    def log(self, text):
        self.logs.append(datetime.now().strftime("%H:%M:%S")+"  "+text)
        self.timeline.configure(state="normal")
        self.timeline.delete("1.0", "end")
        self.timeline.insert("end", "\n".join(self.logs))
        self.timeline.see("end")
        self.timeline.configure(state="disabled")

    def start(self, *, show_error=True):
        try:
            roi = load_roi(self.fields["detection_roi"].get(), self.fields["setup_id"].get())
            if roi["bounds_xyxy_px"] != [int(v.get()) for v in self.roi_bounds]:
                raise ValueError("Unsaved Detection ROI edits: Save new ROI revision before Start")
            config = SessionConfig(source=self.source.get(), output_root=str(RUNTIME / "sessions"),
                                   live_confirmed=self.confirmed.get(), **{k: v.get().strip() for k, v in self.fields.items()})
            self.session.start(config)
            self.pocket_text.configure(text="")
            self.config_panel.pack_forget()
            self.last_packet, self.last_arrival, self.last_tracks = None, None, None
            self.update_pocket_panel()
            self.table.delete(*self.table.get_children())
            self.details.configure(text="Waiting for first observed frame")
            self.frame_text.set("Waiting for source / model • no current frame")
            self.metrics.set("Capture FPS — | Inference FPS — | Detections — | Tracks —")
            self.draw()
            self.log("Start requested: "+config.source)
            return True
        except Exception as exc:
            self.log(str(exc))
            if show_error:
                messagebox.showerror("Cannot start Vision", str(exc), parent=self.root)
            return False

    def auto_start_live(self):
        """Select BASLER LIVE and start this GUI's existing VisionSession once."""
        self.source.set("BASLER LIVE")
        self.confirmed.set(True)
        self.log("Launcher GUI auto-live requested; using this window's single VisionSession.")
        if not self.start(show_error=False):
            self.close(reason="AUTO_LIVE_START_FAILED")

    def auto_start_replay(self):
        """Select REPLAY REAL and start this GUI's existing VisionSession once."""
        self.source.set("REPLAY REAL")
        self.confirmed.set(True)
        self.log("Launcher GUI auto-replay requested; using this window's single VisionSession.")
        if not self.start(show_error=False):
            self.close(reason="AUTO_REPLAY_START_FAILED")

    def stop(self):
        self.session.stop()

    def reset_tracking(self):
        try:
            event = self.session.reset_tracking(RUNTIME / "resets")
        except Exception as exc:
            self.log("RESET FAILED: "+str(exc))
            messagebox.showerror("RESET TRACK ID", str(exc), parent=self.root)
            return
        self.last_packet, self.last_arrival, self.last_tracks = None, None, None
        self.table.delete(*self.table.get_children())
        self.details.configure(text="No active/lost tracks • ID counter 0000")
        self.pocket_text.configure(text="")
        self.update_pocket_panel()
        self.frame_text.set("RESET • no current frame • next detection after Start: T00001")
        self.metrics.set("Capture FPS — | Inference FPS — | Det/frame 0000 | Active 0000 | New 0000 | Lost 0000 | Expired 0000")
        self.draw()
        self.log(f"RESET OK • {event['timestamp_utc']} • {event['reason']} • generation {event['tracking_generation']}")

    def toggle_engineer_mode(self):
        enabled = not self.engineer_mode.get()
        self.engineer_mode.set(enabled)
        if enabled:
            self.eng_btn.configure(text="Ẩn Kỹ sư [K]")
            if self.view.get() == "FULL":
                if self.launcher_managed and not self.controls.winfo_manager():
                    self.controls.pack(fill="x", before=self.metrics_bar)
                if not self.eng_panel.winfo_manager():
                    self.eng_panel.pack(fill="x", pady=(6, 0))
                if not self.timeline.winfo_manager():
                    self.timeline.pack(side="bottom", fill="x", padx=16, pady=4, before=self.body)
        else:
            self.eng_btn.configure(text="Chế độ Kỹ sư [K]")
            self.config_panel.pack_forget()
            if self.launcher_managed:
                self.controls.pack_forget()
            self.eng_panel.pack_forget()
            self.timeline.pack_forget()
        self.log("Engineer mode " + ("ON" if enabled else "OFF"))

    def toggle_view(self):
        if self.view.get() == "FULL":
            self.view.set("SIMPLE")
            self.config_panel.pack_forget()
            self.side.pack_forget()
            self.timeline.pack_forget()
        else:
            self.view.set("FULL")
            self.side.pack(side="right", fill="y")
            if self.engineer_mode.get():
                if self.launcher_managed and not self.controls.winfo_manager():
                    self.controls.pack(fill="x", before=self.metrics_bar)
                if not self.eng_panel.winfo_manager():
                    self.eng_panel.pack(fill="x", pady=(6, 0))
                if not self.timeline.winfo_manager():
                    self.timeline.pack(side="bottom", fill="x", padx=16, pady=4, before=self.body)
        self.log("View "+self.view.get()+"; same running session")

    def hide_window(self):
        self.window_visible = False
        self.root.withdraw()
        self.log("Window hidden; Camera & AI continue running in background.")

    def show_window(self):
        self.window_visible = True
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()
        self.update_pocket_panel()
        self.root.after(20, self.draw)

    def on_window_close(self):
        if self.launcher_managed:
            self.hide_window()
        else:
            self.close()

    def toggle_settings(self):
        if self.config_panel.winfo_manager():
            self.config_panel.pack_forget()
        else:
            self.config_panel.pack(fill="x", before=self.body)

    def select_track(self, event=None):
        selection = self.table.selection()
        if selection:
            self.selected_track_id = selection[0]
            self.update_pocket_panel()

    def update_pocket_panel(self):
        """Only present a selected track's current observation, never pooled/history counts."""
        snap = self.last_packet[1] if self.last_packet else {}
        active = snap.get("active_tracks", [])
        track = next((t for t in active if t["track_id"] == self.selected_track_id), None)
        if track is None:
            track = next((t for t in active if t["state"] != "LOST"), None)
            self.selected_track_id = track["track_id"] if track else None
        observed = track is not None and track["state"] != "LOST"
        counts = track.get("pocket_counts") if observed else None
        vi_pocket_titles = {"pocket_ok": "Viên Đạt (OK)", "pocket_empty": "Viên Thiếu (EMPTY)", "pocket_wrong": "Viên Sai (WRONG)"}
        for name, label in self.pocket_labels.items():
            value = counts.get(name, "—") if counts is not None else "—"
            label.configure(text=f"{vi_pocket_titles[name]}: {value}")
        prefix = f"VỈ HIỆN TẠI • {self.selected_track_id or 'Chưa có vỉ trong vùng soi'}"
        if counts is not None:
            self.pocket_summary.set(
                f"{prefix}  |  Đạt: {counts.get('pocket_ok', 0)}  |  Thiếu: {counts.get('pocket_empty', 0)}  |  Sai: {counts.get('pocket_wrong', 0)}"
            )
        else:
            self.pocket_summary.set(prefix + (" • Không có dữ liệu túi (V0)" if observed and "pockets" not in snap else ""))
        if observed:
            confidence = next((d["detection"]["confidence"] for d in snap.get("detections", [])
                               if d["track_id"] == track["track_id"]), None)
            conf = f"{confidence:.3f}" if confidence is not None else "N/A"
            conf_pct = f"{confidence * 100:.1f}%" if confidence is not None else "—"
            mm, px = track["board_projection_mm"], track["center_px"]
            self.op_track_text.set(f"Mã vỉ: {track['track_id']}  •  Tin cậy: {conf_pct}  •  Tâm: ({px[0]:.0f}, {px[1]:.0f}) px")
            if counts is not None:
                ok_cnt = int(counts.get("pocket_ok", 0) or 0)
                empty_cnt = int(counts.get("pocket_empty", 0) or 0)
                wrong_cnt = int(counts.get("pocket_wrong", 0) or 0)
                total_pockets = ok_cnt + empty_cnt + wrong_cnt
                cls_name = track.get("class_name")
                if wrong_cnt > 0:
                    self.op_route_text.set("SAI MẪU → XẢ BOX 2")
                    self.op_route_label.configure(fg="#FF453A", bg="#38161a")
                elif cls_name == "blister_partial" or (total_pockets < 10 and empty_cnt == 0):
                    self.op_route_text.set("VỈ VỠ / HỎNG → XẢ BOX 3")
                    self.op_route_label.configure(fg="#FF8A24", bg="#362312")
                elif empty_cnt > 0:
                    self.op_route_text.set("THIẾU VIÊN → XẢ BOX 1")
                    self.op_route_label.configure(fg="#FFC107", bg="#332b11")
                elif cls_name == "blister_full" and ok_cnt == 10:
                    self.op_route_text.set("ĐẠT CHUẨN → ĐI THẲNG (OK)")
                    self.op_route_label.configure(fg="#20C65A", bg="#123121")
                else:
                    self.op_route_text.set("KHÔNG ĐẠT → XẢ BOX 3")
                    self.op_route_label.configure(fg="#FF8A24", bg="#362312")
            else:
                self.op_route_text.set("ĐANG NHẬN DIỆN VỈ...")
                self.op_route_label.configure(fg="#4bd8d0", bg="#1d2f40")
            self.details.configure(text=f"{track['track_id']} • {track.get('class_name')} • conf {conf}\n"
                                   + f"px ({px[0]:.2f}, {px[1]:.2f})"
                                   + (f"\nBOARD~ ({mm[0]:.3f}, {mm[1]:.3f}) mm" if mm else "\nBOARD unavailable • NOT PICK"))
            if "detection_roi_status" in track:
                self.details.configure(text=self.details.cget("text")+f"\nDET ROI {track['detection_roi_status']} • CAL ROI {track['roi_decision']}")
        else:
            self.op_route_text.set("CHỜ VỈ TIẾP THEO...")
            self.op_route_label.configure(fg="#dbe6ef", bg="#1d2f40")
            self.op_track_text.set("Mã vỉ: —  •  Độ tin cậy: —")
            self.details.configure(text=f"{self.selected_track_id or 'No track'} • No current observation")
        obj = next((o for o in snap.get("objects", []) if o["track_id"] == self.selected_track_id), None)
        self.contract_text.configure(text=(f"UID: {obj['object_uid']}\n{obj['state']} / UNKNOWN • HANDOFF BLOCKED" if obj else ""))
        if snap:
            owners = snap.get("pocket_ownership_counts", {})
            # Counter serialization omits zero buckets. V0 has no ownership evidence.
            absent = 0 if "pocket_ownership_counts" in snap else "—"
            linked = sum(counts.values()) if counts is not None else "—"
            self.pocket_text.configure(text=f"Total linked pockets (selected): {linked}\n"
                                       + f"Frame-wide Unassigned: {owners.get('UNASSIGNED', absent)} | Ambiguous: {owners.get('AMBIGUOUS', absent)}\n"
                                       + f"Frame-wide unlinked: {snap.get('unlinked_pockets', '—')}\n"
                                       + "Expected pockets: TBD\nQuality status: NOT_EVALUATED")
        else:
            self.pocket_text.configure(text="")

    def draw(self):
        if not self.window_visible:
            return
        self.canvas.delete("all")
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if self.last_packet is None:
            self.canvas.create_text(w/2, h/2, text="CAMERA BASLER acA1300-30gm\nĐang chờ khung hình trực tiếp từ hệ thống...", fill="#91a9bb", font=("Segoe UI", 16), justify="center")
            return
        bgr = self.last_packet[0]
        scale = min(w/1280, h/960)
        if scale <= 0:
            return
        display = c.cv2.resize(bgr, (max(1, int(1280*scale)), max(1, int(960*scale))))
        draw_pockets(display, self.last_packet[1], scale)
        image = Image.fromarray(display[:, :, ::-1])
        self.photo = ImageTk.PhotoImage(image)
        self.canvas.create_image(w/2, h/2, image=self.photo)

    def poll(self):
        packet = self.session.take_latest()
        if packet is not None:
            self.last_packet, self.last_arrival = packet, time.monotonic()
            _, snap = packet
            active = snap["active_tracks"]
            fps = "N/A" if snap["capture_fps"] is None else f"{snap['capture_fps']:.2f}"
            totals = snap["totals"]
            self.metrics.set(f"Camera Basler: {fps} FPS  |  Suy luận YOLOv26: {snap['inference_fps']:.1f} FPS ({snap['inference_ms']:.0f} ms)  |  Vỉ đang soi: {len(active)}  |  Đã đếm: {totals['new_tracks']:04d} vỉ")
            if self.window_visible:
                self.table.delete(*self.table.get_children())
                for track in active:
                    self.table.insert("", "end", iid=track["track_id"], values=(track["track_id"], track["state"], track["roi_decision"]))
                self.update_pocket_panel()
                if self.selected_track_id:
                    self.table.selection_set(self.selected_track_id)
            tracks = tuple((t["track_id"], t["state"], t["roi_decision"]) for t in active)
            if tracks != self.last_tracks:
                self.log(f"Frame {snap['frame_id']}: {tracks or 'no active tracks'}")
                self.last_tracks = tracks
            self.draw()
        status, busy = self.session.status(), self.session.busy
        info = status.get("model_info")
        if info:
            self.model_text.set(f"{info['path']}\n{info['profile']} | task={info['task']} | classes={info['class_count']} | "
                                + ", ".join(f"{i}={n}" for i, n in info['names'].items())
                                + f"\nSHA256 {info['sha256']} | train version={info['version'] or 'UNKNOWN'} | dataset UNVERIFIED")
        else:
            self.model_text.set("Model not inspected / unavailable • choose best.pt or Start to inspect")
        self.start_button.configure(state="disabled" if busy or self.closing else "normal")
        self.stop_button.configure(state="normal" if busy and not self.closing else "disabled")
        self.reset_button.configure(state="normal" if not busy and not self.closing
                                    and status["state"] in ("IDLE", "STOPPED", "COMPLETED") else "disabled")
        self.settings_button.configure(state="disabled" if busy else "normal")
        self.selector.configure(state="disabled" if busy else "readonly")
        for widget in self.config_widgets:
            widget.configure(state="disabled" if busy else "normal")
        self.status_text.set(status["state"]+" • "+status["message"])
        current_status = (status["state"], status["message"])
        if current_status != self.last_status:
            self.log(" • ".join(current_status))
            if status["state"] in ("COMPLETED", "STOPPED", "ERROR") and status["output"]:
                self.log("History: "+status["output"])
            self.last_status = current_status
        if self.last_packet:
            snap = self.last_packet[1]
            age = time.monotonic()-self.last_arrival
            state = "LỊCH SỬ" if not busy else ("CHỜ CẬP NHẬT" if age > 2 else snap["source"])
            self.frame_text.set(f"{state} • Frame: {snap['frame_id']} • Đã xử lý: {snap['totals']['frames']} khung hình")
            model = snap.get("model_info", {})
            self.health.configure(text=f"Mô hình AI: {Path(model.get('path', 'best.pt')).name}\nTrạng thái: {'Đang truyền trực tiếp (STREAMING)' if busy and age <= 2 else 'Chờ tín hiệu'}")
        else:
            self.health.configure(text="Camera: CHỜ KẾT NỐI\nMô hình AI: " + ("Đang nạp..." if busy else "SẴN SÀNG"))
        if self.closing and not busy:
            self.root.destroy()
            return

        # Check for remote reset request from Web SCADA
        reset_req = RUNTIME / "reset_track.request"
        if reset_req.is_file():
            try:
                reset_req.unlink(missing_ok=True)
                if self.session.busy:
                    self.session.request_tracker_reset()
                    self.table.delete(*self.table.get_children())
                    self.details.configure(text="Track reset requested via SCADA • Next: T00001")
                    self.log("SCADA OPERATOR RESET TRACK ID • Next: T00001")
                else:
                    self.reset_tracking()
            except Exception as exc:
                self.log(f"SCADA RESET TRIGGER ERROR: {exc}")

        self.root.after(40, self.poll)

    def close(self, reason="OPERATOR_WINDOW_CLOSE"):
        if self.closing:
            return
        self.closing = True
        self.session.stop()
        self.log(f"Exit requested ({reason}); waiting for worker cleanup. No forced camera termination.")


def main(*, auto_start_live=False, auto_start_replay=False, stop_request_path=None,
         start_hidden=False, show_request_path=None):
    root, runtime = None, None
    try:
        with single_owner(RUNTIME / "owner.lock"):
            from vision.canonical_runtime import CanonicalRuntime
            runtime = CanonicalRuntime(routine_publish_interval_seconds=0.05)
            root = tk.Tk()
            launcher_managed = bool(stop_request_path or show_request_path)
            app = VisionApp(root, session=VisionSession(snapshot_sink=runtime, replay_loop=auto_start_replay),
                            launcher_managed=launcher_managed, start_hidden=start_hidden)

            def callback_error(exc_type, exc_value, exc_traceback):
                traceback.print_exception(exc_type, exc_value, exc_traceback, file=sys.stderr)
                app.log(f"GUI CALLBACK ERROR: {exc_type.__name__}: {exc_value}")
                app.close(reason="GUI_CALLBACK_ERROR")

            root.report_callback_exception = callback_error

            def watch_launcher_stop():
                if stop_request_path and Path(stop_request_path).is_file():
                    app.close(reason="LAUNCHER_STOP_REQUEST")
                    return
                if show_request_path:
                    show_file = Path(show_request_path)
                    if show_file.is_file():
                        action = "SHOW"
                        try:
                            action = show_file.read_text(encoding="utf-8", errors="ignore").strip().upper() or "SHOW"
                            show_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if action == "HIDE":
                            app.hide_window()
                        else:
                            app.show_window()
                if not app.closing:
                    root.after(200, watch_launcher_stop)

            if stop_request_path or show_request_path:
                root.after(200, watch_launcher_stop)
            if auto_start_live:
                print(f"VISION GUI AUTO-LIVE • pid={os.getpid()} python={sys.executable}", flush=True)
                root.after(100, app.auto_start_live)
            elif auto_start_replay:
                print(f"VISION GUI AUTO-REPLAY • pid={os.getpid()} python={sys.executable}", flush=True)
                root.after(100, app.auto_start_replay)
            try:
                root.mainloop()
            finally:
                app.session.stop()
                if app.session.thread is not None:
                    app.session.thread.join()
                runtime.close()
        return 0
    except Exception as exc:
        if runtime is not None:
            runtime.close()
        if root is None:
            root = tk.Tk()
            root.withdraw()
        messagebox.showerror("Vision Standalone", str(exc), parent=root)
        root.destroy()
        return 1


def run_headless_replay(*, stop_request_path=None, loop=True):
    """Run the existing VisionSession/canonical owner with REPLAY REAL without a GUI."""
    runtime = session = None
    stopping = False
    started = time.monotonic()

    def milestone(message):
        print(f"VISION STARTUP +{time.monotonic()-started:.3f}s • {message}", flush=True)

    def request_stop(*_):
        nonlocal stopping
        stopping = True
        if session is not None:
            session.stop()

    previous = {}
    for name in (signal.SIGINT, signal.SIGTERM):
        previous[name] = signal.signal(name, request_stop)
    try:
        milestone(f"pid={os.getpid()} python={sys.executable} (HEADLESS REPLAY)")
        milestone(f"model={DEFAULTS['model']} roi={DEFAULTS['detection_roi']}")
        with single_owner(RUNTIME / "owner.lock"):
            milestone("camera/canonical owner lock acquired")
            from vision.canonical_runtime import CanonicalRuntime
            runtime = CanonicalRuntime(routine_publish_interval_seconds=0.05)
            milestone("canonical runtime created; snapshot sink attached")
            session = VisionSession(snapshot_sink=runtime, replay_loop=loop)
            config = SessionConfig(source="REPLAY REAL", output_root=str(RUNTIME / "sessions"),
                                   live_confirmed=False, **DEFAULTS)
            milestone(f"VisionSession configured source={config.source} manifest={Path(config.manifest).name}")
            session.start(config)
            last = None
            while session.busy:
                if stop_request_path and Path(stop_request_path).is_file() and not stopping:
                    stopping = True
                    print("VISION STOP REQUESTED • launcher session request received", flush=True)
                    session.stop()
                status = session.status()
                current = (status.get("state"), status.get("message"))
                if current != last:
                    print(f"VISION +{time.monotonic()-started:.3f}s • " + " • ".join(str(value) for value in current), flush=True)
                    last = current
                time.sleep(.2)
            status = session.status()
            milestone(f"worker exited state={status.get('state')}")
            if stopping and status.get("state") in ("STOPPED", "COMPLETED"):
                return 0
            if status.get("state") == "ERROR":
                print("VISION ERROR • " + status.get("message", "unknown"), flush=True)
                return 1
            return 0 if stopping else 1
    except Exception as exc:
        print(f"VISION START FAILED • {type(exc).__name__}: {exc}", flush=True)
        return 1
    finally:
        if session is not None:
            session.stop()
            if session.thread is not None:
                session.thread.join(timeout=15)
        if runtime is not None:
            runtime.close()
        for name, handler in previous.items():
            signal.signal(name, handler)


def run_headless_basler_live(*, stop_request_path=None):
    """Run the existing VisionSession/canonical owner without a second UI.

    The caller has already supplied the explicit command-line confirmation.
    This function owns the same lock, camera adapter, model and canonical sink
    as the standalone UI; it does not create another Vision implementation.
    """
    runtime = session = None
    stopping = False
    started = time.monotonic()

    def milestone(message):
        print(f"VISION STARTUP +{time.monotonic()-started:.3f}s • {message}", flush=True)

    def request_stop(*_):
        nonlocal stopping
        stopping = True
        if session is not None:
            session.stop()

    previous = {}
    for name in (signal.SIGINT, signal.SIGTERM):
        previous[name] = signal.signal(name, request_stop)
    try:
        milestone(f"pid={os.getpid()} python={sys.executable}")
        milestone(f"model={DEFAULTS['model']} roi={DEFAULTS['detection_roi']}")
        with single_owner(RUNTIME / "owner.lock"):
            milestone("camera/canonical owner lock acquired")
            from vision.canonical_runtime import CanonicalRuntime
            runtime = CanonicalRuntime(routine_publish_interval_seconds=0.05)
            milestone("canonical runtime created; PLC read worker started")
            session = VisionSession(snapshot_sink=runtime)
            config = SessionConfig(source="BASLER LIVE", output_root=str(RUNTIME / "sessions"),
                                   live_confirmed=True, **DEFAULTS)
            milestone(f"VisionSession configured source={config.source} serial={config.serial}")
            session.start(config)
            last = None
            while session.busy:
                if stop_request_path and Path(stop_request_path).is_file() and not stopping:
                    stopping = True
                    print("VISION STOP REQUESTED • launcher session request received", flush=True)
                    session.stop()
                status = session.status()
                current = (status.get("state"), status.get("message"))
                if current != last:
                    print(f"VISION +{time.monotonic()-started:.3f}s • " + " • ".join(str(value) for value in current), flush=True)
                    last = current
                time.sleep(.2)
            status = session.status()
            milestone(f"worker exited state={status.get('state')}")
            if stopping and status.get("state") in ("STOPPED", "COMPLETED"):
                return 0
            if status.get("state") == "ERROR":
                print("VISION ERROR • " + status.get("message", "unknown"), flush=True)
                return 1
            return 0 if stopping else 1
    except Exception as exc:
        print(f"VISION START FAILED • {type(exc).__name__}: {exc}", flush=True)
        return 1
    finally:
        if session is not None:
            session.stop()
            if session.thread is not None:
                session.thread.join(timeout=15)
        if runtime is not None:
            runtime.close()
        for name, handler in previous.items():
            signal.signal(name, handler)
