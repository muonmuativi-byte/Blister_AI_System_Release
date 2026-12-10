"""Opt-in attachment to the existing worker; never imports camera/YOLO or opens hardware."""
import hashlib
import math
import os
import time
from datetime import datetime, timezone
from vision.observation_publisher import ObservationPublisher
from vision.preview_protocol import MAX_WIDTH, MAX_HEIGHT, jpeg_dimensions, preview_fps as validate_fps, DEFAULT_PREVIEW_FPS, PreviewTiming


def extract_detections(frame, result, names, accepted_names, max_detections=100):
    """Shared original-pixel normalization; caller chooses object classes, not quality."""
    height, width = frame.shape[:2]
    if tuple(result.orig_shape) != (height, width):
        raise ValueError('Inference/annotation frame dimensions differ')
    detections = []
    for box in (() if result.boxes is None else result.boxes):
        class_id = float(box.cls[0])
        if not math.isfinite(class_id) or not class_id.is_integer() or int(class_id) not in names:
            raise ValueError('Invalid detection class ID')
        name = names[int(class_id)]
        if name not in accepted_names:
            continue
        x1,y1,x2,y2 = map(float, box.xyxy[0].cpu().numpy())
        confidence = float(box.conf[0])
        if (not all(math.isfinite(x) for x in (x1,y1,x2,y2,confidence))
                or not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height and 0 <= confidence <= 1)):
            raise ValueError('Invalid detection geometry')
        detections.append(dict(class_name=name, confidence=confidence,
                               bbox_xyxy_px=[x1,y1,x2,y2], center_px=[(x1+x2)/2,(y1+y2)/2]))
    if len(detections)>max_detections:
        raise ValueError('Too many detections')
    return detections


class BaslerBridge:
    def __init__(self, publisher, *, model_checksum=None, preview_fps=DEFAULT_PREVIEW_FPS, cv=None, clock=time.monotonic):
        preview_fps = validate_fps(preview_fps)
        self.publisher, self.model_checksum = publisher, model_checksum
        self.interval, self.cv, self.clock = 1/preview_fps, cv, clock
        self.next_frame = float('-inf')
        self.camera_id = None
        self.timing = PreviewTiming('bridge')

    @classmethod
    def from_environment(cls, model_path):
        enabled = os.getenv('BLISTER_VISION_PUBLISH_ENABLED', 'false')
        if enabled == 'false':
            return None
        if enabled != 'true':
            raise ValueError('Invalid Vision publishing flag')
        fps = validate_fps(os.getenv('BLISTER_VISION_PREVIEW_FPS', str(DEFAULT_PREVIEW_FPS)))
        publisher = ObservationPublisher(os.getenv('BLISTER_VISION_INGEST_URL', 'http://127.0.0.1:8000/internal/vision/observations'),
                                         os.getenv('BLISTER_VISION_INGEST_TOKEN', ''), 'REAL', max_fps=fps)
        checksum = hashlib.sha256()
        with open(model_path, 'rb') as model:
            for chunk in iter(lambda: model.read(1024*1024), b''):
                checksum.update(chunk)
        return cls(publisher, model_checksum=checksum.hexdigest(),
                   preview_fps=fps)

    def start(self):
        self.publisher.start()

    def base(self):
        return dict(source='REAL', quality_status='NOT_EVALUATED', model_stage='DETECTION_ONLY',
                    product_id=None, camera_id=self.camera_id, model_version=None,
                    model_checksum=self.model_checksum, frame_id=None, captured_at=None,
                    observed_at=datetime.now(timezone.utc).isoformat(), inference_ms=None)

    def completed(self, frame, annotated, result, names, fps):
        now = self.clock()
        if now < self.next_frame:
            return False
        # Preserve cadence across frame-loop quantization, but never catch up after a stall.
        self.next_frame = self.next_frame+self.interval if now-self.next_frame < self.interval else now+self.interval
        observed_at = datetime.now(timezone.utc).isoformat()
        height, width = frame.shape[:2]
        if tuple(result.orig_shape) != (height, width) or annotated.shape != frame.shape:
            raise ValueError('Inference/annotation frame dimensions differ')
        detections = extract_detections(frame, result, names, {"Blister"})
        if self.cv is None:
            import cv2
            self.cv = cv2
        encode_start = time.perf_counter()
        scale = min(1, MAX_WIDTH/width, MAX_HEIGHT/height)
        image = self.cv.resize(annotated, (max(1,int(width*scale)),max(1,int(height*scale))), interpolation=self.cv.INTER_AREA)
        ok, encoded = self.cv.imencode('.jpg', image, [self.cv.IMWRITE_JPEG_QUALITY, 75])
        if not ok:
            raise ValueError('Preview encoding failed')
        jpeg = encoded.tobytes()
        jpeg_dimensions(jpeg)
        encode_ms = (time.perf_counter()-encode_start)*1000
        value = self.base()
        value.update(observed_at=observed_at, camera_status='STREAMING', detection_status='DETECTED' if detections else 'NOT_DETECTED',
                     frame_width_px=width, frame_height_px=height, detections=detections,
                     detection_count=len(detections), fps=fps if fps is not None and math.isfinite(fps) and fps>=0 else None)
        submit_start = time.perf_counter()
        self.publisher.submit(value, preview_jpeg=jpeg)
        self.timing.record(encode_ms=encode_ms, submit_ms=(time.perf_counter()-submit_start)*1000,
                           worker_loop_fps=value['fps'], jpeg_bytes=len(jpeg))
        return True

    def unavailable(self, inference=False):
        value = self.base()
        value.update(camera_status='STREAMING' if inference else 'OFFLINE',
                     detection_status='ERROR' if inference else 'NOT_AVAILABLE',
                     detections=None, detection_count=None, fps=None,
                     error={'code':'INFERENCE_FAILED' if inference else 'CAMERA_UNAVAILABLE'})
        self.publisher.submit(value)

    def close(self):
        # Only shutdown waits, never the capture loop. Best effort final state; TTL remains authoritative.
        deadline = time.monotonic()+1
        while time.monotonic()<deadline:
            with self.publisher._lock:
                pending = self.publisher._pending is not None
            if not pending:
                break
            time.sleep(.02)
        self.publisher.close()
