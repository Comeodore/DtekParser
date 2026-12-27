from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional

from app.dtek.models import Outage, Snapshot
from app.engine.periods import outage_periods
from app.timeutil import KYIV_TZ, format_moment

Window = tuple[datetime, datetime]


@dataclass(frozen=True)
class Actual:
    on: bool
    since: Optional[datetime]   # None when the source keeps no history


@dataclass(frozen=True)
class Expected:
    state: str                  # "off", "maybe" (only some of the house's lines are off) or "on"
    start: Optional[datetime] = None


def schedule_windows(snapshot: Snapshot, now: datetime) -> Optional[list[list[Window]]]:
    today = now.astimezone(KYIV_TZ).date()
    day = snapshot.day(today)
    if snapshot.schedules_suspended or day is None or not day.lines:
        return None
    midnight = datetime.combine(today, time(), KYIV_TZ)
    return [[(midnight + timedelta(minutes=start), midnight + timedelta(minutes=end))
             for start, end in outage_periods(line.slots)] for line in day.lines]


def current_windows(lines: list[list[Window]], now: datetime) -> list[Window]:
    found = []
    for windows in lines:
        current = next((w for w in windows if w[0] <= now < w[1]), None)
        if current is not None:
            found.append(current)
    return found


def _in_force(outage: Optional[Outage], now: datetime) -> bool:
    if outage is None:
        return False
    return (outage.start_at is None or outage.start_at <= now) and (outage.end_at is None or now < outage.end_at)


def expected_now(snapshot: Snapshot, lines: Optional[list[list[Window]]], now: datetime) -> Optional[Expected]:
    if _in_force(snapshot.outage, now):
        return Expected("off", snapshot.outage.start_at)
    if lines is None:
        return None
    current = current_windows(lines, now)
    if not current:
        return Expected("on")
    return Expected("off" if len(current) == len(lines) else "maybe", min(w[0] for w in current))


def judge(actual: Actual, expected: Expected, snapshot: Snapshot, lines: Optional[list[list[Window]]],
          now: datetime) -> str:
    if expected.state == "maybe" or actual.on == (expected.state == "on"):
        return "agree"
    if actual.since is None:
        return "differs"
    if actual.on:
        if expected.start is None:
            return "differs"
        return "early" if actual.since >= expected.start else "not_yet"
    outage = snapshot.outage
    ended = any(actual.since < w[1] <= now for windows in (lines or []) for w in windows) or (
        outage is not None and outage.end_at is not None and actual.since < outage.end_at <= now)
    return "late" if ended else "unscheduled"


def power_status(actual: Optional[Actual], snapshot: Optional[Snapshot], now: datetime, lang: str) -> Optional[dict]:
    if actual is None:
        return None
    lines = schedule_windows(snapshot, now) if snapshot is not None else None
    expected = expected_now(snapshot, lines, now) if snapshot is not None else None
    since = actual.since
    return {
        "state": "on" if actual.on else "off",
        "since": format_moment(since, now.astimezone(KYIV_TZ).date(), lang) if since is not None else None,
        "since_at": since.isoformat() if since else None,
        "verdict": judge(actual, expected, snapshot, lines, now) if expected is not None else None,
    }
