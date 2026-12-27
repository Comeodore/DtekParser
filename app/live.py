from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from fastapi import WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)


class Live:
    """The first message is all the page's data, each later one the top-level fields that changed. Looked at every
    minute as well: some of it goes by the time alone."""

    # Home Assistant's sensors of one moment go out as one message.
    SETTLE_S = 0.1
    MAX_OPEN = 200

    def __init__(self, page: Callable[[str], Awaitable[dict]]):
        self._page = page
        self._open: dict[asyncio.Event, str] = {}

    def __len__(self) -> int:
        return len(self._open)

    def changed(self, source: str) -> None:
        for bell, shown in self._open.items():
            if shown == source:
                bell.set()

    async def serve(self, ws: WebSocket, source: str) -> None:
        if len(self._open) >= self.MAX_OPEN:
            await ws.close(1013)
            return
        await ws.accept()
        bell = asyncio.Event()
        self._open[bell] = source
        tasks = [asyncio.create_task(self._listen(ws)), asyncio.create_task(self._tell(ws, source, bell))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                error = task.exception()
                # RuntimeError: a send on a socket the page has just closed.
                if error is not None and not isinstance(error, (WebSocketDisconnect, RuntimeError)):
                    logger.error(f"[{source}] mini app not told: {type(error).__name__}: {error}")
        finally:
            del self._open[bell]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _listen(ws: WebSocket) -> None:
        """A browser can neither send nor see WebSocket pings: the page pings in text."""
        async for text in ws.iter_text():
            if text == "ping":
                await ws.send_text("pong")

    @staticmethod
    def _to_next_minute() -> float:
        return 60.05 - time.time() % 60

    async def _tell(self, ws: WebSocket, source: str, bell: asyncio.Event) -> None:
        told: dict = {}
        while True:
            bell.clear()
            page = await self._page(source)
            news = {key: value for key, value in page.items() if key not in told or told[key] != value}
            if news:
                await ws.send_json(news)
                told = page
            try:
                await asyncio.wait_for(bell.wait(), timeout=self._to_next_minute())
                await asyncio.sleep(self.SETTLE_S)
            except asyncio.TimeoutError:
                pass
