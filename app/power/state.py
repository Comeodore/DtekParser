from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional


class PowerStatus(str, Enum):
    ON = "OK"
    OFF = "ALARM"


@dataclass(frozen=True)
class PowerState:
    status: PowerStatus
    since: datetime


@dataclass(frozen=True)
class PowerTransition:
    status: PowerStatus
    at: datetime
    previous_since: datetime
    battery: str

    @property
    def duration_seconds(self) -> float:
        return (self.at - self.previous_since).total_seconds()


# Venus /Ac/ActiveIn/Source via HA. In an outage it reads NOT_CONNECTED 0-2 s after the voltage drops to 0; while the
# GX has no data from the inverter (Remote VEConfigure, a GX restart) the voltage reads 0 too, but the input UNKNOWN.
INPUT_NOT_CONNECTED = "NOT_CONNECTED"
INPUT_UNKNOWN = "UNKNOWN"


def parse_voltage(raw: object, min_voltage: float) -> Optional[PowerStatus]:
    try:
        voltage = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return PowerStatus.ON if voltage >= min_voltage else PowerStatus.OFF


def parse_number(raw: object) -> Optional[float]:
    try:
        return float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def parse_battery(raw: object) -> str:
    try:
        return f"{round(float(raw))}%"  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "N/A"


def next_state(
    stored: Optional[PowerState],
    status: PowerStatus,
    changed_at: datetime,
    now: datetime,
    battery: str,
) -> tuple[PowerState, Optional[PowerTransition]]:
    """From HA, `changed_at` is the voltage's last_changed: exact for an outage, the last fluctuation for a restore."""
    if stored is None:
        return PowerState(status, min(changed_at, now)), None
    if status == stored.status:
        return stored, None

    at = min(max(changed_at, stored.since), now)
    transition = PowerTransition(status, at, stored.since, battery)
    return PowerState(status, at), transition
