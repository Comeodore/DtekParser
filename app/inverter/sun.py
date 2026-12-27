"""Counts as deye-reserve's P50 does: deye_reserve/inputs.py combine_forecast explains the models and the factor."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import statistics
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Awaitable, Callable, Mapping, Optional, Sequence

from app.timeutil import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)

URL = "https://api.open-meteo.com/v1/forecast"
# Hours that can have sun in Kyiv in any season.
DAYLIGHT = frozenset(range(4, 22))


@dataclass(frozen=True)
class SunConfig:
    latitude: float
    longitude: float
    tilt: float
    azimuth: float
    pv_per_gti: float
    models: tuple[str, ...]

    def query(self) -> dict:
        return {"latitude": self.latitude, "longitude": self.longitude, "tilt": self.tilt, "azimuth": self.azimuth,
                "timezone": "Europe/Kyiv", "hourly": "global_tilted_irradiance", "forecast_days": 3,
                "models": ",".join(self.models)}

    def source(self) -> dict:
        return {"query": self.query(), "pv_per_gti": self.pv_per_gti}


def hourly(answer: Mapping, pv_per_gti: float) -> dict[str, float]:
    """Open-Meteo's radiation is the mean of the hour before its stamp. Models have gaps (UKMO beyond ~2 days)."""
    table = answer.get("hourly") or {}
    hours = [datetime.fromisoformat(stamp) - timedelta(hours=1) for stamp in table.get("time") or []]
    models = [values for name, values in table.items() if name != "time"]
    out: dict[str, float] = {}
    for day in {h.date() for h in hours}:
        rows = [i for i, h in enumerate(hours) if h.date() == day]
        whole = [values for values in models if all(values[i] is not None for i in rows)]
        if whole and DAYLIGHT <= {hours[i].hour for i in rows}:
            out.update({f"{hours[i]:%Y-%m-%dT%H}": statistics.median(v[i] for v in whole) * pv_per_gti for i in rows})
    return out


def daily(hours: Mapping[str, float]) -> dict[str, float]:
    days: dict[str, float] = {}
    for hour in sorted(hours):
        days[hour[:10]] = days.get(hour[:10], 0.0) + hours[hour] / 1000
    return {day: round(kwh, 2) for day, kwh in days.items()}


def keep_past(new: Mapping[str, float], old: Mapping[str, float], now: datetime) -> dict[str, float]:
    """A new run rewrites the sun that has been: today's total would move after sunset for nothing."""
    current = f"{now.astimezone(KYIV_TZ):%Y-%m-%dT%H}"
    return {hour: old.get(hour, watts) if hour < current else watts for hour, watts in new.items()}


class SunForecast:
    # As deye-reserve: the morning's model runs for the day ahead, the evening's for tomorrow.
    AT: Sequence[time] = (time(5, 30), time(22, 0))
    RETRY = timedelta(minutes=15)
    TIMEOUT_S = 30.0

    def __init__(self, config: SunConfig, path: Optional[str] = None, on_change: Callable[[], None] = lambda: None,
                 clock: Callable[[], datetime] = now_kyiv, fetch: Optional[Callable[[], Awaitable[dict]]] = None):
        self.config = config
        self._path = path
        self._on_change = on_change
        self._clock = clock
        self._fetch = fetch or self._ask
        self._hours: dict[str, float] = {}
        self._answer: Optional[dict] = None
        self.fetched_at: Optional[datetime] = None
        self._restore()

    def days(self, now: Optional[datetime] = None) -> dict[str, float]:
        today = (now or self._clock()).astimezone(KYIV_TZ).date().isoformat()
        return {day: kwh for day, kwh in daily(self._hours).items() if day >= today}

    def of(self, day: date) -> Optional[float]:
        return daily(self._hours).get(day.isoformat())

    def payload(self) -> Optional[dict]:
        """deye-reserve's input (/api/v1/inverter/sun): one forecast for both."""
        if self._answer is None or self.fetched_at is None:
            return None
        return {"fetched_at": self.fetched_at.isoformat(), "hourly": self._answer}

    def due(self, now: datetime) -> datetime:
        if self.fetched_at is None:
            return now
        last = self.fetched_at.astimezone(KYIV_TZ)
        return next(at for d in (0, 1) for t in self.AT
                    if (at := datetime.combine(last.date() + timedelta(days=d), t, KYIV_TZ)) > last)

    async def run(self) -> None:
        while True:
            now = self._clock()
            wait = self.due(now) - now
            if wait <= timedelta(0):
                wait = timedelta(0) if await self.refresh(now) else self.RETRY
            # In steps, so a clock that jumps or a machine that slept is noticed.
            await asyncio.sleep(min(max(wait.total_seconds(), 1.0), 600.0))

    async def refresh(self, now: datetime) -> bool:
        try:
            answer = await self._fetch()
            hours = hourly(answer, self.config.pv_per_gti)
            if not hours:
                raise ValueError("no whole day in the answer")
        except Exception as e:
            logger.warning(f"Sun forecast failed: {type(e).__name__}: {e}")
            return False
        self._hours, self._answer, self.fetched_at = keep_past(hours, self._hours, now), answer["hourly"], now
        self._save()
        logger.info(f"Sun forecast: {self.days(now)}")
        self._on_change()
        return True

    async def _ask(self) -> dict:
        # Imported here: dtek-brain bundles this module and has only the standard library.
        import aiohttp

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.TIMEOUT_S)) as session:
            async with session.get(URL, params=self.config.query()) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                return await r.json(content_type=None)

    def _restore(self) -> None:
        if self._path is None or not os.path.exists(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                saved = json.load(f)
            self._hours = {str(h): float(w) for h, w in saved["hours"].items()}
            self._answer = saved["answer"]
            self.fetched_at = datetime.fromisoformat(saved["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning(f"Sun forecast not restored from {self._path}: {type(e).__name__}: {e}")

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            with open(self._path + ".new", "w", encoding="utf-8") as f:
                json.dump({"fetched_at": self.fetched_at.isoformat(),
                           "hours": {h: round(w, 1) for h, w in self._hours.items()}, "answer": self._answer}, f)
            os.replace(self._path + ".new", self._path)
        except OSError as e:
            logger.warning(f"Sun forecast not saved: {e}")
