"""Offline collection of independent measurements; no prediction fills measured X/Y."""
import base64
import csv
from datetime import datetime, timezone
from pathlib import Path

from . import core as c


HEADER = ["u", "v", "x_mm", "y_mm"]


def read_template(path=None):
    if path is None:
        return [[""] * 4 for _ in range(6)]
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    if not rows or rows[0] != HEADER or len(rows) != 7 or any(len(r) != 4 for r in rows[1:]):
        raise ValueError("Point picker requires header u,v,x_mm,y_mm and exactly six rows (blanks allowed)")
    return rows[1:]


def canvas_to_pixel(x, y, displayed_size, original_size):
    width, height = displayed_size
    ow, oh = c.image_size(original_size)
    if not (width > 0 and height > 0 and 0 <= x < width and 0 <= y < height):
        raise ValueError("Click inside the image, not the canvas margin")
    return [min(x * ow / width, ow - 1), min(y * oh / height, oh - 1)]


def load_inputs(calibration, image_path, setup_id, expected_size, template=None):
    model = c.load_model(calibration, "plane")
    if list(c.image_size(expected_size)) != model["image_size_px"] or setup_id != model["setup_id"]:
        raise ValueError("IMAGE_SIZE_OR_SETUP_MISMATCH")
    image = c.read_image(image_path, expected_size)
    image_hash = c.digest(image_path)
    used = [model.get("reference_image", {}).get("sha256")]
    used += [r.get("sha256") for r in (model.get("lens") or {}).get("images", [])]
    if image_hash in used:
        raise ValueError("Use a separate validation image, not an image used for fitting")
    return model, image, image_hash, read_template(template)


def check_rows(model, rows):
    if len(rows) != 6 or any(len(r) != 4 or any(str(v).strip() == "" for v in r) for r in rows):
        raise ValueError("Enter all six pixel pairs and independently measured X/Y pairs; blanks are not zero")
    values = c.np.asarray(rows, dtype=float)
    raw, mm = c.in_image(values[:, :2], model["image_size_px"]), c.points(values[:, 2:], 6)
    if len(c.np.unique(raw, axis=0)) != 6 or len(c.np.unique(mm, axis=0)) != 6:
        raise ValueError("Use six distinct physical marks and pixels")
    ref = c.points(model["reference_mm"])
    if c.np.any(c.np.min(c.np.linalg.norm(mm[:, None] - ref[None, :], axis=2), axis=1) < 1e-6):
        raise ValueError("Independent marks must differ from the fitted checkerboard corners")
    corrected = c.undistort(raw, model["lens"])
    c.hull(mm)
    if not c.inside(corrected, model["roi_undistorted_px"]).all():
        raise ValueError("Control outside calibration ROI")
    coverage = c.cv2.contourArea(c.hull(corrected)) / c.cv2.contourArea(c.hull(model["roi_undistorted_px"]))
    if coverage < .5:
        raise ValueError("Controls cover <50% of calibration region; spread marks toward the boundaries")
    return values.tolist(), float(coverage)


def save_controls(destination, calibration_path, image_path, model, image_hash, rows, evidence):
    # Inputs may have been edited while the window was open: never bind to stale bytes.
    current = c.load_model(calibration_path, "plane")
    if c.geometry_fingerprint(current) != c.geometry_fingerprint(model) or c.digest(image_path) != image_hash:
        raise ValueError("Calibration/image changed while collecting; reload before saving")
    c.check_model(model, "plane")
    values, coverage = check_rows(model, rows)
    for key in ("instrument", "frame_note", "setup_note"):
        if not str(evidence.get(key, "")).strip():
            raise ValueError(f"Required measurement evidence: {key}")
    for key in ("frame_confirmed", "same_plane_confirmed", "setup_confirmed"):
        if evidence.get(key) is not True:
            raise ValueError(f"Operator confirmation required: {key}")
    record = dict(evidence)
    for key in ("resolution_mm", "uncertainty_mm"):
        record[key] = c.positive(record.get(key), key)
    limits = [record.get("rms_limit_mm"), record.get("max_error_mm")]
    if any(v not in (None, "") for v in limits):
        for key in ("rms_limit_mm", "max_error_mm"):
            record[key] = c.positive(record.get(key), key)
        if record.get("tolerances_confirmed") is not True:
            raise ValueError("Entered tolerances need explicit operator confirmation")
    else:
        if record.get("tolerances_confirmed"):
            raise ValueError("Tolerance confirmation requires both numeric limits")
        record.update(rms_limit_mm=None, max_error_mm=None, tolerances_confirmed=False)
    folder = Path(destination)
    folder.mkdir(exist_ok=False)  # New folder only; never overwrite a measurement session.
    points_path = folder / "physical-controls.csv"
    with points_path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADER)
        writer.writerows(values)
    record.update(schema_version="cam-cal-physical-controls/v1", source=model["source"],
                  recorded_at=datetime.now(timezone.utc).isoformat(),
                  calibration_path=str(Path(calibration_path).resolve()), calibration_id=model["calibration_id"],
                  calibration_sha256=c.digest(calibration_path),
                  geometry_sha256=c.geometry_fingerprint(model), setup_id=model["setup_id"],
                  image_path=str(Path(image_path).resolve()), image_sha256=image_hash,
                  image_size_px=model["image_size_px"], points_sha256=c.digest(points_path),
                  coverage_fraction=coverage, point_ids=[f"P{i}" for i in range(1, 7)],
                  status="CONTROLS_RECORDED_NOT_VALIDATED", p1_status="NOT_ACCEPTED",
                  calibration_valid=False, machine_ready=False)
    c.write_json(folder / "measurement-record.json", record)
    return record


class ControlPicker:
    """Tk displays saved pixels only. Tk is imported only for this explicit command."""
    def __init__(self, window, model, image, rows, save_callback):
        import tkinter as tk
        from tkinter import ttk, messagebox
        self.tk, self.messagebox = tk, messagebox
        self.window, self.model, self.image, self.save_callback = window, model, image, save_callback
        self.active = tk.IntVar(value=0)
        self.zoom = tk.StringVar(value="100%")
        self.rows = [[tk.StringVar(value=str(v)) for v in row] for row in rows]
        self.fields = {k: tk.StringVar() for k in ("instrument", "resolution_mm", "uncertainty_mm", "frame_note", "setup_note", "rms_limit_mm", "max_error_mm")}
        self.confirmations = {k: tk.BooleanVar(value=False) for k in ("frame_confirmed", "same_plane_confirmed", "setup_confirmed", "tolerances_confirmed")}
        window.title("Calibration — chọn 6 điểm trên ảnh đã lưu (không camera/PLC)")
        ttk.Label(window, text="P1 NOT ACCEPTED — Nhập X/Y ĐO ĐỘC LẬP; không lấy số từ H. BOARD không phải gantry.").pack(anchor="w", padx=8)
        body = ttk.Frame(window); body.pack(fill="both", expand=True)
        left = ttk.Frame(body); left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(body); right.pack(side="right", fill="y", padx=8)
        zoom = ttk.Combobox(left, textvariable=self.zoom, values=["50%", "100%", "200%", "400%"], state="readonly", width=8)
        zoom.pack(anchor="w"); zoom.bind("<<ComboboxSelected>>", lambda event: self.render())
        viewport = ttk.Frame(left); viewport.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(viewport, width=780, height=650, background="#222222", highlightthickness=0)
        sx, sy = ttk.Scrollbar(viewport, orient="horizontal", command=self.canvas.xview), ttk.Scrollbar(viewport, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=sx.set, yscrollcommand=sy.set)
        self.canvas.grid(row=0, column=0, sticky="nsew"); sy.grid(row=0, column=1, sticky="ns"); sx.grid(row=1, column=0, sticky="ew")
        viewport.columnconfigure(0, weight=1); viewport.rowconfigure(0, weight=1)
        self.canvas.bind("<Button-1>", self.click)
        ttk.Label(right, text="Chọn dòng P1…P6, click tâm dấu; có thể nhập pixel chính xác.").pack(anchor="w")
        table = ttk.Frame(right); table.pack()
        for col, label in enumerate(["Điểm", *HEADER]): ttk.Label(table, text=label).grid(row=0, column=col)
        for i, row in enumerate(self.rows):
            ttk.Radiobutton(table, text=f"P{i+1}", variable=self.active, value=i).grid(row=i+1, column=0)
            for j, value in enumerate(row): ttk.Entry(table, textvariable=value, width=9).grid(row=i+1, column=j+1)
        for key, label in [("instrument", "Dụng cụ / mã dụng cụ"), ("resolution_mm", "Độ chia (mm)"), ("uncertainty_mm", "Độ không chắc chắn đo (mm)"), ("frame_note", "Gốc, trục, cách giữ/đăng ký lại frame"), ("setup_note", "Camera/focus/ROI, mặt chuẩn / cao độ"), ("rms_limit_mm", "Dung sai RMS mm (có thể để trống)"), ("max_error_mm", "Dung sai max mm (có thể để trống)")]:
            ttk.Label(right, text=label).pack(anchor="w"); ttk.Entry(right, textvariable=self.fields[key], width=52).pack(fill="x")
        for key, label in [("frame_confirmed", "Đã đo theo cùng BOARD / đăng ký lại frame"), ("same_plane_confirmed", "Các dấu cùng mặt phẳng calibration"), ("setup_confirmed", "Camera / lens / focus / ROI không đổi"), ("tolerances_confirmed", "Đã xác nhận hai dung sai nhập ở trên")]:
            ttk.Checkbutton(right, text=label, variable=self.confirmations[key]).pack(anchor="w")
        ttk.Button(right, text="Lưu CSV + hồ sơ (chưa validation)", command=self.save).pack(pady=8)
        self.info = tk.StringVar(value="Dữ liệu thiếu để trống; không tự điền 0. Kéo thanh cuộn để xem ảnh.")
        ttk.Label(window, textvariable=self.info).pack(anchor="w", padx=8)
        self.render()

    def render(self):
        scale = float(self.zoom.get().rstrip("%")) / 100
        h, w = self.image.shape[:2]; self.displayed_size = (round(w * scale), round(h * scale))
        display = c.cv2.resize(self.image, self.displayed_size, interpolation=c.cv2.INTER_NEAREST if scale > 1 else c.cv2.INTER_AREA)
        ok, encoded = c.cv2.imencode(".png", display)
        if not ok: raise ValueError("Cannot display saved image")
        self.photo = self.tk.PhotoImage(data=base64.b64encode(encoded).decode("ascii"))
        self.canvas.delete("all"); self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.configure(scrollregion=(0, 0, *self.displayed_size))
        # Reference hull only, explicitly not a detected frame registration on this image.
        ref = c.hull(self.model["reference_pixels"])
        self.canvas.create_polygon(*(ref * scale).ravel().tolist(), outline="#00c8ff", fill="", width=2)
        for i, row in enumerate(self.rows):
            try:
                u, v = float(row[0].get()), float(row[1].get()); c.in_image([[u, v]], self.model["image_size_px"])
            except ValueError: continue
            x, y = u * scale, v * scale
            self.canvas.create_oval(x-5, y-5, x+5, y+5, outline="#ff4040", width=2)
            self.canvas.create_text(x+8, y-8, text=f"P{i+1}", fill="#ff4040", anchor="w")

    def click(self, event):
        try:
            u, v = canvas_to_pixel(self.canvas.canvasx(event.x), self.canvas.canvasy(event.y), self.displayed_size, self.model["image_size_px"])
            c.in_image([[u, v]], self.model["image_size_px"])
            if not c.inside(c.undistort([[u, v]], self.model["lens"]), self.model["roi_undistorted_px"])[0]:
                raise ValueError("Điểm ngoài vùng calibration")
            row = self.rows[self.active.get()]
            row[0].set(f"{u:.3f}"); row[1].set(f"{v:.3f}")
            self.info.set(f"P{self.active.get()+1}: pixel gốc ({u:.3f}, {v:.3f}). X/Y thực đo vẫn nhập riêng.")
            self.render()
        except ValueError as exc: self.info.set(str(exc))

    def save(self):
        try:
            record = {key: value.get() for key, value in self.fields.items()}
            record.update({key: value.get() for key, value in self.confirmations.items()})
            self.save_callback([[v.get() for v in row] for row in self.rows], record)
        except (ValueError, TypeError, OSError, c.cv2.error) as exc:
            self.messagebox.showerror("Chưa lưu", str(exc), parent=self.window); return
        self.messagebox.showinfo("Đã lưu", "CSV và hồ sơ đã lưu. P1 vẫn NOT ACCEPTED; chưa tính validation.", parent=self.window)
        self.window.destroy()


def launch(args):
    model, image, image_hash, rows = load_inputs(args.calibration, args.image, args.setup_id, args.image_size, args.points)
    if Path(args.output).exists(): raise ValueError("Use a new output folder; existing measurements are preserved")
    import tkinter as tk
    window = tk.Tk()
    result = []
    def save(values, evidence):
        result.append(save_controls(args.output, args.calibration, args.image, model, image_hash, values, evidence))
    ControlPicker(window, model, image, rows, save)
    window.mainloop()
    return dict(status="CONTROLS_RECORDED_NOT_VALIDATED" if result else "CANCELLED", p1_status="NOT_ACCEPTED",
                output=args.output if result else None, calibration_valid=False, machine_ready=False), 0
