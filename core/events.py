"""Normalized event contracts. Actor identity is trusted only by an internal caller."""
import json
from datetime import timezone
from typing import Literal
from uuid import UUID, uuid4
from pydantic import AwareDatetime, Field, JsonValue, field_validator, model_validator
from core.models import Model

Category = Literal['SYSTEM','MACHINE','VISION','ALARM','AUTH','REPORT']
Source = Literal['SIMULATION','REAL','SYSTEM']
EVENT_CATEGORIES = {
    'GATEWAY_STARTED':'SYSTEM', 'GATEWAY_STOPPED':'SYSTEM',
    'DATA_SOURCE_CONNECTED':'SYSTEM', 'DATA_SOURCE_DISCONNECTED':'SYSTEM',
    'MACHINE_RUN_STARTED':'MACHINE', 'MACHINE_RUN_ENDED':'MACHINE', 'MACHINE_RUN_INTERRUPTED':'MACHINE',
    'VISION_CONNECTED':'VISION', 'VISION_DISCONNECTED':'VISION',
    'ALARM_ACKNOWLEDGED':'ALARM', 'LOGIN_SUCCESS':'AUTH', 'LOGIN_FAILED':'AUTH',
    'LOGOUT':'AUTH', 'REPORT_EXPORTED':'REPORT',
}


class EventActor(Model):
    # No users FK or identity derived from request strings. Auth must resolve this later.
    id: str = Field(min_length=1,max_length=200)
    name: str | None = Field(default=None,min_length=1,max_length=200)

    @field_validator('id','name')
    @classmethod
    def nonblank(cls,value):
        if value is not None and not value.strip():
            raise ValueError('Actor must not be blank')
        return value


class Event(Model):
    event_id: UUID = Field(default_factory=uuid4)
    timestamp: AwareDatetime
    event_type: str
    category: Category
    source: Source
    message: str = Field(min_length=1,max_length=1000)
    collection_run_id: UUID | None = None
    machine_run_id: UUID | None = None
    actor: EventActor | None = None
    metadata: dict[str,JsonValue] = Field(default_factory=dict)

    @field_validator('timestamp')
    @classmethod
    def utc(cls,value):
        return value.astimezone(timezone.utc)

    @model_validator(mode='after')
    def consistent(self):
        if EVENT_CATEGORIES.get(self.event_type) != self.category:
            raise ValueError('Unknown event type or mismatched category')
        if not self.message.strip():
            raise ValueError('Event message must not be blank')
        if self.machine_run_id is not None and self.collection_run_id is None:
            raise ValueError('Machine event requires collection identity')
        if len(json.dumps(self.metadata,allow_nan=False).encode('utf-8')) > 8192:
            raise ValueError('Event metadata exceeds 8 KiB')
        return self


class EventQuery(Model):
    limit: int = Field(default=50,ge=1,le=200,strict=True)
    cursor: str | None = Field(default=None,min_length=1,max_length=1024)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    category: Category | None = None
    event_type: str | None = Field(default=None,max_length=80,pattern=r'^[A-Z][A-Z0-9_]*$')
    source: Source | None = None
    collection_run_id: UUID | None = None
    machine_run_id: UUID | None = None

    @field_validator('start','end')
    @classmethod
    def utc(cls,value):
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode='after')
    def ordered(self):
        if self.start is not None and self.end is not None and self.start > self.end:
            raise ValueError('Start must not be after end')
        return self
