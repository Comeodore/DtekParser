"""The Actions log is public: print only whether it read and an error's name, never an address or an error's text.
One run is one visitor to DTEK's sites: it loads a page once and then only asks about the street, as home does.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Optional

import aiohttp

from app.dtek.client import BrowserPool, DtekSite, RawData

AUDIENCE = "dtek-edge"
CALL_TRIES = 3
CALL_PAUSE_S = 10
CALL_TIMEOUT = aiohttp.ClientTimeout(total=60)


class WatchedPool(BrowserPool):
    def __init__(self) -> None:
        super().__init__()
        self.http: Optional[int] = None
        self.iinfo: Optional[str] = None

    async def new_context(self, storage_state=None):
        context = await super().new_context(storage_state)
        context.on("response", self._note)
        return context

    def _note(self, response) -> None:
        if response.request.resource_type in ("document", "fetch", "xhr") and "dtek-" in response.url:
            self.http = response.status
            self.iinfo = response.headers.get("x-iinfo")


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


async def read(pool: WatchedPool, sites: dict[str, DtekSite], order: dict) -> dict:
    source = order["source"]
    if source not in sites:
        sites[source] = DtekSite(pool, source, order["url"], order["street"], order["city"])
    pool.http = pool.iinfo = None
    at, began = int(time.time() * 1000), time.monotonic()
    try:
        result = {"ok": True, **house_read(await sites[source].fetch(), order["building"])}
    except Exception as e:
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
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
