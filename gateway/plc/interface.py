"""Normalized contract shared by simulated and future physical PLC adapters."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict

CommunicationState = Literal['CONNECTED', 'DISCONNECTED', 'ERROR']


class MachineSnapshot(TypedDict):
    """Current normalized telemetry fields supported by the gateway."""

    position_x: float | None
    speed: float | None
    counter: int | None
    # Keep the established 0/1 wire value; None is unavailable.
    alarm: int | None
    running: bool | None
    servo_ready: bool | None
    connected: bool


@dataclass(frozen=True, slots=True)
class AdapterHealth:
    """Communication health only; never machine, servo or safety state."""

    state: CommunicationState
    last_success_at: datetime | None = None
    last_error: str | None = None

    def __post_init__(self):
        if self.state not in ('CONNECTED', 'DISCONNECTED', 'ERROR'):
            raise ValueError('Unsupported adapter communication state')
        if self.last_success_at is not None and (
                self.last_success_at.tzinfo is None or self.last_success_at.utcoffset() is None):
            raise ValueError('Adapter last-success timestamp must include timezone')


@dataclass(frozen=True, slots=True)
class ProductEvent:
    """Marker for one newly observed product trigger.

    Hardware correlation fields remain outside SW-H1A because no verified
    cycle/encoder contract exists yet.
    """


class PLCInterface(ABC):
    @abstractmethod
    def read_data(self) -> MachineSnapshot:
        """Return one normalized machine telemetry snapshot."""
        raise NotImplementedError

    @abstractmethod
    def read_product_event(self) -> ProductEvent | None:
        """Return and consume the event observed with the latest snapshot."""
        raise NotImplementedError

    @abstractmethod
    def get_health(self) -> AdapterHealth:
        """Return the latest adapter communication health observation."""
        raise NotImplementedError
