"""One read of each DTEK site with the home service's own browser client, for .github/workflows/dtek-probe.yml.

Prints one annotation a site: what the page and getHomeNum answered (HTTP status, Imperva's x-iinfo and block code) and
DTEK's update time. One try only: whoever is refused does not ask again.
"""
import asyncio
import re
import time
from datetime import datetime, timezone

from app.dtek.client import BrowserPool, DtekSite

UNTIL = datetime(2026, 12, 26, 14, tzinfo=timezone.utc)
SITES = {
    "kem": ("https://www.dtek-kem.com.ua/ua/shutdowns", "вул. Хрещатик", None),
    "krem": ("https://www.dtek-krem.com.ua/ua/shutdowns", "вул. Київська", "м. Бровари"),
}


class WatchedPool(BrowserPool):
    """Notes what the site answers to the page and to getHomeNum."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    async def new_context(self, storage_state=None):
        context = await super().new_context(storage_state)
        context.on("response", self._note)
        return context

    async def _note(self, response) -> None:
        kind = response.request.resource_type
        if kind not in ("document", "fetch", "xhr") or "dtek-" not in response.url:
            return
        note = f"{'page' if kind == 'document' else 'ask'} {response.status}"
        self.seen.append(note)
        at = len(self.seen) - 1
        info = (await response.all_headers()).get("x-iinfo", "")
        flags = re.search(r"\b[0-9PN][NYn][NYn][NYTnyt]\b", info)
        code = re.search(r"\bB\d+\s*\(\d+,\d+,\d+\)", info)
        self.seen[at] = " ".join(filter(None, [note, flags and flags[0], code and code[0]]))


async def read(name: str, url: str, street: str, settlement: str | None) -> None:
    pool, began = WatchedPool(), time.monotonic()
    site = DtekSite(pool, name, url, street, settlement)
    try:
        raw = await site.fetch()
        level, text = "notice", f"ok, {len(raw.answer.get('data') or {})} houses, DTEK's time {raw.answer.get('updateTimestamp')}"
    except Exception as e:
        level, text = "warning", "refused: " + re.sub(r"\s+", " ", str(e))[:160]
    finally:
        await asyncio.sleep(0.5)
        await site.close()
        await pool.close()
    text = f"{text} | {'; '.join(pool.seen[:8])} | {time.monotonic() - began:.0f} s"
    print(f"::{level} title={name}::{text}")


async def main() -> None:
    if datetime.now(timezone.utc) > UNTIL:
        print("::notice title=probe::the trial is over")
        return
    for name, args in SITES.items():
        await read(name, *args)


asyncio.run(main())
