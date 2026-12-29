"""DTEK is behind Incapsula: plain HTTP gets a JavaScript challenge, and a burst of brand-new visitors (no saved
cookies) earns an hCaptcha, which cannot be passed headless."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from playwright.async_api import Browser, BrowserContext, Page, Playwright, Route, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
BLOCKED_HOSTS = ("hotjar.", "google-analytics.", "googletagmanager.", "doubleclick.", "facebook.")

# Nobody looks at the page: keep rendering cheap.
VIEWPORT = {"width": 400, "height": 300}
NO_ANIMATIONS_CSS = "*,*::before,*::after{animation:none!important;transition:none!important}"
PARKING_PATH = "/robots.txt"
# The page is only for the cookies and the token: for hours at a time DTEK serves it without its DisconSchedule.
READY_JS = """() => document.readyState !== 'loading'
    && !!(document.querySelector('meta[name=csrf-token]') || {}).content"""
READ_JS = """() => ({
    ajaxUrl: (document.querySelector('meta[name=ajaxUrl]') || {}).content || '/ua/ajax',
    csrfToken: (document.querySelector('meta[name=csrf-token]') || {}).content || '',
})"""
# Must look like discon-schedule.js's $.post: jQuery.param encoding, jQuery's and yii.js's headers.
CALL_JS = """async (a) => {
    const body = new URLSearchParams();
    body.append('method', 'getHomeNum');
    let i = 0;
    const field = (name, value) => {
        body.append(`data[${i}][name]`, name);
        body.append(`data[${i}][value]`, value);
        i++;
    };
    if (a.city) field('city', a.city);
    field('street', a.street);
    field('updateFact', a.updateFact);
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), a.timeout);
    try {
        const response = await fetch(a.url, {
            method: 'POST', body, credentials: 'same-origin', signal: abort.signal,
            headers: {'X-CSRF-Token': a.csrf, 'X-Requested-With': 'XMLHttpRequest',
                      'Accept': 'application/json, text/javascript, */*; q=0.01'},
        });
        const text = await response.text();
        if (!response.ok) throw new Error(`getHomeNum HTTP ${response.status}: ${text.slice(0, 120)}`);
        try { return JSON.parse(text); }
        catch (e) { throw new Error(`getHomeNum returned non-JSON: ${text.slice(0, 120)}`); }
    } finally {
        clearTimeout(timer);
    }
}"""

STAMP_FORMAT = "%d.%m.%Y %H:%M"
# getHomeNum brings the schedule only for an updateFact that is not empty and differs from its own stamp.
OLD_STAMP = "01.01.2020 00:00"


class FetchError(Exception):
    """The site could not be read this time."""


class SiteDown(FetchError):
    """After a schedule update DTEK's site can stay silent for some 45 minutes: only waited out."""


@dataclass(frozen=True)
class RawData:
    answer: dict
    fact: dict
    names: dict
    time_types: list = field(default_factory=list)


async def _filter_requests(route: Route) -> None:
    request = route.request
    url = request.url
    if "_Incapsula_Resource" in url:
        await route.continue_()
    elif request.resource_type in BLOCKED_RESOURCE_TYPES or any(h in url for h in BLOCKED_HOSTS):
        await route.abort()
    else:
        await route.continue_()


class BrowserPool:
    MAX_AGE_S = 24 * 3600

    def __init__(self) -> None:
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        # Replaced, but still with another source's page.
        self._retired: list[Browser] = []
        self._launched_at = 0.0
        self._lock = asyncio.Lock()

    async def new_context(self, storage_state: Optional[str] = None) -> BrowserContext:
        async with self._lock:
            too_old = time.monotonic() - self._launched_at > self.MAX_AGE_S
            if self._browser is None or not self._browser.is_connected() or too_old:
                await self._retire()
                await self._launch()
            assert self._browser is not None
            context = await self._browser.new_context(
                user_agent=USER_AGENT, locale="uk-UA", timezone_id="Europe/Kyiv", viewport=VIEWPORT,
                storage_state=storage_state,
            )
            try:
                await context.route("**/*", _filter_requests)
            except Exception:
                try:
                    await context.close()
                except Exception:
                    pass
                raise
            return context

    async def close_context(self, context: BrowserContext) -> None:
        try:
            await context.close()
        except Exception:
            pass
        async with self._lock:
            await self._close_retired()

    async def _launch(self) -> None:
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-gpu"],
        )
        self._launched_at = time.monotonic()
        logger.info("Browser launched")

    async def reset(self) -> None:
        async with self._lock:
            await self._retire()

    async def _retire(self) -> None:
        if self._browser is not None:
            self._retired.append(self._browser)
            self._browser = None
        await self._close_retired()

    async def _close_retired(self, in_use: bool = False) -> None:
        for browser in list(self._retired):
            if browser.contexts and browser.is_connected() and not in_use:
                continue
            self._retired.remove(browser)
            try:
                await browser.close()
            except Exception as e:
                logger.warning(f"Error closing browser: {e}")

    async def close(self) -> None:
        async with self._lock:
            await self._retire()
            await self._close_retired(in_use=True)
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None


def _stamp(update: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(update, STAMP_FORMAT)
    except (TypeError, ValueError):
        return None


class DtekSite:
    PAGE_TIMEOUT_MS = 45_000
    READY_TIMEOUT_S = 30.0
    CALL_TIMEOUT_MS = 15_000
    PAGE_MAX_AGE_S = 30 * 60
    CONTEXT_MAX_AGE_S = 6 * 3600
    CONTEXT_RESET_AFTER = 3
    BROWSER_RESET_AFTER = 6
    SNAPSHOTS_KEPT = 20

    def __init__(self, pool: BrowserPool, name: str, url: str, street: str, settlement: Optional[str],
                 state_path: Optional[str] = None):
        self._pool = pool
        self._state_path = state_path
        self._name = name
        self._url = url
        self._street = street
        self._settlement = settlement
        self._context: Optional[BrowserContext] = None
        self._context_created = 0.0
        self._page: Optional[Page] = None
        self._loaded_at = 0.0
        self._forget()
        self._ajax_url = "/ua/ajax"
        self._csrf = ""
        self._park_warned = False
        self._failures = 0

    async def fetch(self) -> RawData:
        try:
            await self._drop_stale_context()
            if time.monotonic() - self._held_from > self.CONTEXT_MAX_AGE_S:
                self._forget()
            if self._page is None or self._page.is_closed() or time.monotonic() - self._loaded_at > self.PAGE_MAX_AGE_S:
                await self._load()
            assert self._page is not None
            answer = await asyncio.wait_for(
                self._page.evaluate(CALL_JS, {
                    "url": self._ajax_url,
                    "city": self._settlement or "",
                    "street": self._street,
                    "updateFact": str(self._fact.get("update") or OLD_STAMP),
                    "csrf": self._csrf,
                    "timeout": self.CALL_TIMEOUT_MS,
                }),
                timeout=self.CALL_TIMEOUT_MS / 1000 + 10,
            )
            if not isinstance(answer, dict) or answer.get("result") is not True:
                raise FetchError(f"getHomeNum answered result={answer.get('result') if isinstance(answer, dict) else answer!r}")
            self._take(answer)
        except Exception as e:
            await self._on_failure(e)
            # AbortError: getHomeNum cut off by CALL_JS's own timer.
            timed_out = isinstance(e, (TimeoutError, PlaywrightTimeoutError)) or "AbortError" in str(e)
            raise (SiteDown if timed_out else FetchError)(f"{type(e).__name__}: {e}") from e

        if self._failures:
            logger.info(f"[{self._name}] site reachable again after {self._failures} failed attempts")
        self._failures = 0
        return RawData(answer, self._fact, self._names, self._time_types)

    def _take(self, answer: dict) -> None:
        fact = answer.get("fact")
        if not isinstance(fact, dict):
            if not self._fact:
                raise FetchError("getHomeNum gave no schedule")
            return
        held, got = self._fact.get("update"), fact.get("update")
        held_at, got_at = _stamp(held), _stamp(got)
        if held_at and got_at and got_at < held_at:
            # Some of DTEK's backends lag by a day.
            if got != self._refused:
                logger.warning(f"[{self._name}] DTEK answers with older schedule data, not taken: {held} -> {got}")
            self._refused = got
            return
        logger.info(f"[{self._name}] DTEK schedule data updated: {held} -> {got}")
        if not self._fact:
            self._held_from = self._context_created
        self._fact, self._refused = fact, None
        preset = answer.get("preset")
        if isinstance(preset, dict):
            if isinstance(preset.get("sch_names"), dict):
                self._names = preset["sch_names"]
            if isinstance(preset.get("time_type"), dict):
                self._time_types = list(preset["time_type"])

    def _forget(self) -> None:
        self._fact: dict = {}
        self._names: dict = {}
        self._time_types: list = []
        self._held_from = 0.0
        self._refused: Optional[str] = None

    async def _drop_stale_context(self) -> None:
        if self._context is None:
            return
        browser = self._context.browser
        alive = browser is not None and browser.is_connected()
        if not alive or time.monotonic() - self._context_created > self.CONTEXT_MAX_AGE_S:
            await self._close_page()
            await self._close_context()

    async def _load(self) -> None:
        await self._close_page()
        if self._context is None:
            self._context = await self._new_context()
            self._context_created = time.monotonic()
        page = await self._context.new_page()
        try:
            await page.goto(self._url, wait_until="domcontentloaded", timeout=self.PAGE_TIMEOUT_MS)
            await self._wait_ready(page)
            await page.add_style_tag(content=NO_ANIMATIONS_CSS)
            info = await page.evaluate(READ_JS)
            if not info.get("csrfToken"):
                raise FetchError("page has no CSRF token")
            await self._park(page)
        except Exception:
            await page.close()
            raise
        self._page = page
        self._ajax_url = info.get("ajaxUrl") or "/ua/ajax"
        self._csrf = info["csrfToken"]
        self._loaded_at = time.monotonic()
        logger.info(f"[{self._name}] page loaded")
        await self._save_state()

    async def _new_context(self) -> BrowserContext:
        if self._state_path and os.path.exists(self._state_path):
            try:
                return await self._pool.new_context(self._state_path)
            except Exception as e:
                logger.warning(f"[{self._name}] saved cookies unusable, starting clean: {e}")
        return await self._pool.new_context()

    async def _save_state(self) -> None:
        if not self._state_path or self._context is None:
            return
        tmp = self._state_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
            await self._context.storage_state(path=tmp)
            os.replace(tmp, self._state_path)
        except Exception as e:
            logger.warning(f"[{self._name}] could not save cookies to {self._state_path}: {e}")

    async def _park(self, page: Page) -> None:
        """Best effort, only saves CPU (an idle shutdowns page ~15%, a parked tab ~0.2%): getHomeNum works from any
        page of the origin."""
        origin = page.url.split("/", 3)
        target = f"{origin[0]}//{origin[2]}{PARKING_PATH}"
        try:
            response = await page.goto(target, wait_until="domcontentloaded", timeout=self.PAGE_TIMEOUT_MS)
            status = response.status if response else None
        except Exception as e:
            status = f"{type(e).__name__}: {e}"
        if status != 200 and not self._park_warned:
            self._park_warned = True
            logger.warning(f"[{self._name}] could not park the tab on {target} ({status}); "
                           f"requests still work, the page just keeps using CPU")

    async def _wait_ready(self, page: Page) -> None:
        deadline = time.monotonic() + self.READY_TIMEOUT_S
        while True:
            remaining_ms = max(1000, int((deadline - time.monotonic()) * 1000))
            try:
                await page.wait_for_function(READY_JS, timeout=remaining_ms)
                return
            except Exception as e:
                # The Incapsula challenge reloads the page, destroying the context we wait in.
                text = str(e).lower()
                if ("context was destroyed" in text or "navigat" in text) and time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    continue
                if any("hcaptcha.com" in frame.url for frame in page.frames):
                    raise FetchError("Incapsula shows an hCaptcha; solve it with tools/solve_captcha.sh "
                                     f"{self._name}") from e
                if isinstance(e, PlaywrightTimeoutError):
                    await self._snapshot(page)
                raise

    async def _snapshot(self, page: Page) -> None:
        if not self._state_path:
            return
        folder = os.path.join(os.path.dirname(self._state_path) or ".", "snapshots")
        path = os.path.join(folder, f"{self._name}-{time.strftime('%Y%m%d-%H%M%S')}.html")
        try:
            html = await asyncio.wait_for(page.content(), timeout=5)
            os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
            kept = sorted(n for n in os.listdir(folder) if n.startswith(f"{self._name}-"))
            for name in kept[:-self.SNAPSHOTS_KEPT]:
                os.remove(os.path.join(folder, name))
            logger.info(f"[{self._name}] page without a CSRF token saved to {path}")
        except Exception as e:
            logger.warning(f"[{self._name}] could not save the page to {path}: {e}")

    async def _on_failure(self, error: Exception) -> None:
        self._failures += 1
        await self._close_page()
        if self._failures % self.BROWSER_RESET_AFTER == 0:
            logger.warning(f"[{self._name}] {self._failures} failures in a row, relaunching the browser")
            await self._close_context()
            await self._pool.reset()
        elif self._failures >= self.CONTEXT_RESET_AFTER:
            await self._close_context()

    async def _close_page(self) -> None:
        if self._page is not None:
            try:
                await self._page.close()
            except Exception:
                pass
            self._page = None

    async def _close_context(self) -> None:
        if self._context is not None:
            await self._pool.close_context(self._context)
            self._context = None

    async def close(self) -> None:
        await self._close_page()
        await self._close_context()
