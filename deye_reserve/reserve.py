"""Back-tested: a finer reserve, from how often and how long the grid had failed that month, only kept more in
summer for no less risk."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Mapping, Optional, Sequence

from deye_reserve.planner import Outage, Params
from deye_reserve.timeutil import KYIV_TZ

LEAD = timedelta(hours=3)               # known this early, the battery can still be charged for it
MIN_LOST = timedelta(minutes=25)        # the sun makes false ones that are shorter
JOIN = timedelta(minutes=10)
WINDOW = timedelta(days=3)
FULL_AT_H = 8
MEMORY_DAYS = 7                         # a day without outages inside a season is no reason to relax


@dataclass(frozen=True)
class Lost:
    start: datetime
    end: datetime
    surprise_h: Optional[float]     # None: the journal had no schedule from before it

    @classmethod
    def from_line(cls, line: Mapping) -> "Lost":
        return cls(datetime.fromisoformat(line["start"]), datetime.fromisoformat(line["end"]), line["surprise_h"])


@dataclass(frozen=True)
class Reserve:
    soc: int
    scheduled_h: float
    covers_h: Optional[float]       # at the mean load, with no sun

    def line(self) -> str:
        why = f"за графіком до {self.scheduled_h:.1f} год без світла на добу" if self.scheduled_h \
            else "графіків немає, мінімум на випадок аварії"
        return f"Запас {self.soc}%: {why}" + (f"; вистачить приблизно на {self.covers_h:.0f} год" if self.covers_h else "")


def grid_lost(item: Mapping) -> bool:
    """Deye's history has no grid flag: without the grid the import reads 0 W, and with it at least some 10 W."""
    return item.get("wirePower") == 0 and not item.get("purchasePower")


def find_lost(items: Iterable[Mapping]) -> list[Outage]:
    points = sorted({float(i["timeStamp"]): grid_lost(i) for i in items if i.get("wirePower") is not None}.items())
    found, start, back = [], None, None
    for stamp, lost in points:
        at = datetime.fromtimestamp(stamp, timezone.utc)
        if lost:
            start, back = start or at, None
        elif start is not None:
            back = back or at
            if at - back >= JOIN:
                found.append((start, back))
                start = back = None
    return [(a, b) for a, b in found if b - a >= MIN_LOST]


def surprise(lost: Outage, announced: Sequence[Outage]) -> float:
    start, end = lost
    known = sum(max(0.0, (min(end, b) - max(start, a)).total_seconds()) for a, b in announced)
    return max(0.0, (end - start).total_seconds() - known) / 3600


def with_surprises(lost: Sequence[Outage], rows: Sequence[dict]) -> list[Lost]:
    replans = [(datetime.fromisoformat(r["at"]), r["outages"]) for r in rows
               if r.get("kind") == "replan" and r.get("outages") is not None]
    out = []
    for a, b in lost:
        before = [outages for at, outages in replans if a - LEAD - WINDOW <= at <= a - LEAD]
        known = [(datetime.fromisoformat(x), datetime.fromisoformat(y)) for x, y in before[-1]] if before else []
        out.append(Lost(a, b, round(surprise((a, b), known), 2) if before else None))
    return out


def new_ones(found: Sequence[Outage], old: Sequence[Lost]) -> list[Outage]:
    return [(a, b) for a, b in found if not any(a < o.end and o.start < b for o in old)]


def hours_off(outages: Sequence[Outage], day: date) -> float:
    """Past hours count too: the reserve must not fall as the day goes on."""
    start, end = (datetime.combine(day + timedelta(days=k), time(0), KYIV_TZ) for k in (0, 1))
    return sum(max(0.0, (min(b, end) - max(a, start)).total_seconds()) for a, b in outages) / 3600


def remember(scheduled: Mapping[str, float], outages: Sequence[Outage], today: date) -> dict[str, float]:
    days = {d: h for d, h in scheduled.items() if (today - timedelta(days=MEMORY_DAYS)).isoformat() <= d <= today.isoformat()}
    now, tomorrow = today.isoformat(), today + timedelta(days=1)
    return {**days, now: max(days.get(now, 0.0), round(hours_off(outages, today), 2)),
            tomorrow.isoformat(): round(hours_off(outages, tomorrow), 2)}


def reserve(scheduled: Mapping[str, float], load_mean: Optional[Mapping[int, float]], params: Params) -> Reserve:
    worst = max(scheduled.values(), default=0.0)
    soc = params.day_floor + (params.day_floor_max - params.day_floor) * min(1.0, worst / FULL_AT_H)
    soc = min(params.day_floor_max, math.ceil(soc / 5) * 5)
    load_kw = sum(load_mean.values()) / 24000 if load_mean else 0.0
    kept = (soc - params.shutdown_soc) / 100 * params.capacity_kwh * params.efficiency
    return Reserve(soc, worst, round(kept / load_kw, 1) if load_kw else None)
