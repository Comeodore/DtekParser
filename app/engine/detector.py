from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from app.dtek.models import DaySchedule, Outage, Snapshot
from app.engine.events import Event, OutageChange, OutageEvent, ScheduleChange, ScheduleEvent
from app.timeutil import KYIV_TZ

# One odd answer must not give a false "no longer reports an outage" and then the same outage a minute later.
CLEAR_CONFIRMATIONS = 2
BASELINE_VERSION = 1


@dataclass
class Baseline:
    fingerprint: str
    days: dict[date, DaySchedule] = field(default_factory=dict)
    outage: Optional[Outage] = None
    clear_streak: int = 0

    def day(self, day: date) -> Optional[DaySchedule]:
        return self.days.get(day)

    def to_dict(self) -> dict:
        return {
            "version": BASELINE_VERSION,
            "fingerprint": self.fingerprint,
            "days": [d.to_dict() for d in self.days.values()],
            "outage": self.outage.to_dict() if self.outage else None,
            "clear_streak": self.clear_streak,
        }

    @classmethod
    def from_dict(cls, data: Optional[dict], fingerprint: Optional[str] = None) -> Optional["Baseline"]:
        """None as well for a baseline of another `fingerprint`, when one is given."""
        if not data or data.get("version") != BASELINE_VERSION or fingerprint not in (None, data["fingerprint"]):
            return None
        days = (DaySchedule.from_dict(d) for d in data.get("days", ()))
        return cls(
            fingerprint=data["fingerprint"],
            days={d.date: d for d in days},
            outage=Outage.from_dict(data.get("outage")),
            clear_streak=int(data.get("clear_streak", 0)),
        )


@dataclass(frozen=True)
class Detection:
    events: list[Event]
    baseline: Baseline
    initialized: bool = False


def watched_days(now: datetime) -> tuple[date, date]:
    today = now.astimezone(KYIV_TZ).date()
    return today, today + timedelta(days=1)


def detect(baseline: Optional[Baseline], snapshot: Snapshot, now: datetime, fingerprint: str) -> Detection:
    """A day `snapshot` lacks is no event: what is only missing from an answer is filled in by `hold` before."""
    watched = watched_days(now)

    if baseline is None or baseline.fingerprint != fingerprint:
        initial = Baseline(
            fingerprint=fingerprint,
            days={d: s for d in watched if (s := snapshot.day(d)) is not None},
            outage=snapshot.outage,
        )
        return Detection([], initial, initialized=True)

    events: list[Event] = []
    suspended = snapshot.schedules_suspended
    hour = now.astimezone(KYIV_TZ).hour
    days: dict[date, DaySchedule] = {}

    for day in watched:
        previous, current = baseline.day(day), snapshot.day(day)
        if current is None:
            continue
        days[day] = current
        if suspended:
            continue
        change = _classify(previous, current, hour if day == watched[0] else 0)
        if change is not None:
            events.append(ScheduleEvent(day, change, current, previous))

    outage, clear_streak, outage_events = _detect_outage(baseline, snapshot.outage)
    events.extend(outage_events)
    return Detection(events, Baseline(fingerprint, days, outage, clear_streak))


def _classify(previous: Optional[DaySchedule], current: DaySchedule, from_hour: int) -> Optional[ScheduleChange]:
    if previous is not None and previous.view(from_hour) == current.view(from_hour):
        return None
    had = previous is not None and previous.has_outages(from_hour)
    has = current.has_outages(from_hour)
    if has and not had:
        return ScheduleChange.PUBLISHED
    if had and not has:
        return ScheduleChange.CLEARED
    if had and has:
        return ScheduleChange.CHANGED
    return None


def _detect_outage(baseline: Baseline, current: Optional[Outage]) -> tuple[Optional[Outage], int, list[Event]]:
    previous = baseline.outage
    if current is None:
        if previous is None:
            return None, 0, []
        streak = baseline.clear_streak + 1
        if streak < CLEAR_CONFIRMATIONS:
            return previous, streak, []
        return None, 0, [OutageEvent(OutageChange.ENDED, None, previous)]

    if previous is None or _is_another_outage(previous, current):
        return current, 0, [OutageEvent(OutageChange.STARTED, current, previous)]
    if (current.kind, current.reason, current.schedules_suspended) != (
        previous.kind, previous.reason, previous.schedules_suspended
    ):
        return current, 0, [OutageEvent(OutageChange.UPDATED, current, previous)]
    if current.end != previous.end:
        return current, 0, [OutageEvent(OutageChange.RESTORATION_CHANGED, current, previous)]
    return current, 0, []


def _is_another_outage(previous: Outage, current: Outage) -> bool:
    return bool(previous.start and current.start and previous.start != current.start)
