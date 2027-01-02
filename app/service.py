from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

from app.channel import ChannelMonitor
from app.collector import SourceCollector, error_kind
from app.config import Settings
from app.dtek.client import BrowserPool, DtekSite
from app.edge import Edge
from app.energy import EnergyConfig, EnergyFeed
from app.heartbeat import Heartbeat
from app.inverter.archive import ReadingArchive
from app.inverter.deye import GRID_SLOT, InverterMonitor
from app.inverter.sun import SunForecast
from app.notify.outbox import Gateway, OutboxSender, TelegramGateway
from app.notify.router import Router
from app.power.state import PowerState, PowerStatus
from app.power.monitor import PowerMonitor
from app.reserve_hook import ReserveHook
from app.storage.postgres import PostgresStore
from app.timeutil import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)

POWER_SLOT = 1


async def supervise(name: str, factory: Callable[[], Awaitable[None]]) -> None:
    delay = 5.0
    while True:
        try:
            await factory()
            logger.error(f"{name} returned unexpectedly, restarting")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"{name} crashed, restarting in {delay:.0f}s")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 300.0)


class Service:
    LOCK_CHECK_S = 30.0
    HEARTBEAT_ID = "dtek-service"
    HEARTBEAT_EVERY_S = 30.0
    OUTBOX_STALE_S = 60.0
    # The logger loses its internet in the longer outages; silence beyond that is something else.
    INVERTER_SILENT = timedelta(hours=6)

    def __init__(self, settings: Settings, store=None, gateway: Optional[Gateway] = None,
                 energy: Optional[EnergyConfig] = None):
        self.settings = settings
        self.on_change: Callable[[str], None] = lambda source: None
        self.store = store if store is not None else PostgresStore(settings.database_url, settings.db_schema)
        self.router = Router(settings)
        self.gateway = gateway if gateway is not None else TelegramGateway(settings.bots, settings.dry_run)
        self.outbox = OutboxSender(self.store, self.gateway)
        self.pool = BrowserPool()
        self.reserve = ReserveHook(settings.reserve_url)
        reserve_source = settings.deye.source if settings.deye is not None else None
        self.edge = Edge(settings.edge_url, settings.edge_key, settings.bots) if settings.edge_url else None

        self.sites: dict[str, DtekSite] = {}
        self.collectors: dict[str, SourceCollector] = {}
        for cfg in settings.sources:
            site = DtekSite(self.pool, cfg.name, cfg.url, cfg.street, cfg.settlement,
                            state_path=os.path.join(settings.state_dir, f"state-{cfg.name}.json"))
            self.sites[cfg.name] = site
            self.collectors[cfg.name] = SourceCollector(
                cfg, site, self.store, self.router, settings.fetch_interval, on_messages=self.outbox.wake,
                on_schedule=(lambda stamp: self.reserve.fire("schedule", stamp)) if cfg.name == reserve_source else None,
                edge=self.edge, lines_path=os.path.join(settings.state_dir, f"lines-{cfg.name}.jsonl"),
                on_change=lambda name=cfg.name: self.on_change(name),
            )

        self.channels = {
            cfg.name: ChannelMonitor(cfg, self.store, self.router, edge=self.edge, on_messages=self.outbox.wake,
                                     snapshot=lambda collector=self.collectors[cfg.name]: collector.shown()[0],
                                     on_change=lambda name=cfg.name: self.on_change(name))
            for cfg in settings.sources if cfg.district is not None
        }

        self.power: Optional[PowerMonitor] = None
        self.energy: Optional[EnergyFeed] = None
        if energy is not None and settings.power is not None:
            self.energy = EnergyFeed(energy, self.store,
                                     current=lambda now: self.power.energy_reading(now) if self.power else None)
        if settings.power is not None:
            power_source = self.collectors[settings.power.source]
            self.power = PowerMonitor(
                settings.power, self.store, self.router, snapshot=lambda: power_source.shown()[0],
                on_messages=self.outbox.wake,
                energy=self.energy is not None, on_energy=self.energy.noted if self.energy else None,
                on_change=lambda: self.on_change(settings.power.source),
            )
        self.inverter: Optional[InverterMonitor] = None
        self.sun: Optional[SunForecast] = None
        if settings.deye is not None:
            inverter_source = self.collectors[settings.deye.source]
            self.inverter = InverterMonitor(
                settings.deye, store=self.store, router=self.router, snapshot=lambda: inverter_source.shown()[0],
                on_messages=self.outbox.wake,
                on_grid=lambda t: self.reserve.fire("grid", "back" if t.status is PowerStatus.ON else "lost"),
                grid_day_path=os.path.join(settings.state_dir, f"grid-day-{settings.deye.source}.json"),
                on_change=self._inverter_read,
                archive=ReadingArchive(os.path.join(settings.state_dir, "deye")),
            )
            if settings.sun is not None:
                self.sun = SunForecast(settings.sun, on_change=lambda: self.on_change(settings.deye.source),
                                       path=os.path.join(settings.state_dir, f"sun-{settings.deye.source}.json"))
            if self.edge is not None:
                inverter, shown_with = self.inverter, settings.deye.batteries_source
                self.edge.deye = lambda source: inverter.reserve_access() if source == shown_with else None
                self.edge.inverter = self.inverter_day
                self.edge.grid_marks = self.take_grid_marks
        if self.edge is not None:
            self.edge.power = self.power_state
            self.edge.readings = self.reserve_readings
        self._tasks: list[asyncio.Task] = []

    def _inverter_read(self) -> None:
        for source in {self.settings.deye.source, self.settings.deye.batteries_source} - {None}:
            self.on_change(source)

    def reserve_readings(self, source: str) -> dict:
        body = {}
        if self.power is not None and self.power.source == source:
            body["victron"] = self.power.reserve_victron(now_kyiv())
        if self.inverter is not None:
            body["deye_items"] = self.inverter.reserve_items(source)
        if source in self.channels:
            body["emergency"] = self.channels[source].state
        return {k: v for k, v in body.items() if v is not None}

    def take_grid_marks(self, source: str, marks: dict) -> None:
        if self.inverter is None or self.inverter.source != source:
            return
        taken = self.inverter.grid_day.fill(marks.get("day"), marks.get("marks"))
        if taken:
            logger.info(f"[{source}] grid today at {', '.join(f'{h:02d}:00' for h in taken)} taken from the reserve")

    def power_slots(self) -> list[tuple[str, int]]:
        slots = []
        if self.power is not None:
            slots.append((self.power.source, POWER_SLOT))
        if self.inverter is not None and self.inverter.config.notify_grid:
            slots.append((self.inverter.source, GRID_SLOT))
        return slots

    async def inverter_day(self, source: str) -> Optional[dict]:
        if self.inverter is None or self.inverter.source != source:
            return None
        body = {"grid_day": self.inverter.grid_day.payload()}
        if self.sun is not None:
            body.update(sun=self.sun.days(now_kyiv()), sun_source=self.sun.config.source())
        return body

    def power_state(self, source: str) -> Optional[PowerState]:
        if self.power is not None and self.power.source == source:
            return self.power.state
        if self.inverter is not None and self.inverter.config.notify_grid and self.inverter.source == source:
            return self.inverter.grid
        return None

    async def start(self) -> None:
        await self.store.connect()
        if self.edge is not None:
            # Before the power is watched again.
            await self.edge.take_back_power(self.store, self.power_slots(),
                                            energy_slot=POWER_SLOT if self.energy is not None else None)
        for collector in self.collectors.values():
            await collector.restore()
        for channel in self.channels.values():
            await channel.restore()
        if self.power is not None:
            await self.power.restore()
        if self.inverter is not None:
            await self.inverter.restore()

        self._spawn("outbox", self.outbox.run)
        for collector in self.collectors.values():
            self._spawn(f"collector[{collector.name}]", collector.run)
        for name, channel in self.channels.items():
            self._spawn(f"channel[{name}]", channel.run)
        if self.power is not None:
            self._spawn("power", self.power.run)
        if self.inverter is not None:
            self._spawn("inverter", self.inverter.run)
        if self.sun is not None:
            self._spawn("sun", self.sun.run)
        if self.energy is not None:
            self._spawn("energy", self.energy.run)
        self._spawn("heartbeat", self._heartbeat)
        if isinstance(self.store, PostgresStore):
            self._spawn("instance-lock", self._watch_lock)
        inverter = f"deye→{self.inverter.source}" if self.inverter else "off"
        logger.info(f"Service started: sources={list(self.collectors)}, power={'on' if self.power else 'off'}, "
                    f"inverter={inverter}, channel={'on' if self.channels else 'off'}, "
                    f"reserve={self.reserve.url or 'off'}, "
                    f"edge={self.edge.url if self.edge else 'off'}, energy={'on' if self.energy else 'off'}, "
                    f"dry_run={self.settings.dry_run}")

    def failing(self, now: Optional[datetime] = None) -> list[tuple[str, str, str]]:
        """A reason must stay the same while its trouble lasts: /metrics labels Grafana's alert with it."""
        now = now or now_kyiv()

        def since(moment: Optional[datetime]) -> str:
            return moment.astimezone(KYIV_TZ).strftime("%d.%m %H:%M") if moment else "the start"

        found = []
        for c in self.collectors.values():
            if c.alarming(now):
                kind = f" ({error_kind(c.first_error)})" if c.first_error else ""
                found.append((c.name, f"no DTEK data since {since(c.last_success)}{kind}", c.last_error))
        if self.power is not None and not self.power.connected:
            found.append(("power", f"Home Assistant not connected since {since(self.power.lost_at)}", ""))
        if self.outbox.last_cycle is None or time.monotonic() - self.outbox.last_cycle > self.OUTBOX_STALE_S:
            found.append(("outbox", "Telegram delivery loop is not cycling", ""))
        return found

    async def troubles(self, now: Optional[datetime] = None) -> list[tuple[str, str, str]]:
        now = now or now_kyiv()
        found = self.edge.troubles() if self.edge is not None else []
        if self.inverter is not None and self.inverter.latest is not None:
            at = self.inverter.latest.at
            if now - at > self.INVERTER_SILENT:
                found.append(("inverter", f"no reading of {self.inverter.source}'s since "
                                          f"{at.astimezone(KYIV_TZ):%d.%m %H:%M}", ""))
        found += [("channel", what, "") for channel in self.channels.values() if (what := channel.trouble(now))]
        found += [("deye-reserve", what, "") for what in await self.reserve.collecting()]
        return found

    def problems(self, now: Optional[datetime] = None) -> list[str]:
        return [f"{check}: {reason}" + (f": {error}" if error else "") for check, reason, error in self.failing(now)]

    async def _heartbeat(self) -> None:
        beat = Heartbeat(self.HEARTBEAT_ID, min_interval=0)
        reported: Optional[list[str]] = None
        await asyncio.sleep(self.HEARTBEAT_EVERY_S)
        while True:
            problems = self.problems()
            if problems:
                if problems != reported:
                    logger.warning("Heartbeat paused: " + "; ".join(problems))
            else:
                beat.pulse("ok")
                if reported:
                    logger.info("All checks pass again, heartbeat resumed")
            reported = problems
            await asyncio.sleep(self.HEARTBEAT_EVERY_S)

    def _spawn(self, name: str, factory: Callable[[], Awaitable[None]]) -> None:
        self._tasks.append(asyncio.create_task(supervise(name, factory), name=name))

    async def _watch_lock(self) -> None:
        while True:
            await asyncio.sleep(self.LOCK_CHECK_S)
            if not await self.store.lock_alive():
                logger.critical("Lost the single-instance lock; stopping so the restart can take it again")
                os.kill(os.getpid(), signal.SIGTERM)
                return

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        try:
            await asyncio.wait_for(self.outbox.flush(), timeout=10)
        except Exception as e:
            logger.warning(f"Final outbox flush failed: {e}")
        for site in self.sites.values():
            await site.close()
        await self.pool.close()
        if isinstance(self.gateway, TelegramGateway):
            await self.gateway.close()
        if self.edge is not None:
            await self.edge.close()
        if self.energy is not None:
            await self.energy.close()
        await self.store.close()
        logger.info("Service stopped")
