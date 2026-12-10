from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4
from pydantic import BaseModel, ConfigDict, Field, model_validator

class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)

class Machine(Model):
    position_x: float | None = Field(ge=0)
    speed: float | None = Field(ge=0)
    counter: int | None = Field(ge=0, strict=True)
    alarm: Literal[0,1] | None
    connected: bool
    running: bool | None
    servo_ready: bool | None

    @model_validator(mode='after')
    def unavailable_when_disconnected(self):
        if not self.connected and any(value is not None for value in (
                self.position_x, self.speed, self.counter, self.alarm,
                self.running, self.servo_ready)):
            raise ValueError('Disconnected telemetry fields must be unavailable')
        return self

class Inspection(Model):
    product_id: str = Field(min_length=1, max_length=50, pattern=r'^\S+$')
    timestamp: datetime | None = None
    source: Literal['SIMULATION','REAL','UNKNOWN'] = 'UNKNOWN'
    result: Literal['OK','NG','ERROR','TIMEOUT']
    sorted_to: Literal['OK','NG','UNKNOWN'] = 'UNKNOWN'
    defect_type: Literal['MISSING','BROKEN','WRONG_MODEL'] | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    inspection_time: float | None = Field(default=None, ge=0)
    camera_id: str | None = None
    model_version: str | None = None
    image_path: str | None = None
    pocket_counts: dict[str, int] | None = None

    @model_validator(mode='after')
    def consistency(self):
        if self.timestamp is not None and (self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None):
            raise ValueError('Inspection timestamp must include timezone')
        if self.result in ('ERROR','TIMEOUT') and self.sorted_to != 'UNKNOWN':
            raise ValueError('Failed inspection cannot confirm a sort')
        if self.result == 'NG' and not self.defect_type:
            raise ValueError('NG requires defect type')
        if self.result != 'NG' and self.defect_type:
            raise ValueError('Only NG can have a defect type')
        if any(value is not None and not value.strip() for value in (
                self.camera_id, self.model_version, self.image_path)):
            raise ValueError('Unknown Vision metadata must be null, not an empty string')
        return self

class Frame(Model):
    id: UUID = Field(default_factory=uuid4)
    run_id: UUID
    seq: int = Field(ge=0, strict=True)
    timestamp: datetime
    machine: Machine
    product_event: bool = False
    products: list[Inspection] = Field(default_factory=list, max_length=100)

    @model_validator(mode='after')
    def consistency(self):
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError('Timestamp must include timezone')
        if self.product_event and self.products:
            raise ValueError('Supply a trigger or completed products, not both')
        ids = [p.product_id for p in self.products]
        if len(set(ids)) != len(ids):
            raise ValueError('Duplicate product in frame')
        if self.products and (not self.machine.connected or self.machine.running is not True):
            raise ValueError('Products require a connected, running machine')
        return self
