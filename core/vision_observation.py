"""Detection-only observation; deliberately independent of Inspection/Product_ID."""
from typing import Annotated, Literal
from uuid import UUID
from pydantic import AwareDatetime, Field, StringConstraints, model_validator
from core.models import Model

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Number = Annotated[float, Field(strict=True)]
Dimension = Annotated[int, Field(strict=True, ge=1, le=16384)]
MAX_PAYLOAD_BYTES = 65536


class DetectionV0(Model):
    class_name: Literal['Blister']
    confidence: Annotated[float, Field(strict=True, ge=0, le=1)]
    bbox_xyxy_px: tuple[Number, Number, Number, Number]
    center_px: tuple[Number, Number]

    @model_validator(mode='after')
    def geometry(self):
        x1, y1, x2, y2 = self.bbox_xyxy_px
        if not (0 <= x1 < x2 and 0 <= y1 < y2):
            raise ValueError('Invalid bounding box')
        if any(abs(a-b) > 0.001 for a, b in zip(self.center_px, ((x1+x2)/2, (y1+y2)/2))):
            raise ValueError('Center must be the unrounded box midpoint')
        return self


class ObservationError(Model):
    # Codes only: never publish arbitrary SDK exceptions, paths or credentials.
    code: Literal['CAMERA_UNAVAILABLE', 'GRAB_FAILED', 'INFERENCE_FAILED']


class VisionObservationV0(Model):
    schema_version: Literal['vision-observation-v0.1'] = 'vision-observation-v0.1'
    source: Literal['REAL', 'SIMULATION']
    producer_session_id: UUID
    sequence: Annotated[int, Field(strict=True, ge=0, le=9007199254740991)]
    camera_id: Label | None = None
    camera_status: Literal['STREAMING', 'OFFLINE', 'UNKNOWN']
    detection_status: Literal['DETECTED', 'NOT_DETECTED', 'ERROR', 'NOT_AVAILABLE', 'UNKNOWN']
    quality_status: Literal['NOT_EVALUATED'] = 'NOT_EVALUATED'
    model_stage: Literal['DETECTION_ONLY'] = 'DETECTION_ONLY'
    model_version: Label | None = None
    model_checksum: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    frame_width_px: Dimension | None = None
    frame_height_px: Dimension | None = None
    detection_count: Annotated[int, Field(strict=True, ge=0, le=100)] | None = None
    detections: Annotated[list[DetectionV0], Field(max_length=100)] | None = None
    frame_id: Label | None = None
    captured_at: AwareDatetime | None = None
    observed_at: AwareDatetime
    server_received_at: AwareDatetime | None = None
    fps: Annotated[float, Field(strict=True, ge=0)] | None = None
    inference_ms: Annotated[float, Field(strict=True, ge=0)] | None = None
    error: ObservationError | None = None
    product_id: None = None

    @model_validator(mode='after')
    def coherent(self):
        evaluated = self.detection_status in ('DETECTED', 'NOT_DETECTED')
        if evaluated:
            if (self.camera_status != 'STREAMING' or self.detections is None
                    or self.frame_width_px is None or self.frame_height_px is None
                    or self.detection_count != len(self.detections) or self.error is not None):
                raise ValueError('Successful inference requires a valid frame and matching count')
            if (self.detection_status == 'DETECTED') != bool(self.detections):
                raise ValueError('Detection state conflicts with count')
            for box in self.detections:
                if box.bbox_xyxy_px[2] > self.frame_width_px or box.bbox_xyxy_px[3] > self.frame_height_px:
                    raise ValueError('Box exceeds original frame dimensions')
        elif self.detections is not None or self.detection_count is not None:
            raise ValueError('Unavailable inference must not report an empty/count-zero result')
        if self.detection_status == 'ERROR' and (self.error is None or self.error.code != 'INFERENCE_FAILED'):
            raise ValueError('Inference error requires diagnostic code')
        if self.error is not None and self.error.code == 'INFERENCE_FAILED' and self.detection_status != 'ERROR':
            raise ValueError('Inference diagnostic requires ERROR state')
        if self.camera_status != 'STREAMING':
            if self.detection_status not in ('NOT_AVAILABLE', 'UNKNOWN') or self.fps is not None or self.inference_ms is not None:
                raise ValueError('Unavailable camera cannot report live inference')
        if self.error is not None and self.error.code in ('CAMERA_UNAVAILABLE', 'GRAB_FAILED') and self.camera_status == 'STREAMING':
            raise ValueError('Camera failure cannot confirm streaming')
        if (self.frame_width_px is None) != (self.frame_height_px is None):
            raise ValueError('Frame dimensions must be supplied together')
        if self.captured_at is not None and self.captured_at > self.observed_at:
            raise ValueError('Capture must not follow observation')
        return self
