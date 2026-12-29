"""The Actions log is public: print only whether it read and an error's name, never an address or an error's text.
One run is one visitor to DTEK's sites: it loads a page once and then only asks about the street, as home does.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from contextlib import suppress
from typing import Optional
from urllib.parse import urlsplit

import aiohttp
from playwright.async_api import Page

from app.dtek.client import BrowserPool, DtekSite, RawData

AUDIENCE = "dtek-edge"
CALL_TRIES = 3
CALL_PAUSE_S = 10
CALL_TIMEOUT = aiohttp.ClientTimeout(total=60)
# DtekSite waits 30 s for the page to be ready and closes it before it fails.
LOOK_AFTER_S = 25
LOOK_TIMEOUT_S = 3
URL_KEPT = 120
HTML_KEPT = 1500
# troublesOf in worker.js puts this much of an error into home's alert.
ALERT_CHARS = 100


class WatchedPool(BrowserPool):
    def __init__(self) -> None:
        super().__init__()
        self.http: Optional[int] = None
        self.iinfo: Optional[str] = None
        self.page: Optional[Page] = None
        self.answers: deque[str] = deque(maxlen=8)

    async def new_context(self, storage_state=None):
        context = await super().new_context(storage_state)
        context.on("response", self._note)
        context.on("page", self._opened)
        return context

    def _opened(self, page: Page) -> None:
        self.page = page

    def _note(self, response) -> None:
        if response.request.resource_type in ("document", "fetch", "xhr") and "dtek-" in response.url:
            self.http = response.status
            self.iinfo = response.headers.get("x-iinfo")
        # Playwright prints what a listener raises, and `frame` raises for a popup's first request.
        with suppress(Exception):
            if response.request.resource_type == "document" and response.frame.parent_frame is None:
                iinfo = "with" if "x-iinfo" in response.headers else "no"
                self.answers.append(f"{response.status} {urlsplit(response.url).path[:URL_KEPT]} {iinfo} x-iinfo")


def house_read(raw: RawData, building: str) -> dict:
    house = (raw.answer.get("data") or {}).get(building)
    if not isinstance(house, dict):
        raise LookupError("the house is not in the answer")
    groups = set(house.get("sub_type_reason") or [])
    data = raw.fact.get("data")
    if isinstance(data, dict):
        data = {day: {g: slots for g, slots in (by_group or {}).items() if g in groups} for day, by_group in data.items()}
    names = {group: name for group, name in raw.names.items() if group in groups}
    if raw.names and not names:
        # dtek-brain must still see names it lacks, as the home service does.
        names = {"-": "-"}
    return {"house": house, "house_ts": raw.answer.get("updateTimestamp"), "fact": {**raw.fact, "data": data}, "names": names}


async def look(pool: WatchedPool) -> str:
    await asyncio.sleep(LOOK_AFTER_S)
    page = pool.page
    if page is None:
        return "no page was opened in this read"
    seen = [f"answers: {', '.join(pool.answers) or 'none'}"]
    try:
        async with asyncio.timeout(LOOK_TIMEOUT_S):
            seen.append(f"page: {page.url[:URL_KEPT]}")
            frames = [frame.url[:URL_KEPT] for frame in page.frames if frame.parent_frame]
            seen.append(f"frames: {', '.join(frames[:6]) or 'none'}")
            seen.append(f"title: {(await page.title())[:URL_KEPT]}")
            html = await page.content()
            seen.append("csrf-token: " + ("yes" if 'name="csrf-token"' in html else "no"))
            seen.append(f"html: {' '.join(html.split())[:HTML_KEPT]}")
    except Exception as e:
        seen.append(f"the rest not seen: {type(e).__name__}")
    return " | ".join(seen)


async def read(pool: WatchedPool, sites: dict[str, DtekSite], order: dict) -> dict:
    source = order["source"]
    if source not in sites:
        sites[source] = DtekSite(pool, source, order["url"], order["street"], order["city"])
    pool.http = pool.iinfo = pool.page = None
    pool.answers.clear()
    at, began = int(time.time() * 1000), time.monotonic()
    looking = asyncio.create_task(look(pool))
    try:
        result = {"ok": True, **house_read(await sites[source].fetch(), order["building"])}
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        if looking.done():
            error = f"{error:<{ALERT_CHARS}} | {looking.result()}"
        result = {"ok": False, "error": error}
    finally:
        looking.cancel()
    print(f"{source}: {'read' if result['ok'] else 'not read'}", flush=True)
    return {"source": source, "at": at, "ms": round((time.monotonic() - began) * 1000),
            "http": pool.http, "iinfo": pool.iinfo, **result}


async def call(session: aiohttp.ClientSession, reads: list[dict]) -> dict:
    """A new GitHub token for each call: one lives minutes."""
    for attempt in range(1, CALL_TRIES + 1):
        try:
            async with session.get(
                os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"], params={"audience": AUDIENCE},
                headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"},
            ) as response:
                response.raise_for_status()
                token = (await response.json())["value"]
            async with session.post(
                os.environ["READER_URL"], json={"reads": reads}, headers={"Authorization": f"Bearer {token}"},
            ) as response:
                response.raise_for_status()
                return await response.json()
        except (aiohttp.ClientError, TimeoutError) as e:
            print(f"dtek-edge not reached: {type(e).__name__} {getattr(e, 'status', '')}", flush=True)
            if attempt == CALL_TRIES:
                raise SystemExit(1) from None
            await asyncio.sleep(CALL_PAUSE_S)
    raise AssertionError("unreachable")


async def main() -> None:
    # The client's log lines quote the site's answers, and the log is public.
    logging.disable(logging.CRITICAL)
    pool, sites = WatchedPool(), {}
    try:
        async with aiohttp.ClientSession(timeout=CALL_TIMEOUT) as session:
            order = await call(session, [])
            while order["next_s"] is not None:
                await asyncio.sleep(order["next_s"])
                order = await call(session, [await read(pool, sites, source) for source in order["sources"]])
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
