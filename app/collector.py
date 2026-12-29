from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Callable, Optional, Protocol

from app.config import SourceConfig
from app.dtek.client import FetchError, RawData, SiteDown
from app.dtek.lines import LineJournal
from app.dtek.models import Snapshot
from app.dtek.protocol import ProtocolError, build_snapshot, parse_fact, parse_house, unknown_time_types
from app.edge import Edge
from app.engine.detector import Baseline, detect
from app.engine.events import ScheduleEvent
from app.engine.hold import held_parts, hold
from app.notify.router import Router
from app.storage.store import Store
from app.timeutil import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)

STALE_AFTER = timedelta(minutes=3)


def error_kind(error: str) -> str:
    """The same each time an error repeats: it is part of a failing reason, which labels Grafana's alert."""
    if "challenge" in error or "hCaptcha" in error:
        return "Incapsula challenge"
    status = re.search(r"HTTP (\d{3})", error)
    if status:
        return f"HTTP {status.group(1)}"
    if "Timeout" in error or "AbortError" in error:
        return "timeout"
    stage, _, rest = error.partition(": ")
    name = re.match(r"\w+", rest)
    return f"{stage}: {name.group(0)}" if name else stage


class Site(Protocol):
    async def fetch(self) -> RawData: ...


class SourceCollector:
    def __init__(
        self,
        config: SourceConfig,
        site: Site,
        store: Store,
        router: Router,
        interval: float = 60.0,
        clock: Callable[[], datetime] = now_kyiv,
        on_messages: Optional[Callable[[], None]] = None,
        on_schedule: Optional[Callable[[str], None]] = None,
        edge: Optional[Edge] = None,
        lines_path: Optional[str] = None,
        on_change: Callable[[], None] = lambda: None,
    ):
        self.config = config
        self._lines = LineJournal(config.name, lines_path) if lines_path and config.groups else None
        self._edge = edge
        self._site = site
        self._store = store
        self._router = router
        self._interval = interval
        self._clock = clock
        self._on_messages = on_messages
        self._on_schedule = on_schedule
        self._on_change = on_change
        self.latest: Optional[Snapshot] = None
        self.last_success: Optional[datetime] = None
        self.failures = 0
        self.last_error = ""
        # It names the trouble in the alert for as long as the failures last.
        self.first_error = ""
        self.site_down = False
        self._warned_time_types: set[str] = set()
        self._held = ""
        # The reserve's read: only shown, never detected from or counted as a success here.
        self.reserve_latest: Optional[Snapshot] = None
        self.reserve_at: Optional[datetime] = None

    @property
    def name(self) -> str:
        return self.config.name

    def healthy(self, now: Optional[datetime] = None) -> bool:
        now = now or self._clock()
        return self.last_success is not None and now - self.last_success < STALE_AFTER

    def alarming(self, now: Optional[datetime] = None) -> bool:
        return not self.healthy(now) and not (self.failures and self.site_down)

    def shown(self) -> tuple[Optional[Snapshot], Optional[datetime], bool]:
        """The snapshot, when it was read, and whether the reserve read it."""
        if self.reserve_at is not None and (self.last_success is None or self.reserve_at > self.last_success):
            return self.reserve_latest, self.reserve_at, True
        return self.latest, self.last_success, False

    def adopt(self, read: dict) -> None:
        try:
            at = datetime.fromtimestamp(read["read_at"] / 1000, KYIV_TZ)
            if (self.last_success is not None and at <= self.last_success) or \
                    (self.reserve_at is not None and at <= self.reserve_at):
                return
            answer = {"result": True, "data": {self.config.building: read["house"]},
                      "updateTimestamp": read.get("house_ts")}
            got = build_snapshot(self.name, parse_house(answer, self.config.building), parse_fact(read["fact"]),
                                 read.get("names") or {}, at, self.config.groups)
        except Exception as e:
            logger.warning(f"[{self.name}] the reserve's read not taken: {type(e).__name__}: {e}")
            return
        if self.reserve_at is None:
            logger.info(f"[{self.name}] DTEK fails here; showing the reserve's read of {at:%d.%m %H:%M}")
        snapshot = hold(got, self.shown()[0], self._clock())
        self.reserve_latest, self.reserve_at = snapshot, at
        self._note_held(held_parts(got, snapshot))

    def _note_held(self, parts: str) -> None:
        if parts == self._held:
            return
        if parts:
            logger.warning(f"[{self.name}] DTEK's answer lacks {parts}: holding the last known")
        else:
            logger.info(f"[{self.name}] no longer holding what DTEK's answer lacked: {self._held}")
        self._held = parts

    async def restore(self) -> None:
        state = await self._store.load_source_state(self.name)
        if state and state.snapshot:
            try:
                self.latest = Snapshot.from_dict(state.snapshot)
                self.last_success = state.last_success_at
            except (KeyError, ValueError) as e:
                logger.warning(f"[{self.name}] stored snapshot unreadable, ignoring: {e}")

    async def run(self) -> None:
        while True:
            ok = await self.cycle()
            delay = self._interval if ok else min(self._interval, 15.0 * 2 ** (self.failures - 1))
            await asyncio.sleep(delay)

    async def cycle(self) -> bool:
        now = self._clock()
        ok = await self._cycle(now)
        if not ok and self._edge is not None:
            _, known, _ = self.shown()
            read = await self._edge.alive(self.config, now, known)
            if read:
                self.adopt(read)
                self._on_change()
        return ok

    async def _cycle(self, now: datetime) -> bool:
        try:
            raw = await self._site.fetch()
        except FetchError as e:
            self._failed("fetch", e)
            return False
        try:
            house, fact = parse_house(raw.answer, self.config.building), parse_fact(raw.fact)
            read = build_snapshot(self.name, house, fact, raw.names, now, self.config.groups)
        except ProtocolError as e:
            self._failed("protocol", e)
            return False
        except Exception as e:
            self._failed(f"parse ({type(e).__name__})", e)
            return False
        self._warn_time_types(raw.time_types)

        # Claim before detecting, or what the reserve sent meanwhile is sent again.
        claimed = None
        if self._edge is not None and self._edge.away(self.name, now):
            claimed = await self._edge.claim(self.name)

        try:
            async with self._store.transaction() as tx:
                state = await tx.load_source_state(self.name)
                baseline = Baseline.from_dict(claimed or (state.baseline if state else None), self.config.fingerprint)
                snapshot = hold(read, baseline, now)
                detection = detect(baseline, snapshot, now, self.config.fingerprint)
                messages = self._router.for_events(self.config, detection.events, snapshot, now)
                await tx.save_source_state(self.name, snapshot.to_dict(), detection.baseline.to_dict(), now)
                await tx.enqueue(messages)
        except Exception as e:
            self._failed("store", e)
            return False

        if self.failures:
            logger.info(f"[{self.name}] recovered after {self.failures} failed cycles")
        self.failures, self.last_error, self.first_error, self.site_down = 0, "", "", False
        self._note_held(held_parts(read, snapshot))
        previous = self.latest
        self.latest, self.last_success = snapshot, now
        self.reserve_latest = self.reserve_at = None
        self._on_change()
        if self._on_schedule and previous is not None and (
                snapshot.schedule_updated != previous.schedule_updated
                or any(isinstance(e, ScheduleEvent) for e in detection.events)):
            self._on_schedule(snapshot.schedule_updated)
        if detection.initialized:
            logger.info(f"[{self.name}] baseline initialised, no notifications for the current state")
        for event in detection.events:
            logger.info(f"[{self.name}] event: {event}")
        if self._lines is not None:
            try:
                self._lines.observe(house, fact, raw.names, self.config.groups, now)
            except Exception as e:
                logger.warning(f"[{self.name}] lines not journaled: {type(e).__name__}: {e}")
        if messages and self._on_messages:
            self._on_messages()
        if self._edge is not None:
            await self._edge.push(self.config, detection.baseline.to_dict(), now, snapshot.to_dict())
        return True

    def _failed(self, stage: str, error: Exception) -> None:
        self.failures += 1
        text = f"{stage}: {error}"
        if self.failures == 1 or text != self.last_error or self.failures % 10 == 0:
            log = logger.warning if self.failures < 3 else logger.error
            log(f"[{self.name}] cycle failed ({self.failures} in a row): {text}")
        down = isinstance(error, SiteDown)
        if self.failures == 1 or (self.site_down and not down):
            self.first_error = text
        self.site_down = down
        self.last_error = text

    def _warn_time_types(self, time_types: list) -> None:
        for value in unknown_time_types(time_types):
            if value not in self._warned_time_types:
                self._warned_time_types.add(value)
                logger.warning(f"[{self.name}] DTEK declares an unknown slot value {value!r}")
