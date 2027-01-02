"""Reads DTEK's Telegram channel in its public web preview and tells of emergency shutdowns in Kyiv: DTEK's site says
nothing of them until hours later. What is read there is untrusted: only what `engine/emergency.py` finds goes on."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

import aiohttp

from app.config import SourceConfig
from app.dtek.models import Snapshot
from app.edge import Edge
from app.engine.emergency import cut, follow
from app.notify.router import Router
from app.storage.store import Store
from app.timeutil import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)

URL = "https://t.me/s/dtek_ua"
TIMEOUT = aiohttp.ClientTimeout(total=20)


class ChannelError(Exception):
    pass


async def fetch_page() -> str:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as session, session.get(URL) as response:
        if response.status != 200:
            raise ChannelError(f"HTTP {response.status}")
        return await response.text()


class ChannelMonitor:
    EVERY_S = 300.0
    BLIND_AFTER = timedelta(hours=3)

    def __init__(self, config: SourceConfig, store: Store, router: Router, snapshot: Callable[[], Optional[Snapshot]],
                 on_messages: Callable[[], None] = lambda: None, edge: Optional[Edge] = None,
                 fetch: Callable[[], Awaitable[str]] = fetch_page, clock: Callable[[], datetime] = now_kyiv,
                 on_change: Callable[[], None] = lambda: None):
        self.config = config
        self._store = store
        self._router = router
        self._snapshot = snapshot
        self._on_messages = on_messages
        self._on_change = on_change
        self._edge = edge
        self._fetch = fetch
        self._clock = clock
        self._started = clock()
        # A row of its own among the sources' states, the state as its baseline.
        self._key = f"{config.name}:emergency"
        self.state: Optional[dict] = None
        self.failures = 0
        # It names the trouble in the alert for as long as the failures last.
        self.first_error = ""

    async def restore(self) -> None:
        stored = await self._store.load_source_state(self._key)
        self.state = stored.baseline if stored else None

    async def run(self) -> None:
        while True:
            await self.cycle()
            await asyncio.sleep(self.EVERY_S)

    async def cycle(self) -> bool:
        try:
            await self._read(cut(await self._fetch()))
        except Exception as e:
            self._failed(str(e) if isinstance(e, (ChannelError, ValueError)) else type(e).__name__, e)
            return False
        if self.failures:
            logger.info(f"[{self.config.name}] DTEK's Telegram channel read again after {self.failures} failures")
        self.failures, self.first_error = 0, ""
        return True

    async def _read(self, posts: list[list]) -> None:
        name, now = self.config.name, self._clock()
        left = await self._edge.emergency_left(name, now) if self._edge is not None else None
        async with self._store.transaction() as tx:
            stored = await tx.load_source_state(self._key)
            state = stored.baseline if stored else None
            if left and (not state or left["read_at"] > state["read_at"]):
                state = left
            state, news = follow(state, posts, now, self.config.district)
            await tx.save_source_state(self._key, {}, state, now)
            if news is not None:
                await tx.enqueue(self._router.for_emergency(self.config, news, self._snapshot(), now))
        self.state = state
        self._on_change()
        if news is not None:
            logger.info(f"[{name}] emergency shutdowns {'over' if news.over else 'introduced'} by post {news.post}")
            self._on_messages()

    def _failed(self, kind: str, error: Exception) -> None:
        self.failures += 1
        if self.failures == 1:
            self.first_error = kind
        if self.failures == 1 or self.failures % 12 == 0:
            logger.warning(f"[{self.config.name}] DTEK's Telegram channel not read ({self.failures} in a row): "
                           f"{type(error).__name__}: {error}")

    def trouble(self, now: datetime) -> Optional[str]:
        last = datetime.fromtimestamp(self.state["read_at"] / 1000, KYIV_TZ) if self.state else self._started
        if not self.failures or now - last < self.BLIND_AFTER:
            return None
        return f"DTEK's Telegram channel not read since {last.astimezone(KYIV_TZ):%d.%m %H:%M} ({self.first_error})"
