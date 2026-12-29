import os
from types import SimpleNamespace

import pytest

from app.dtek.client import CALL_JS, OLD_STAMP, READ_JS, READY_JS, BrowserPool, DtekSite, FetchError


class SnapshotPage:
    def __init__(self, html):
        self.html = html

    async def content(self):
        return self.html


async def test_snapshots_keep_the_newest(tmp_path, monkeypatch):
    site = DtekSite(None, "krem", "https://x", "s", None, state_path=str(tmp_path / "state-krem.json"))
    monkeypatch.setattr(DtekSite, "SNAPSHOTS_KEPT", 2)
    stamps = iter(["20261108-220001", "20261108-220101", "20261108-220201"])
    monkeypatch.setattr("app.dtek.client.time.strftime", lambda fmt: next(stamps))
    for n in range(3):
        await site._snapshot(SnapshotPage(f"<html>{n}</html>"))
    folder = tmp_path / "snapshots"
    assert sorted(os.listdir(folder)) == ["krem-20261108-220101.html", "krem-20261108-220201.html"]
    assert (folder / "krem-20261108-220201.html").read_text(encoding="utf-8") == "<html>2</html>"


class Dtek:
    """getHomeNum as DTEK's server answers it: `stamp` is the answering backend's own."""

    def __init__(self):
        self.stamp = "29.10.2026 20:44"
        self.silent = False
        self.asked = []

    def answer(self, update_fact):
        self.asked.append(update_fact)
        new = bool(update_fact) and update_fact != self.stamp and not self.silent
        return {"result": True, "data": {},
                "fact": {"update": self.stamp, "data": {}} if new else None,
                "preset": {"sch_names": {"GPV4.1": f"Черга of {self.stamp}"}, "time_type": {"yes": "", "no": ""}}
                if new else None}


class Chromium:
    def __init__(self):
        self.launched = []
        self.stopped = False

    @property
    def open(self):
        return [browser for browser in self.launched if browser.connected]

    async def start(self):
        return SimpleNamespace(chromium=self, stop=self.stop)

    async def stop(self):
        self.stopped = True

    async def launch(self, **kw):
        self.launched.append(Browser())
        return self.launched[-1]


class Browser:
    def __init__(self):
        self.contexts = []
        self.connected = True

    def is_connected(self):
        return self.connected

    async def new_context(self, **kw):
        self.contexts.append(Context(self))
        return self.contexts[-1]

    async def close(self):
        self.connected = False
        self.contexts.clear()


class Context:
    def __init__(self, browser):
        self.browser = browser

    async def route(self, pattern, handler):
        pass

    async def new_page(self):
        return FakePage(self)

    async def close(self):
        if self in self.browser.contexts:
            self.browser.contexts.remove(self)


class FakePage:
    loads = 0
    dtek = {}

    def __init__(self, context):
        self.context = context
        self.url = ""
        self.closed = False

    def is_closed(self):
        return self.closed or self.context not in self.context.browser.contexts

    async def goto(self, url, **kw):
        FakePage.loads += not url.endswith("/robots.txt")
        self.url = url
        return SimpleNamespace(status=200)

    async def wait_for_function(self, script, timeout):
        assert script == READY_JS

    async def add_style_tag(self, content):
        pass

    async def evaluate(self, script, arg=None):
        if self.is_closed():
            raise RuntimeError("Target page, context or browser has been closed")
        if script == READ_JS:
            return {"ajaxUrl": "/ua/ajax", "csrfToken": "token"}
        assert script == CALL_JS and arg["csrf"] == "token"
        return self.dtek[arg["street"]].answer(arg["updateFact"])

    async def close(self):
        self.closed = True


@pytest.fixture
def web(monkeypatch):
    clock, chromium = {"now": 100_000.0}, Chromium()
    monkeypatch.setattr("app.dtek.client.time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr("app.dtek.client.async_playwright", lambda: chromium)
    monkeypatch.setattr(FakePage, "loads", 0)
    monkeypatch.setattr(FakePage, "dtek", {"kem": Dtek(), "krem": Dtek()})
    pool = BrowserPool()
    sites = {name: DtekSite(pool, name, f"https://{name}.example/ua/shutdowns", name, None) for name in FakePage.dtek}
    return SimpleNamespace(clock=clock, chromium=chromium, pool=pool, sites=sites, dtek=FakePage.dtek)


async def test_the_page_gives_only_the_token_and_gethomenum_the_schedule(web):
    assert "DisconSchedule" not in READY_JS + READ_JS
    raw = await web.sites["kem"].fetch()
    assert raw.fact["update"] == "29.10.2026 20:44"
    assert raw.names == {"GPV4.1": "Черга of 29.10.2026 20:44"} and raw.time_types == ["yes", "no"]


async def test_the_first_ask_sends_an_old_stamp_and_later_ones_the_held_one(web):
    kem, dtek = web.sites["kem"], web.dtek["kem"]
    first = await kem.fetch()
    again = await kem.fetch()
    assert again.answer["fact"] is None and (again.fact, again.names) == (first.fact, first.names)
    web.clock["now"] += DtekSite.PAGE_MAX_AGE_S + 1
    await kem.fetch()
    assert FakePage.loads == 2
    assert dtek.asked == [OLD_STAMP, "29.10.2026 20:44", "29.10.2026 20:44"]
    dtek.stamp = "29.10.2026 21:10"
    assert (await kem.fetch()).fact["update"] == "29.10.2026 21:10"
    web.clock["now"] += DtekSite.CONTEXT_MAX_AGE_S
    await kem.fetch()
    assert dtek.asked[-2:] == ["29.10.2026 20:44", OLD_STAMP]


async def test_a_held_schedule_is_dropped_in_time_though_failures_renewed_the_context(web):
    kem, dtek = web.sites["kem"], web.dtek["kem"]
    await kem.fetch()
    web.clock["now"] += DtekSite.CONTEXT_MAX_AGE_S - 60
    await kem._close_page()
    await kem._close_context()
    await kem.fetch()
    assert dtek.asked[-1] == "29.10.2026 20:44"
    web.clock["now"] += 61
    await kem.fetch()
    assert dtek.asked[-1] == OLD_STAMP


async def test_a_lagging_backends_older_schedule_is_not_taken(web, caplog):
    kem, dtek = web.sites["kem"], web.dtek["kem"]
    first = await kem.fetch()
    for dtek.stamp in ["28.10.2026 23:35", "29.10.2026 20:44"] * 3:
        raw = await kem.fetch()
        assert (raw.fact, raw.names) == (first.fact, first.names)
    assert [r.message for r in caplog.records if "older" in r.message] == [
        "[kem] DTEK answers with older schedule data, not taken: 29.10.2026 20:44 -> 28.10.2026 23:35"]
    for dtek.stamp in ("30.10.2026 06:15", "soon"):
        assert (await kem.fetch()).fact["update"] == dtek.stamp


async def test_no_schedule_at_all_fails_loudly(web):
    web.dtek["kem"].silent = True
    with pytest.raises(FetchError, match="gave no schedule"):
        await web.sites["kem"].fetch()
    web.dtek["kem"].silent = False
    assert (await web.sites["kem"].fetch()).fact


async def test_a_relaunch_for_one_source_leaves_the_others_page_alone(web):
    kem, krem = web.sites["kem"], web.sites["krem"]
    await kem.fetch()
    await krem.fetch()
    first, page = web.chromium.launched[0], krem._page
    web.dtek["kem"].answer = lambda stamp: {"result": False}
    for _ in range(2 * DtekSite.BROWSER_RESET_AFTER):
        with pytest.raises(FetchError):
            await kem.fetch()
    await krem.fetch()
    assert krem._page is page and not page.is_closed() and web.chromium.open == [first]
    del web.dtek["kem"].answer
    await kem.fetch()
    assert web.chromium.open == [first, web.chromium.launched[-1]]
    web.clock["now"] += DtekSite.CONTEXT_MAX_AGE_S + 1
    await krem.fetch()
    assert web.chromium.open == [web.chromium.launched[-1]] and krem._context.browser.connected


async def test_an_old_browser_is_replaced_and_closed_once_unused(web):
    kem, krem = web.sites["kem"], web.sites["krem"]
    await kem.fetch()
    web.clock["now"] += BrowserPool.MAX_AGE_S - 60
    await krem.fetch()
    assert len(web.chromium.launched) == 1
    web.clock["now"] += 61
    await kem._close_context()
    await kem.fetch()
    assert web.chromium.open == web.chromium.launched and len(web.chromium.launched) == 2
    await krem.close()
    assert web.chromium.open == [web.chromium.launched[1]]
    await krem.fetch()
    await web.pool.reset()
    await web.pool.close()
    assert web.chromium.open == [] and web.chromium.stopped


async def test_a_dead_browser_is_replaced(web):
    kem = web.sites["kem"]
    await kem.fetch()
    web.chromium.launched[0].connected = False
    await kem.fetch()
    assert len(web.chromium.launched) == 2 and web.pool._retired == []


async def test_a_context_that_cannot_be_set_up_does_not_keep_its_browser_open(web, monkeypatch):
    closed = Context.close

    async def no_route(self, pattern, handler):
        raise RuntimeError("no route")

    async def close_and_fail(self):
        await closed(self)
        raise RuntimeError("no close")

    with monkeypatch.context() as broken:
        broken.setattr(Context, "route", no_route)
        broken.setattr(Context, "close", close_and_fail)
        with pytest.raises(RuntimeError, match="no route"):
            await web.pool.new_context()
    await web.pool.reset()
    assert web.chromium.open == []
