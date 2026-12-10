"""Validated PLC runtime source selection and adapter construction."""
import os
from enum import Enum

from core import settings as _settings  # Load project .env with environment precedence.
from gateway.plc.fake_plc import FakePLC
from gateway.plc.interface import PLCInterface

PLC_SOURCE_ENV = 'BLISTER_PLC_SOURCE'


class PLCSource(str, Enum):
    SIMULATION = 'SIMULATION'
    REAL = 'REAL'


class PLCConfigurationError(ValueError):
    """The requested PLC runtime source is invalid or unavailable."""


def parse_plc_source(value: str) -> PLCSource:
    """Parse one explicit source; malformed values never fall back to simulation."""
    try:
        return PLCSource(value)
    except (TypeError, ValueError) as exc:
        raise PLCConfigurationError(
            f'Invalid {PLC_SOURCE_ENV}={value!r}; expected SIMULATION or REAL. '
            'The Gateway will not fall back to simulation.'
        ) from exc


def configured_plc_source() -> PLCSource:
    """Resolve process/.env configuration; only absence defaults to SIMULATION."""
    value = os.getenv(PLC_SOURCE_ENV)
    return PLCSource.SIMULATION if value is None else parse_plc_source(value)


def create_plc(source: PLCSource) -> PLCInterface:
    """Create the selected adapter without cross-source fallback."""
    if source is PLCSource.SIMULATION:
        return FakePLC()
    if source is PLCSource.REAL:
        raise PLCConfigurationError(
            'REAL PLC mode was requested, but a real PLC adapter is not implemented '
            f'or configured. Use {PLC_SOURCE_ENV}=SIMULATION, or omit the setting, '
            'to run the simulator.'
        )
    raise PLCConfigurationError('Unsupported PLC source object; expected PLCSource.')
