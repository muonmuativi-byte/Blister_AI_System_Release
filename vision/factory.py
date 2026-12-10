"""Validated Vision runtime source selection and adapter construction."""
import os
from enum import Enum

from core import settings as _settings  # Load project .env with environment precedence.
from vision.interface import VisionInterface
from vision.simulator import SimulatedVision

VISION_SOURCE_ENV = 'BLISTER_VISION_SOURCE'


class VisionSource(str, Enum):
    SIMULATION = 'SIMULATION'
    REAL = 'REAL'


class VisionConfigurationError(ValueError):
    """The requested Vision runtime source is invalid or unavailable."""


def parse_vision_source(value: str) -> VisionSource:
    """Parse one explicit source; malformed values never fall back to simulation."""
    try:
        return VisionSource(value)
    except (TypeError, ValueError) as exc:
        raise VisionConfigurationError(
            f'Invalid {VISION_SOURCE_ENV}={value!r}; expected SIMULATION or REAL. '
            'The Gateway will not fall back to simulation.'
        ) from exc


def configured_vision_source() -> VisionSource:
    """Resolve process/.env configuration; only absence defaults to SIMULATION."""
    value = os.getenv(VISION_SOURCE_ENV)
    return VisionSource.SIMULATION if value is None else parse_vision_source(value)


def create_vision(source: VisionSource) -> VisionInterface:
    """Create the selected adapter without cross-source fallback."""
    if source is VisionSource.SIMULATION:
        return SimulatedVision()
    if source is VisionSource.REAL:
        raise VisionConfigurationError(
            'REAL Vision source was requested, but a REAL Vision adapter is not implemented '
            f'or configured. Use {VISION_SOURCE_ENV}=SIMULATION, or omit the setting, '
            'to run the simulator.'
        )
    raise VisionConfigurationError('Unsupported Vision source object; expected VisionSource.')
