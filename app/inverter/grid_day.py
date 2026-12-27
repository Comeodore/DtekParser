"""Deye's DailyEnergyPurchased counts from the inverter's midnight: night = its 07:00 value + what came after 23:00.
The marks' format (payload, add) is shared with worker.js followGridDay."""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Optional

from app.timeutil import KYIV_TZ

if TYPE_CHECKING:
    from app.inverter.deye import InverterReading

logger = logging.getLogger(__name__)


class GridDay:
    MAX_GAP = timedelta(minutes=10)

    def __init__(self, night_start_h: int, night_end_h: int, path: Optional[str] = None):
        self.night_start_h = night_start_h
        self.night_end_h = night_end_h
        self._path = path
        self._day: Optional[date] = None
        self._marks: dict[int, float] = {}      # hour → the counter then, on self._day
        self._restored = False

    def restore(self) -> None:
        self._restored = True
        if self._path is None or not os.path.exists(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                saved = json.load(f)
            self._day = date.fromisoformat(saved["day"])
            self._marks = {int(h): float(v) for h, v in saved["marks"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning(f"Grid day split not restored from {self._path}: {type(e).__name__}: {e}")

    def follow(self, before: Optional[InverterReading], reading: InverterReading) -> None:
        if before is None or before.grid_today_kwh is None or reading.grid_today_kwh is None:
            return
        a, b = before.at.astimezone(KYIV_TZ), reading.at.astimezone(KYIV_TZ)
        if a.date() != b.date() or b - a > self.MAX_GAP:
            return
        for hour in (self.night_end_h, self.night_start_h):
            if a < datetime.combine(b.date(), time(hour), KYIV_TZ) <= b:
                if self._day != b.date():
                    self._day, self._marks = b.date(), {}
                self._marks[hour] = before.grid_today_kwh
                logger.info(f"Grid today at {hour:02d}:00: {before.grid_today_kwh} kWh")
                self._save()

    def payload(self) -> dict:
        return {"day": self._day.isoformat() if self._day else None,
                "marks": {str(h): v for h, v in self._marks.items()},
                "night_start_h": self.night_start_h, "night_end_h": self.night_end_h}

    def add(self, day: Optional[str], marks: Optional[dict]) -> None:
        try:
            when = date.fromisoformat(day) if day else None
            noted = {int(h): float(v) for h, v in (marks or {}).items()}
        except (TypeError, ValueError, AttributeError):
            return
        if when is None or (self._day is not None and when < self._day):
            return
        if when != self._day:
            self._day, self._marks = when, {}
        self._marks.update(noted)

    def fill(self, day: Optional[str], marks: Optional[dict]) -> list[int]:
        try:
            when = date.fromisoformat(day) if day else None
            noted = {int(h): float(v) for h, v in (marks or {}).items()}
        except (TypeError, ValueError, AttributeError):
            return []
        if not self._restored:
            # A claim can come before the monitor restores: restore first, or saving loses the file's marks.
            self.restore()
        if when is None or not noted or (self._day is not None and when < self._day):
            return []
        if when != self._day:
            self._day, self._marks = when, {}
        taken = sorted(h for h in noted if h not in self._marks)
        if taken:
            self._marks.update({h: noted[h] for h in taken})
            self._save()
        return taken

    def split(self, reading: InverterReading) -> Optional[tuple[float, float]]:
        total = reading.grid_today_kwh
        if total is None:
            return None
        t = reading.at.astimezone(KYIV_TZ)
        if t.hour < self.night_end_h:
            return total, 0.0
        marks = self._marks if self._day == t.date() else {}
        morning = marks.get(self.night_end_h)
        evening = total if t.hour < self.night_start_h else marks.get(self.night_start_h)
        # The inverter's midnight can be off Kyiv's: a counter that went back makes no split.
        if morning is None or evening is None or not morning <= evening <= total:
            return None
        return round(morning + total - evening, 2), round(evening - morning, 2)

    def _save(self) -> None:
        if self._path is None:
            return
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"day": self._day.isoformat(), "marks": {str(h): v for h, v in self._marks.items()}}, f)
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning(f"Grid day split not saved to {self._path}: {e}")
