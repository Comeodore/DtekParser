"""Deye Cloud's 100k calls a month are shared with other stations: polls follow the logger's uploads.
device/latest, not station/latest, which Deye refreshes at most every 5 minutes."""
from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Optional, Protocol

import aiohttp

from app.config import DeyeConfig
from app.dtek.models import Snapshot
from app.inverter.archive import ReadingArchive
from app.inverter.grid_day import GridDay
from app.inverter.reading import STALE_S, DeyeError, InverterReading, parse_device_latest  # noqa: F401
from app.notify.router import Router
from app.power.state import PowerState, PowerStatus, PowerTransition, next_state
from app.power.verdict import Actual
from app.storage.store import Store
from app.timeutil import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)

GRID_SLOT = 2


class DeyeRateLimited(DeyeError):
    pass


class DeyeCloud:
    TOKEN_MARGIN_S = 24 * 3600

    def __init__(self, config: DeyeConfig, session: aiohttp.ClientSession):
        self._config = config
        self._session = session
        self._token: Optional[str] = None
        self._token_until = 0.0
        self._token_expires: Optional[datetime] = None     # wall clock, for the reserve
        self._device_sn = config.device_sn

    async def _post(self, path: str, body: dict, token: Optional[str] = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with self._session.post(f"{self._config.base_url}/v1.0/{path}", json=body, headers=headers) as r:
            if r.status == 429:
                raise DeyeRateLimited(f"{path}: rate limited")
            if r.status >= 400:
                raise DeyeError(f"{path}: HTTP {r.status}")
            data = await r.json(content_type=None)
        if not data.get("success"):
            raise DeyeError(f"{path}: {data.get('code')} {data.get('msg')}")
        return data

    def _has_token(self) -> bool:
        return self._token is not None and time.monotonic() < self._token_until

    async def _auth(self) -> str:
        if self._has_token():
            return self._token
        data = await self._post(f"account/token?appId={self._config.app_id}", {
            "appSecret": self._config.app_secret,
            "email": self._config.email,
            "password": self._config.password_sha256,
        })
        self._token = data["accessToken"]
        lifetime = max(0.0, float(data.get("expiresIn") or 0) - self.TOKEN_MARGIN_S)
        self._token_until = time.monotonic() + lifetime
        self._token_expires = datetime.now(KYIV_TZ) + timedelta(seconds=lifetime)
        logger.info("Deye Cloud token obtained")
        return self._token

    def shared_token(self) -> Optional[tuple[str, datetime]]:
        if not self._has_token() or self._token_expires is None:
            return None
        return self._token, self._token_expires

    async def _call(self, path: str, body: dict) -> dict:
        cached = self._has_token()
        try:
            return await self._post(path, body, await self._auth())
        except DeyeRateLimited:
            raise
        except DeyeError:
            if not cached:
                raise
            # Deye answers a revoked token like any other failure.
            self._token = None
            return await self._post(path, body, await self._auth())

    async def _inverter(self) -> str:
        if self._device_sn is None:
            data = await self._call("station/device", {"stationIds": [self._config.station_id], "page": 1, "size": 20})
            inverters = [d for d in data.get("deviceListItems") or [] if d.get("deviceType") == "INVERTER"]
            if not inverters:
                raise DeyeError(f"station {self._config.station_id} has no inverter")
            self._device_sn = inverters[0]["deviceSn"]
            logger.info(f"Deye station {self._config.station_id}: inverter {self._device_sn}")
        return self._device_sn

    async def latest(self) -> Fetch:
        """One call for all inverters: Deye's quota counts calls, not devices."""
        sn = await self._inverter()
        others = [other for _, other in self._config.batteries]
        data = await self._call("device/latest", {"deviceList": [sn, *others]})
        readings = {}
        for item in data.get("deviceDataList") or []:
            try:
                readings[item.get("deviceSn")] = parse_device_latest(item, self._config.min_grid_voltage)
            except DeyeError as e:
                # A battery inverter without data must not cost the main reading.
                logger.debug(f"Deye: skipping {item.get('deviceSn')}: {e}")
        main = readings.pop(sn, None)
        if main is None:
            raise DeyeError(f"device/latest returned nothing for {sn}")
        items = {item["deviceSn"]: item for item in data.get("deviceDataList") or [] if item.get("deviceSn")}
        return Fetch(main, readings, items, sn)


def _collected(item: Optional[dict]) -> float:
    try:
        return float((item or {}).get("collectionTime") or 0)
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class Fetch:
    main: InverterReading
    others: dict[str, InverterReading]     # by device SN
    # Unparsed, by device SN: the reserve's page parses them as here.
    items: dict[str, dict] = field(default_factory=dict)
    main_sn: Optional[str] = None


class Reader(Protocol):
    async def latest(self) -> Fetch: ...


class InverterMonitor:
    STALE_S = STALE_S
    MAX_BACKOFF_S = 15 * 60
    # Measured on the krem logger, until readings show the real rhythm.
    CADENCE_S = 72.0
    # Deye Cloud has a reading 12-54 s after the logger took it (measured).
    INGEST_S = 40.0
    RETRY_S = 15.0
    MAX_RETRIES = 1
    MIN_WAIT_S = 5.0

    def __init__(
        self,
        config: DeyeConfig,
        clock: Callable[[], datetime] = now_kyiv,
        store: Optional[Store] = None,
        router: Optional[Router] = None,
        snapshot: Callable[[], Optional[Snapshot]] = lambda: None,
        on_messages: Optional[Callable[[], None]] = None,
        on_grid: Optional[Callable[[PowerTransition], None]] = None,
        grid_day_path: Optional[str] = None,
        on_change: Callable[[], None] = lambda: None,
        archive: Optional[ReadingArchive] = None,
    ):
        self.config = config
        self._archive = archive
        self.source = config.source
        self._clock = clock
        self.grid_day = GridDay(config.night_start_h, config.night_end_h, grid_day_path)
        self._store = store
        self._router = router
        self._snapshot = snapshot
        self._on_messages = on_messages
        self._on_grid = on_grid
        self._on_change = on_change
        self._grid: Optional[PowerState] = None
        self.cloud: Optional[DeyeCloud] = None
        self.latest: Optional[InverterReading] = None
        self.batteries: dict[str, InverterReading] = {}     # by DEYE_BATTERIES name
        self.items: dict[str, dict] = {}
        self.main_sn: Optional[str] = None
        self.last_success: Optional[datetime] = None
        self.last_error = ""
        self.failures = 0
        self._gaps: deque[float] = deque(maxlen=5)
        self._misses = 0    # polls in a row that found no newer reading
        self.calls = 0
        self.readings = 0
        self.last_lag_s: Optional[float] = None

    @property
    def grid(self) -> Optional[PowerState]:
        return self._grid

    @property
    def cadence(self) -> float:
        """A median, so an upload the logger skipped does not double it."""
        return statistics.median(self._gaps) if self._gaps else self.CADENCE_S

    def next_wait(self, now: datetime) -> float:
        """After one retry polls keep to the upload slots: an offline logger costs no more than plain polling."""
        if self.latest is None:
            return self.config.interval
        due = self.latest.at + timedelta(seconds=self.cadence + self.INGEST_S)
        until_due = (due - now).total_seconds()
        if until_due > 0:
            # Capped, so a logger clock running ahead cannot park the poller.
            return max(self.MIN_WAIT_S, min(until_due, self.cadence + self.INGEST_S))
        if self._misses <= self.MAX_RETRIES:
            return self.RETRY_S
        return max(self.MIN_WAIT_S, self.cadence - (-until_due % self.cadence))

    async def run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            cloud = DeyeCloud(self.config, session)
            self.cloud = cloud
            while True:
                await asyncio.sleep(await self.poll(cloud))

    async def poll(self, reader: Reader) -> float:
        self.calls += 1
        try:
            fetch = await reader.latest()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.failures += 1
            self.last_error = f"{type(e).__name__}: {e}"
            if self.failures == 1 or self.failures % 10 == 0:
                logger.warning(f"Deye fetch failed ({self.failures} in a row): {self.last_error}")
            return min(self.config.interval * 2 ** min(self.failures, 4), self.MAX_BACKOFF_S)
        for name, sn in self.config.batteries:
            other = fetch.others.get(sn)
            if other is not None and (name not in self.batteries or other.at >= self.batteries[name].at):
                self.batteries[name] = other
        for sn, item in fetch.items.items():
            if _collected(item) >= _collected(self.items.get(sn)):
                self.items[sn] = item
        self.main_sn = fetch.main_sn or self.main_sn
        reading = fetch.main
        if self.latest is not None and reading.at > self.latest.at:
            gap = (reading.at - self.latest.at).total_seconds()
            if 20 <= gap <= 900:
                self._gaps.append(gap)
        if self.failures:
            logger.info(f"Deye fetch recovered after {self.failures} failures")
        now = self._clock()
        fresh = self.latest is None or reading.at > self.latest.at
        if fresh:
            self.readings += 1
            self.last_lag_s = round((now - reading.at).total_seconds())
            self._misses = 0
            self.grid_day.follow(self.latest, reading)
            if self._archive is not None and fetch.main_sn in fetch.items:
                self._archive.add(fetch.items[fetch.main_sn])
        else:
            self._misses += 1
        if self.latest is None or reading.at >= self.latest.at:
            self.latest = reading
        self.last_success = now
        self.last_error = ""
        self.failures = 0
        if fresh and self._store is not None:
            try:
                await self._follow_grid(reading, now)
            except Exception as e:
                logger.warning(f"Deye grid state not saved: {type(e).__name__}: {e}")
        self._on_change()
        return self.next_wait(self.last_success)

    async def restore(self) -> None:
        self.grid_day.restore()
        if self._store is None:
            return
        async with self._store.transaction() as tx:
            self._grid = await tx.load_power_state(GRID_SLOT)
        if self._grid:
            logger.info(f"Deye grid state from DB: {self._grid.status.name} since {self._grid.since.astimezone(KYIV_TZ)}")

    async def _follow_grid(self, reading: InverterReading, now: datetime) -> None:
        status = PowerStatus.ON if reading.grid_present else PowerStatus.OFF
        if self._grid is not None and status == self._grid.status:
            return
        battery = f"{round(reading.soc)}%" if reading.soc is not None else "N/A"
        async with self._store.transaction() as tx:
            stored = await tx.load_power_state(GRID_SLOT)
            # A reading is about a minute old: judged at its own time.
            state, transition = next_state(stored, status, reading.at, reading.at, battery)
            if state != stored:
                await tx.save_power_state(state, GRID_SLOT)
            messages = []
            if transition is not None and self.config.notify_grid and self._router is not None:
                messages = self._router.for_grid(self.source, transition, self._snapshot(), now)
            await tx.enqueue(messages)
        self._grid = state
        if transition is None:
            logger.info(f"Deye grid state initialised: {state.status.name}")
            return
        logger.info(f"Deye: grid {'back' if transition.status is PowerStatus.ON else 'lost'} at {self.source} "
                    f"at {transition.at.astimezone(KYIV_TZ):%H:%M:%S} ({reading.grid_v} V)")
        if messages and self._on_messages:
            self._on_messages()
        if self._on_grid:
            self._on_grid(transition)

    def payload(self, now: datetime) -> Optional[dict]:
        if self.latest is None:
            return None
        body = self.latest.to_dict(now, self.STALE_S)
        body["grid_night_kwh"], body["grid_day_kwh"] = self.grid_day.split(self.latest) or (None, None)
        return body

    def actual(self, now: datetime) -> Optional[Actual]:
        reading = self.latest
        if reading is None or (now - reading.at).total_seconds() > self.STALE_S:
            return None
        grid = self._grid
        known = grid is not None and (grid.status is PowerStatus.ON) == reading.grid_present
        return Actual(reading.grid_present, grid.since if known else None)

    def batteries_actual(self, now: datetime) -> Optional[Actual]:
        fresh = {r.grid_present for r in self.batteries.values() if (now - r.at).total_seconds() <= self.STALE_S}
        if len(fresh) != 1:
            return None
        return Actual(fresh.pop(), None)

    def reserve_access(self) -> Optional[dict]:
        shared = self.cloud.shared_token() if self.cloud is not None else None
        if shared is None or not self.config.batteries:
            return None
        token, expires = shared
        return {
            "token": token,
            "expires_at": int(expires.timestamp() * 1000),
            "base_url": self.config.base_url,
            "batteries": [list(pair) for pair in self.config.batteries],
            "min_grid_voltage": self.config.min_grid_voltage,
        }

    def reserve_items(self, source: str) -> Optional[list[dict]]:
        serials = []
        if source == self.source and self.main_sn:
            serials.append(self.main_sn)
        if source == self.config.batteries_source:
            serials += [sn for _, sn in self.config.batteries]
        items = [self.items[sn] for sn in serials if sn in self.items]
        return items or None

    def batteries_payload(self, now: datetime) -> list[dict]:
        rows = []
        for name, _ in self.config.batteries:
            reading = self.batteries.get(name)
            if reading is not None:
                rows.append({
                    "name": name,
                    "soc": reading.soc,
                    "battery_w": reading.battery_w,
                    "stale": (now - reading.at).total_seconds() > self.STALE_S,
                })
        return rows
