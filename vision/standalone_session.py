"""One AI TEST session owner; adapters feed the unchanged P2/P3/P4 pipeline.

No Tk, publishing, PLC or camera access at import. A view consumes one latest
packet; complete per-frame history is streamed to disk, never queued in RAM.
"""
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import csv
import json
import math
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from vision.calibration import core as c
from vision.capture_sequence import select_camera
from vision.offline_board_demo import analyze_result
from vision.model_profiles import model_info, attach_observations
from vision.tracking import MultiObjectTracker, TrackingConfig
from vision.tracking_offline import load_sequence, render_overlay
from vision.detection_roi import load_roi, apply_roi, attach_roi
from vision.object_contract import ObjectLedger, DiagnosticCrossing


def session_logs_disabled():
    """Return True when standalone per-frame session disk logs should be skipped (e.g., Release builds)."""
    raw = os.environ.get("BLISTER_DISABLE_SESSION_LOGS")
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return (Path(__file__).resolve().parents[1] / "RELEASE_MANIFEST.json").is_file()


@dataclass(frozen=True)
class SessionConfig:
    source: str
    manifest: str
    model: str
    calibration: str
    setup_id: str
    output_root: str
    serial: str = "22452240"
    live_confirmed: bool = False
    detection_roi: str = ""
    tracking_expiry_s: float = .9  # Diagnostic recovery horizon; not a conveyor deadline.
    crossing_y_px: float | None = None  # Disabled until explicitly configured for diagnostics.


def verified_manifest(config, cal):
    data = load_sequence(config.manifest, config.setup_id, cal["calibration_id"])
    if (data.get("source") != "REAL_BASLER_ACQUISITION" or data.get("capture_status") != "COMPLETE"
            or data.get("time_source") != "CAPTURE_TIME" or data.get("error") is not None
            or data.get("calibration_sha256") != c.digest(config.calibration)):
        raise ValueError("Require COMPLETE real Basler manifest with matching calibration SHA256")
    hz = data.get("tick_frequency_hz")
    if type(hz) not in (int, float) or not math.isfinite(hz) or hz <= 0:
        raise ValueError("Invalid camera tick frequency")
    with Path(config.manifest).with_name("timestamps.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != len(data["frames"]):
        raise ValueError("CSV/manifest frame count mismatch")
    first = data["frames"][0]["raw_camera_ticks"]
    previous = None
    for item, row in zip(data["frames"], rows):
        ticks, block = item["raw_camera_ticks"], item["camera_block_id"]
        if (type(ticks) is not int or ticks <= 0
                or not math.isclose(item["timestamp_s"], (ticks-first)/hz, abs_tol=1e-9, rel_tol=0)
                or type(block) is not int or block <= 0 or (previous is not None and block != previous+1)
                or c.digest(item["path"]) != item.get("sha256")
                or row["sha256"] != item["sha256"] or Path(item["path"]).name != row["path"]
                or int(row["raw_camera_ticks"]) != ticks or int(row["camera_block_id"]) != block
                or float(row["timestamp_s"]) != item["timestamp_s"]):
            raise ValueError("Frame hash, camera ticks, BlockID or CSV mismatch")
        previous = block
    return data


def replay_frames(manifest, stop, loop=False):
    frames = manifest["frames"]
    hz = manifest.get("tick_frequency_hz", 1000000)
    duration_s = frames[-1]["timestamp_s"] - frames[0]["timestamp_s"]
    step_s = duration_s / max(1, len(frames) - 1)
    loop_period_s = duration_s + step_s
    fps = (len(frames) - 1) / duration_s if duration_s > 0 else 30.0

    loop_idx = 0
    while not stop.is_set():
        time_offset = loop_idx * loop_period_s
        tick_offset = int(time_offset * hz)
        for i, item in enumerate(frames):
            # Interruptible pacing; inference may make playback slower than acquisition.
            if stop.wait(0 if not i else item["timestamp_s"] - frames[i - 1]["timestamp_s"]):
                return
            if c.digest(item["path"]) != item["sha256"]:
                raise ValueError("BMP changed after manifest verification")
            frame_item = dict(item, clock_id=manifest["clock_id"], capture_fps=fps,
                              skipped_blocks=0)
            if loop_idx > 0:
                frame_item["frame_id"] = f"{item['frame_id']}-L{loop_idx}"
                frame_item["timestamp_s"] = round(item["timestamp_s"] + time_offset, 6)
                frame_item["raw_camera_ticks"] = item["raw_camera_ticks"] + tick_offset
            yield frame_item, c.read_image(item["path"], (1280, 960))
        if not loop:
            break
        loop_idx += 1


def live_frames(config, manifest, stop, session_id, *, sdk=None, camera_factory=select_camera,
                host_clock_ns=None):
    """Operator Start only. LatestImageOnly bounds camera buffers; never changes settings."""
    if not config.live_confirmed or config.serial != manifest.get("camera_serial"):
        raise ValueError("Confirm camera released and same serial/focus/plane/setup before LIVE Start")
    if stop.is_set():
        return
    if sdk is None:
        from pypylon import pylon as sdk
    camera = camera_factory(sdk, config.serial)
    try:
        camera.Open()
        for name, expected in manifest["camera_settings"].items():
            if expected is not None and getattr(camera, name).GetValue() != expected:
                try:
                    getattr(camera, name).SetValue(expected)
                except Exception:
                    raise ValueError(f"Camera setting differs from reference: {name}; operator must inspect")
        hz = camera.GevTimestampTickFrequency.GetValue()
        if not math.isfinite(hz) or hz <= 0:
            raise ValueError("Camera timestamp frequency unavailable")
        if stop.is_set():
            return
        camera.StartGrabbing(sdk.GrabStrategy_LatestImageOnly)
        first, previous, previous_block, index = None, None, None, 0
        consecutive_incomplete, consecutive_convert_err, consecutive_timeouts = 0, 0, 0
        while not stop.is_set():
            try:
                grab = camera.RetrieveResult(500, sdk.TimeoutHandling_ThrowException)
            except sdk.TimeoutException as exc:
                # A pending Stop/Exit cancels the bounded wait, not a failed LIVE session.
                # Disconnects and cleanup errors still propagate; only timeout is cancellable.
                if stop.is_set():
                    break
                consecutive_timeouts += 1
                # Bo qua 1-2 lan timeout 500ms thoang qua do mang GigE/Windows; mat anh >= 1.5s (3 lan lien tiep) van dung an toan.
                if consecutive_timeouts <= 2 and not stop.is_set():
                    continue
                raise RuntimeError("Basler frame timeout (500 ms x 3 consecutive); check camera/network/trigger before Start again") from exc
            consecutive_timeouts = 0
            arrival = (host_clock_ns or time.monotonic_ns)()  # Arrival, NOT exposure/UTC.
            capture_wall_ns = time.time_ns()
            try:
                if not grab.GrabSucceeded():
                    err_desc = str(grab.ErrorDescription)
                    consecutive_incomplete += 1
                    # Bo qua khung hinh UDP bi rot goi don le do mang/CPU, chi dung han neu loi lien tiep > 5 lan.
                    if consecutive_incomplete <= 5 and not stop.is_set():
                        continue
                    raise RuntimeError(err_desc)
                consecutive_incomplete = 0
                ticks, block = int(grab.GetTimeStamp()), int(grab.GetBlockID())
                if ticks <= 0 or (previous is not None and ticks <= previous):
                    raise ValueError("Camera timestamp missing/reset/nonmonotonic")
                block = block if 0 < block < 2**64-1 else None
                if block is not None and previous_block is not None and block <= previous_block:
                    # GigE Vision 1.x BlockID la so 16-bit (1..65535 -> quay vong ve 1 sau ~34 phut o 31.8 FPS).
                    is_uint16_rollover = (previous_block >= 65000 and block <= 500)
                    if not is_uint16_rollover:
                        raise ValueError("BlockID reset/rollover; stop and inspect")
                frame = grab.Array.copy()
                if frame.shape != (960, 1280) or frame.dtype != c.np.uint8:
                    raise ValueError("Require original Mono8 1280x960")
            finally:
                grab.Release()
            if stop.is_set():
                break
            try:
                bgr_frame = c.cv2.cvtColor(c.np.ascontiguousarray(frame), c.cv2.COLOR_GRAY2BGR)
                consecutive_convert_err = 0
            except SystemError:
                consecutive_convert_err += 1
                if consecutive_convert_err <= 3 and not stop.is_set():
                    continue
                raise
            first = ticks if first is None else first
            if block is not None and previous_block is not None:
                delta_blocks = (65535 - previous_block) + block if block <= previous_block else (block - previous_block)
            else:
                delta_blocks = None
            fps = delta_blocks*hz/(ticks-previous) if delta_blocks is not None else None
            item = dict(frame_id=str(index), timestamp_s=(ticks-first)/hz, raw_camera_ticks=ticks,
                        tick_frequency_hz=hz,
                        camera_block_id=block, host_acquisition_monotonic_ns=arrival,
                        capture_wall_ns=capture_wall_ns,
                        host_clock_id=f"host-monotonic/{session_id}" if host_clock_ns is None else None,
                        host_clock_name="monotonic" if host_clock_ns is None else "CALLER_SUPPLIED",
                        host_clock_resolution_ns=time.get_clock_info("monotonic").resolution*1e9 if host_clock_ns is None else None,
                        clock_id=f"Basler-{config.serial}-{session_id}", capture_fps=fps,
                        skipped_blocks=delta_blocks-1 if delta_blocks is not None else None)
            previous, previous_block, index = ticks, block, index+1
            yield item, bgr_frame
    finally:
        try:
            if camera.IsGrabbing():
                camera.StopGrabbing()
        finally:
            camera.Close()


def resolve_inference_device():
    """Select YOLO inference device from BLISTER_VISION_DEVICE or CUDA auto-detection."""
    override = os.environ.get("BLISTER_VISION_DEVICE", "auto").strip()
    if not override or override.lower() == "auto":
        try:
            import torch
            if torch.cuda.is_available():
                return "0"
        except Exception:
            pass
        return "cpu"
    return "cpu" if override.lower() == "cpu" else override


def load_yolo(path):
    from ultralytics import YOLO
    return YOLO(path)


class VisionSession:
    """Single worker and latest display slot. Views never own YOLO/camera/tracker."""
    def __init__(self, *, model_factory=load_yolo, live_source=live_frames, snapshot_sink=None, replay_loop=False):
        self._model_factory, self._live_source = model_factory, live_source
        self._snapshot_sink = snapshot_sink
        self._replay_loop = replay_loop
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._reset_requested = threading.Event()
        self._lifecycle = threading.RLock()
        self.vision_session_id = str(uuid4())
        self._pending_generation = None
        self.thread = None
        self._packet = None
        self._status = dict(state="IDLE", message="Choose source, then Start", output=None)

    @property
    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def status(self):
        with self._lock:
            return dict(self._status)

    def _state(self, state, message, **values):
        with self._lock:
            self._status.update(state=state, message=message, **values)

    def take_latest(self):
        with self._lock:
            packet, self._packet = self._packet, None
            return packet

    def start(self, config):
        with self._lifecycle:
            self._start(config)

    def inspect_model(self, path):
        """Use the same worker slot for stopped-only metadata inspection; never a camera."""
        with self._lifecycle:
            if self.busy:
                raise RuntimeError("Stop and wait before changing/inspecting the model")
            self._stop.clear()
            with self._lock:
                self._packet = None
                self._status = dict(state="INSPECTING", message="Inspecting local model metadata",
                                    output=None, model_info=None)
            self.thread = threading.Thread(target=self._inspect, args=(path,), name="VisionSession", daemon=False)
            self.thread.start()

    def _inspect(self, path):
        model = None
        try:
            if not Path(path).is_file():
                raise ValueError("Local best.pt missing; downloads disabled")
            sha = c.digest(path)
            model = self._model_factory(path)
            info = model_info(model, path, sha)
            if c.digest(path) != sha:
                raise ValueError("Model changed while inspecting")
            self._state("STOPPED" if self._stop.is_set() else "IDLE",
                        "Inspection complete; Start creates a new tracking generation", model_info=info)
        except Exception as exc:
            self._state("ERROR", f"{type(exc).__name__}: {exc}", model_info=None)
        finally:
            del model

    def _start(self, config):
        if self.busy:
            raise RuntimeError("A Vision session already owns this worker")
        if config.source not in ("REPLAY REAL", "BASLER LIVE"):
            raise ValueError("Unknown source")
        if config.source == "BASLER LIVE" and not config.live_confirmed:
            raise ValueError("LIVE requires operator setup/ownership confirmation")
        self._stop.clear()
        generation = self._pending_generation or str(uuid4())
        self._pending_generation = None
        with self._lock:
            self._packet = None
            self._status = dict(state="STARTING", message="Verifying setup / loading V0 model", output=None,
                                tracking_generation=generation)
        self.thread = threading.Thread(target=self._run, args=(config, generation), name="VisionSession", daemon=False)
        self.thread.start()

    def stop(self):
        with self._lifecycle:
            if self.busy:
                self._stop.set()
                self._state("STOPPING", "Waiting for current inference / releasing source")

    def request_tracker_reset(self):
        """Request live tracker counter reset back to T00001 during streaming."""
        self._reset_requested.set()

    def reset_tracking(self, event_root, reason="OPERATOR_RESET"):
        """Stopped-only reset; no camera action, no access to a running worker's tracker."""
        with self._lifecycle:
            previous = self.status()
            if self.busy or previous["state"] not in ("IDLE", "STOPPED", "COMPLETED"):
                raise RuntimeError("Stop and wait for clean STOPPED/COMPLETED before RESET TRACK ID")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
                raise ValueError("A nonempty reset reason of at most 200 characters is required")
            generation = str(uuid4())
            event = dict(event="RESET_TRACK_ID", timestamp_utc=datetime.now(timezone.utc).isoformat(),
                         monotonic_ns=time.monotonic_ns(), reason=reason, vision_session_id=self.vision_session_id,
                         previous_tracking_generation=previous.get("tracking_generation"),
                         tracking_generation=generation, previous_output=previous.get("output"),
                         previous_state=previous["state"], active_tracks=[], last_track_number=0,
                         totals=dict(frames=0, detections=0, new_tracks=0, lost_events=0, expired_tracks=0),
                         calibration_status="PROVISIONAL", calibration_valid=False, machine_ready=False,
                         quality_status="NOT_EVALUATED", product_id=None)
            path = Path(event_root) / f"reset-{generation}.json"
            # Persist before changing memory; a write failure must not silently reset IDs.
            path.parent.mkdir(parents=True, exist_ok=True)
            c.write_json(path, event)
            with self._lock:
                self._packet = None
                self._status = dict(state="IDLE", message="RESET 0000; next detection after Start uses T00001",
                                    output=None, tracking_generation=generation, reset_event=str(path))
            self._pending_generation = generation
            return event

    def _run(self, config, generation):
        out, source, summary, model = None, None, None, None
        ledger, object_history = None, None
        state, message = "ERROR", "Session did not complete"
        try:
            cal = c.load_model(config.calibration, "plane")
            if (cal["setup_id"] != config.setup_id or cal["image_size_px"] != [1280, 960]
                    or cal["source"] != "REAL" or cal["lens"] is not None):
                raise ValueError("Require matching REAL direct-H at 1280x960")
            if not Path(config.model).is_file():
                raise ValueError("Local best.pt missing; downloads disabled")
            manifest = verified_manifest(config, cal)
            roi = load_roi(config.detection_roi, config.setup_id) if config.detection_roi else None
            inputs = {str(Path(p).resolve()): c.digest(p) for p in
                      (config.model, config.calibration, config.manifest)}
            if roi:
                inputs[str(Path(config.detection_roi).resolve())] = c.digest(config.detection_roi)
            if self._stop.is_set():
                state, message = "STOPPED", "Stopped before loading model"
                return
            model = self._model_factory(config.model)
            info = model_info(model, config.model, inputs[str(Path(config.model).resolve())])
            self._state("STARTING", "Model verified; preparing source", model_info=info)
            disable_logs = session_logs_disabled()
            session_stamp = datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%S%fZ")
            out = None if disable_logs else (Path(config.output_root) / session_stamp)
            if out is not None:
                out.mkdir(parents=True, exist_ok=False)
            tracker = MultiObjectTracker(session_id=session_stamp, setup_id=config.setup_id,
                                         calibration_id=cal["calibration_id"],
                                         config=TrackingConfig(expiry_s=config.tracking_expiry_s,
                                            recovery_grace_s=.3, edge_recovery_grace_s=.45))
            ledger = ObjectLedger(self.vision_session_id, generation, info["sha256"], cal["calibration_id"])
            crossing = (DiagnosticCrossing(y_px=config.crossing_y_px,direction=-1,
                        roi_bounds=roi['bounds_xyxy_px']) if config.crossing_y_px is not None and roi else None)
            object_history = (out / "object-events.jsonl").open("x", encoding="utf-8") if out is not None else None
            summary = dict(schema_version="vision-ai-test-session/v1", source=config.source,
                           vision_session_id=self.vision_session_id, tracking_generation=generation,
                           model_info=info,
                           calibration_id=cal["calibration_id"], setup_id=config.setup_id,
                           calibration_status="PROVISIONAL", calibration_valid=False, machine_ready=False,
                           quality_status="NOT_EVALUATED", input_sha256=inputs, frames=0, detections=0,
                           new_tracks=0, lost_events=0, expired_tracks=0, roi_pass=0, roi_reject=0,
                           live_hardware_verified=False, capture_fps=None)
            summary.update(detection_roi=roi, quality_contract="OFFLINE_BLOCKED_UNAPPROVED_RULES",
                           skipped_blocks_total=0, skipped_blocks_unknown_frames=0, crossing_events=0,
                           tracking_expiry_s=config.tracking_expiry_s, crossing_y_px=config.crossing_y_px)
            active_device = resolve_inference_device()
            device_fallback_reason = None
            summary.update(tracking_recovery_grace_s=.3, tracking_edge_recovery_grace_s=.45,
                           tracking_edge_recovery_gate_ratio=.6,
                           inference_device=active_device,
                           inference_device_fallback_reason=device_fallback_reason)
            source = (replay_frames(manifest, self._stop, loop=self._replay_loop) if config.source == "REPLAY REAL"
                      else self._live_source(config, manifest, self._stop, session_stamp))
            predict_kwargs = dict(
                imgsz=info["inference_imgsz"],
                conf=.40,
                agnostic_nms=(info["profile"] == "V1_BLISTER_POCKET"),
                verbose=False,
                save=False,
            )
            times, old_lost = deque(maxlen=30), set()
            self._state("RUNNING" if config.source == "REPLAY REAL" else "STARTING",
                        "REAL replay (saved images)" if config.source == "REPLAY REAL"
                        else "Opening operator-requested Basler source", output=str(out) if out is not None else None)
            history_ctx = (out / "frames.jsonl").open("x", encoding="utf-8") if out is not None else nullcontext(None)
            with history_ctx as history:
                for item, frame in source:
                    if self._stop.is_set():
                        break
                    predictor = getattr(model, "predictor", None)
                    warmup_before = getattr(predictor, "done_warmup", None)
                    before = time.perf_counter()
                    try:
                        result = model.predict(source=frame, device=active_device, **predict_kwargs)[0]
                    except Exception as exc:
                        if str(active_device).lower() == "cpu":
                            raise
                        failed_device = active_device
                        active_device = "cpu"
                        device_fallback_reason = f"Fallback from {failed_device} to cpu: {type(exc).__name__}: {exc}"
                        summary["inference_device"] = active_device
                        summary["inference_device_fallback_reason"] = device_fallback_reason
                        try:
                            import torch
                            if torch.cuda.is_available():
                                torch.cuda.empty_cache()
                        except Exception:
                            pass
                        if self._stop.is_set():
                            break
                        before = time.perf_counter()
                        result = model.predict(source=frame, device=active_device, **predict_kwargs)[0]
                    times.append(time.perf_counter()-before)
                    if self._stop.is_set():
                        break
                    if result.names != model.names:
                        raise ValueError("Result class schema differs from selected model")
                    if self._reset_requested.is_set():
                        self._reset_requested.clear()
                        tracker._tracks.clear()
                        tracker._next_id = 1
                        tracker._count = 0
                        summary["new_tracks"] = 0
                        summary["lost_events"] = 0
                        summary["expired_tracks"] = 0
                    observations = analyze_result(frame, result, cal, config.setup_id)
                    observations = tracker.resolve_parents(observations, item['timestamp_s'])
                    if roi:
                        observations = apply_roi(observations, roi)
                    detections = observations["blisters"]
                    snap = tracker.update(detections, frame_id=item["frame_id"], timestamp_s=item["timestamp_s"],
                                          time_source="CAPTURE_TIME", clock_id=item["clock_id"],
                                          image_size_px=[1280, 960], setup_id=config.setup_id,
                                          calibration_id=cal["calibration_id"])
                    if info["profile"] == "V1_BLISTER_POCKET":
                        attach_observations(snap, observations)
                    if roi:
                        attach_roi(snap, observations, roi)
                    lost = {t["track_id"] for t in snap["active_tracks"] if t["state"] == "LOST"}
                    summary["frames"] += 1
                    skipped=item.get('skipped_blocks')
                    summary['skipped_blocks_unknown_frames']+=int(skipped is None)
                    summary['skipped_blocks_total']+=skipped if skipped is not None else 0
                    summary["detections"] += len(detections)
                    summary["new_tracks"] += sum(d["reason"] == "NEW_TRACK" for d in snap["detections"])
                    summary["lost_events"] += len(lost-old_lost)
                    summary["expired_tracks"] += len(snap["expired_tracks"])
                    summary["roi_pass"] += sum(d["roi_decision"] == "PASS" for d in detections)
                    summary["roi_reject"] += sum(d["roi_decision"] == "REJECT" for d in detections)
                    summary["capture_fps"], old_lost = item["capture_fps"], lost
                    processing_end_ns = time.monotonic_ns()
                    speed = getattr(result, "speed", None)
                    snap.update(source=config.source, acquisition=item, inference_ms=times[-1]*1000,
                                calibration_schema_version=cal.get('schema_version'),
                                calibration_status=cal.get('status'),
                                calibration_valid=cal.get('calibration_valid') is True,
                                calibration_machine_ready=cal.get('machine_ready') is True,
                                calibration_image_size_px=cal.get('image_size_px'),
                                calibration_frame_id=cal.get('frame_id'),
                                host_processing_end_monotonic_ns=processing_end_ns,
                                host_processing_clock_id=item.get("host_clock_id") if item.get("host_clock_name") == "monotonic" else None,
                                predict_diagnostics=dict(predictor_initialized_before=predictor is not None,
                                    warmup_complete_before=warmup_before,
                                    warmup_complete_after=getattr(getattr(model, "predictor", None), "done_warmup", None),
                                    stage_ms=dict(speed) if isinstance(speed, dict) else None,
                                    inference_device=active_device,
                                    inference_device_fallback_reason=device_fallback_reason),
                                parent_resolution_diagnostics=observations.get('parent_resolution_diagnostics',[]),
                                acquisition_skipped_blocks=item.get('skipped_blocks'),
                                frame_age_semantics='HOST_ARRIVAL_TO_SNAPSHOT_NOT_EXPOSURE_AGE',
                                queue_policy='SDK_LATEST_IMAGE_ONLY_AND_ONE_PREVIEW_SLOT',
                                vision_session_id=self.vision_session_id, tracking_generation=generation,
                                model_info=info,
                                processing_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                                host_acquisition_age_ms=(processing_end_ns-item['host_acquisition_monotonic_ns'])/1e6
                                if config.source == "BASLER LIVE" else None,
                                inference_fps=len(times)/sum(times), capture_fps=item["capture_fps"],
                                totals={k: summary[k] for k in ("frames", "detections", "new_tracks", "lost_events", "expired_tracks")})
                    contracts = ledger.update(snap)
                    crossings=crossing.update(contracts['objects']) if crossing else []
                    summary['crossing_events']+=len(crossings)
                    snap['crossing_events']=crossings
                    snap.update(objects=contracts["objects"], object_ingest_status=contracts["ingest_status"])
                    # Day nhanh snapshot & khung hinh sang CanonicalRuntime/GUI truoc I/O dia de giam do tre Fly-Pick va giam bo khung Basler.
                    overlay = render_overlay(frame, cal, snap, config.source, include_pockets=False)
                    with self._lock:
                        self._packet = (overlay, snap)
                    if self._snapshot_sink is not None:
                        if hasattr(self._snapshot_sink, 'submit_preview'):
                            self._snapshot_sink.submit_preview(snap, overlay)
                        else:
                            self._snapshot_sink.submit(snap)
                    if contracts["events"] and object_history is not None:
                        for event in contracts["events"]:
                            object_history.write(json.dumps(event, allow_nan=False)+"\n")
                        object_history.flush()
                    if history is not None:
                        history.write(json.dumps(snap, allow_nan=False)+"\n")
                        if summary["frames"] % 16 == 0 or contracts["events"]:
                            history.flush()
                    self._state("RUNNING", "Saved REAL acquisition; playback is not live" if config.source == "REPLAY REAL"
                                else "Basler STREAMING; no PLC commands", output=str(out) if out is not None else None)
            if any(c.digest(p) != sha for p, sha in inputs.items()):
                raise ValueError("Model/calibration/manifest changed during session")
            state = "STOPPED" if self._stop.is_set() else "COMPLETED"
            message = f"{summary['frames']} frames processed; source closed; preview is historical"
        except Exception as exc:
            state, message = "ERROR", f"{type(exc).__name__}: {exc}"
        finally:
            try:
                if source is not None:
                    source.close()
            except Exception as exc:
                state, message = "ERROR", f"Source cleanup failed: {exc}"
            if object_history is not None:
                try:
                    for event in ledger.close("SESSION_"+state):
                        object_history.write(json.dumps(event, allow_nan=False)+"\n")
                except Exception as exc:
                    state, message = "ERROR", f"Cannot persist object closure: {exc}"
                finally:
                    try:
                        object_history.close()
                    except Exception as exc:
                        state, message = "ERROR", f"Cannot close object history: {exc}"
            if self._snapshot_sink is not None:
                self._snapshot_sink.session_end(dict(state=state, message=message,
                                                     output=str(out) if out else None))
            if summary is not None:
                summary.update(state=state, message=message)
                if out is not None:
                    try:
                        c.write_json(out / "summary.json", summary)
                    except Exception as exc:
                        state, message = "ERROR", f"Cannot save summary: {exc}"
            self._state(state, message, output=str(out) if out else None)
            # Source finally has closed; no model is retained between stopped sessions.
            del model
