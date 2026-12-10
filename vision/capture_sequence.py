"""Operator-run bounded Basler recording for P4. No YOLO, GUI, PLC or motor commands."""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from vision.calibration import core as c


def select_camera(pylon, serial):
    factory = pylon.TlFactory.GetInstance()
    devices = [d for d in factory.EnumerateDevices() if d.GetSerialNumber() == serial]
    if len(devices) != 1:
        raise ValueError("Khong tim thay dung mot camera theo serial")
    if not factory.IsDeviceAccessible(devices[0], pylon.DeviceAccessMode_Control):
        raise RuntimeError("Camera dang bi chiem/khong the truy cap. Dong Viewer/worker truoc; khong retry/force-open.")
    camera = pylon.InstantCamera(factory.CreateDevice(devices[0]))
    # Remove the default continuous-acquisition configurator: do not silently change trigger/settings.
    camera.RegisterConfiguration(None, pylon.RegistrationMode_ReplaceAll, pylon.Cleanup_None)
    return camera


def record(camera, pylon, *, count, out, calibration, calibration_sha256, serial, ready=input):
    """Bounded OneByOne acquisition. Injected camera allows hardware-free unit tests."""
    if type(count) is not int or not 40 <= count <= 60:
        raise ValueError("Require 40..60 frames")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    rows, images, settings = [], [], {}
    hz, error, interrupted = None, None, False
    try:
        camera.Open()  # Fails closed if ownership changes after the accessibility check.
        for name in ("Width", "Height", "OffsetX", "OffsetY", "PixelFormat", "AcquisitionMode",
                     "TriggerSelector", "TriggerMode", "ExposureTimeAbs", "GainRaw"):
            try:
                settings[name] = getattr(camera, name).GetValue()
            except Exception:
                settings[name] = None  # Optional/unsupported feature is unknown, not zero.
        if (settings["Width"] != 1280 or settings["Height"] != 960
                or settings["PixelFormat"] != "Mono8" or settings["AcquisitionMode"] != "Continuous"):
            raise ValueError("Can Mono8 1280x960 / Continuous; operator kiem tra setup, tool khong sua camera")
        hz = int(camera.GevTimestampTickFrequency.GetValue())
        if hz <= 0:
            raise ValueError("Missing hardware tick frequency; no simulated/host fallback")
        ready(f"San sang thu {count} frame (khong motor). Enter de RECORD; Ctrl+C de huy: ")
        camera.StartGrabbingMax(count, pylon.GrabStrategy_OneByOne)
        while camera.IsGrabbing():
            grab = camera.RetrieveResult(5000, pylon.TimeoutHandling_ThrowException)
            host_ns = time.monotonic_ns()  # Arrival after RetrieveResult, NOT exposure time.
            try:
                if not grab.GrabSucceeded():
                    raise RuntimeError(str(grab.ErrorDescription))
                ticks = int(grab.GetTimeStamp())
                if ticks <= 0 or (rows and ticks <= rows[-1]["raw_camera_ticks"]):
                    raise ValueError("Missing/nonmonotonic camera timestamp; capture stopped")
                block = int(grab.GetBlockID())
                block = block if 0 < block < 2**64-1 else None
                if rows and block is not None and rows[-1]["camera_block_id"] is not None:
                    if block != rows[-1]["camera_block_id"] + 1:
                        raise ValueError("BlockID gap/reset/rollover; inspect dropped frames, no silent repair")
                image = grab.Array.copy()
                if image.shape != (960, 1280) or image.dtype != c.np.uint8:
                    raise ValueError("Require original Mono8 1280x960; no resize/bit conversion")
                index = len(rows)
                first_ticks = rows[0]["raw_camera_ticks"] if rows else ticks
                rows.append(dict(frame_id=str(index), frame_index=index, path=f"{index:04d}.bmp",
                                 raw_camera_ticks=ticks, timestamp_s=(ticks-first_ticks)/hz,
                                 host_acquisition_monotonic_ns=host_ns, camera_block_id=block))
                images.append(image)
            finally:
                grab.Release()
        if len(rows) != count:
            raise RuntimeError(f"Expected {count} frames, got {len(rows)}")
    except KeyboardInterrupt:
        error, interrupted = "OPERATOR_CANCELLED", True
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            if camera.IsGrabbing():
                camera.StopGrabbing()
        except Exception as exc:
            error = f"{error or ''}; StopGrabbing failed: {exc}"
        finally:
            try:
                camera.Close()
            except Exception as exc:
                error = f"{error or ''}; Close failed: {exc}"

    # Write after release of camera, so disk/PNG/YOLO latency cannot become capture timing.
    for row, image in zip(rows, images):
        ok, encoded = c.cv2.imencode(".bmp", image)
        if not ok:
            raise RuntimeError("BMP encoding failed; camera already closed")
        path = out / row["path"]
        with path.open("xb") as stream:
            stream.write(encoded.tobytes())
        row["sha256"] = c.digest(path)
        if not c.np.array_equal(c.cv2.imdecode(c.np.frombuffer(path.read_bytes(), c.np.uint8), c.cv2.IMREAD_UNCHANGED), image):
            raise RuntimeError("Saved BMP pixels differ; camera already closed")
    complete = error is None and len(rows) == count
    report = dict(schema_version="basler-sequence/v1", source="REAL_BASLER_ACQUISITION",
                  capture_status="COMPLETE" if complete else "INCOMPLETE", error=error,
                  requested_frames=count, recorded_frames=len(rows), camera_serial=serial, camera_settings=settings,
                  image_size_px=[1280, 960], setup_id=calibration["setup_id"], calibration_id=calibration["calibration_id"],
                  calibration_sha256=calibration_sha256, setup_operator_confirmed=True,
                  sequence_operator_confirmed=complete, timestamp_unit="seconds", time_source="CAPTURE_TIME",
                  tick_frequency_hz=hz, clock_id=f"Basler-{serial}-{out.name}",
                  time_description="GetTimeStamp exposure-start ticks relative to first frame; not PLC/UTC",
                  host_time_description="monotonic_ns immediately after RetrieveResult; NOT exposure/inference time",
                  block_continuity="CONSECUTIVE" if len(rows) > 1 and all(r['camera_block_id'] is not None for r in rows) else "UNKNOWN",
                  frames=rows, calibration_status="PROVISIONAL", calibration_valid=False, machine_ready=False)
    c.write_json(out / ("sequence.json" if complete else "capture-incomplete.json"), report)
    with (out / "timestamps.csv").open("x", newline="", encoding="utf-8") as stream:
        fields = ["frame_index", "path", "timestamp_s", "raw_camera_ticks", "host_acquisition_monotonic_ns",
                  "camera_block_id", "sha256"]
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps(dict(output=str(out.resolve()), capture_status=report["capture_status"],
                          frames=len(rows), error=error), ensure_ascii=False))
    return 130 if interrupted else (0 if complete else 1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("calibration", "setup-id", "output-root"):
        parser.add_argument("--"+name, required=True)
    parser.add_argument("--count", type=int, choices=range(40, 61), default=60)
    parser.add_argument("--serial", help="Prompt if omitted; never select first camera implicitly")
    args = parser.parse_args(argv)
    cal = c.load_model(args.calibration, "plane")
    if cal["setup_id"] != args.setup_id or cal["image_size_px"] != [1280, 960] or cal["source"] != "REAL" or cal["lens"] is not None:
        raise ValueError("Require matching REAL direct-H setup and 1280x960")
    serial = (args.serial or input("Nhap serial Basler tren nhan camera: ")).strip()
    if not serial or input("Da release camera o Viewer/worker; giu setup P1/focus/ROI/cao do? Nhap YES: ") != "YES":
        print("Cancelled; camera not accessed")
        return 130
    from pypylon import pylon  # No camera SDK import/access on module import or --help.
    camera = select_camera(pylon, serial)
    out = Path(args.output_root) / datetime.now(timezone.utc).strftime("capture-%Y%m%dT%H%M%S%fZ")
    return record(camera, pylon, count=args.count, out=out, calibration=cal,
                  calibration_sha256=c.digest(args.calibration), serial=serial)


if __name__ == "__main__":
    raise SystemExit(main())
