import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web

from app.dtek.client import FetchError, RawData, SiteDown
from edge import reader

HOUSE = {"sub_type_reason": ["GPV4.1"], "sub_type": "", "start_date": "", "end_date": "", "type": ""}
RAW = RawData(
    answer={"result": True, "data": {"7": HOUSE, "9": {}}, "updateTimestamp": "12:47 25.12.2026"},
    fact={"update": "25.12.2026 12:40", "today": 1, "data": {"1": {"GPV4.1": {"1": "no"}, "GPV2.2": {"1": "yes"}}}},
    names={"GPV4.1": "Черга 4.1", "GPV2.2": "Черга 2.2"},
)
ORDER = {"source": "kem", "url": "https://dtek.example/ua/shutdowns", "city": None, "street": "вул. Прикладна", "building": "7"}


def test_only_the_house_and_its_groups_are_brought():
    read = reader.house_read(RAW, "7")
    assert read["house"] == HOUSE and read["house_ts"] == "12:47 25.12.2026"
    assert read["fact"] == {"update": "25.12.2026 12:40", "today": 1, "data": {"1": {"GPV4.1": {"1": "no"}}}}
    assert read["names"] == {"GPV4.1": "Черга 4.1"}


def test_names_dtek_does_not_have_are_still_seen_as_missing():
    raw = RawData(RAW.answer, RAW.fact, {"GPV1.1": "Черга 1.1"})
    assert reader.house_read(raw, "7")["names"] == {"-": "-"}
    assert reader.house_read(RawData(RAW.answer, {**RAW.fact, "data": []}, {}), "7")["fact"]["data"] == []


def test_a_house_without_a_group_is_a_read():
    blank = dict(HOUSE, sub_type_reason=[])
    read = reader.house_read(RawData({"result": True, "data": {"7": blank}}, RAW.fact, RAW.names), "7")
    assert read["house"] == blank and read["fact"] == {**RAW.fact, "data": {"1": {}}}


def test_a_house_dtek_does_not_name_is_an_error():
    with pytest.raises(LookupError):
        reader.house_read(RAW, "44")


@pytest.fixture
async def edge(monkeypatch, unused_tcp_port):
    state = SimpleNamespace(replies=[], calls=[], site=None)

    async def token(request):
        assert request.query["audience"] == "dtek-edge" and request.headers["Authorization"] == "Bearer ask"
        return web.json_response({"value": "signed"})

    async def call(request):
        assert request.headers["Authorization"] == "Bearer signed"
        state.calls.append((await request.json())["reads"])
        reply = state.replies.pop(0)
        return web.Response(status=reply) if isinstance(reply, int) else web.json_response(reply)

    app = web.Application()
    app.add_routes([web.get("/token", token), web.post("/reader", call)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    base = f"http://127.0.0.1:{unused_tcp_port}"
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"{base}/token?api-version=2.0")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ask")
    monkeypatch.setenv("READER_URL", f"{base}/reader")
    monkeypatch.setattr(reader, "CALL_PAUSE_S", 0)
    monkeypatch.setattr(reader.logging, "disable", lambda level: None)

    class Site:
        made = 0

        def __init__(self, pool, name, url, street, settlement):
            Site.made += 1
            self.street = street

        async def fetch(self):
            if state.site:
                raise state.site
            return RAW

    state.Site = Site
    monkeypatch.setattr(reader, "DtekSite", Site)
    yield state
    await runner.cleanup()


async def test_reads_until_told_to_stop(edge, capsys):
    go_on = {"next_s": 0, "sources": [ORDER]}
    edge.replies = [go_on, 503, go_on, {"next_s": None}]
    await reader.main()
    assert [len(reads) for reads in edge.calls] == [0, 1, 1, 1]
    assert edge.calls[1] == edge.calls[2]
    assert edge.calls[3][0]["ok"] is True and edge.calls[3][0]["house"] == HOUSE
    assert edge.Site.made == 1
    assert "Прикладна" not in capsys.readouterr().out


async def test_a_refusal_goes_to_dtek_edge_and_not_to_the_log(edge, capsys):
    edge.site = FetchError("HTTP 403 for вул. Прикладна")
    edge.replies = [{"next_s": 0, "sources": [ORDER]}, {"next_s": None}]
    await reader.main()
    read = edge.calls[1][0]
    assert read["ok"] is False and read["error"] == "FetchError: HTTP 403 for вул. Прикладна"
    out = capsys.readouterr()
    assert out.out == "kem: not read\n" and out.err == ""


async def test_gives_up_when_dtek_edge_stays_away(edge):
    edge.replies = [500, 500, 500]
    with pytest.raises(SystemExit):
        await reader.main()


NOT_READY = SiteDown("TimeoutError: Page.wait_for_function: Timeout 29999ms exceeded.")
NOT_READY_TEXT = f"SiteDown: {NOT_READY}"
CHALLENGE = """<html><head><title>Прикладна</title>
    <script src="/challenge.js"></script></head></html>"""


async def hangs():
    await asyncio.sleep(60)


async def breaks():
    raise RuntimeError("the page is navigating")


async def challenge():
    return CHALLENGE


async def slow_read(monkeypatch, content, outcome, look_timeout=0.05):
    monkeypatch.setattr(reader, "LOOK_AFTER_S", 0.01)
    monkeypatch.setattr(reader, "LOOK_TIMEOUT_S", look_timeout)
    pool = reader.WatchedPool()
    pool.answers.append("500 /an-earlier-read no x-iinfo")

    async def title():
        return "Прикладна"

    def frame(path, parent):
        return SimpleNamespace(url=f"https://www.dtek-kem.example{path}", parent_frame=parent)

    class Site:
        async def fetch(self):
            main = frame("/ua/shutdowns", None)
            inner = frame("/_Incapsula_Resource?SWUDNSAI=31&xinfo=" + "9" * 500, main)
            pool._opened(SimpleNamespace(url=main.url, title=title, content=content, frames=[main, inner]))
            for status, of, headers in (403, main, {"x-iinfo": "1-2-3"}), (200, inner, {}), (200, main, {}):
                pool._note(SimpleNamespace(url=of.url, status=status, headers=headers, frame=of,
                                           request=SimpleNamespace(resource_type="document")))
            await asyncio.sleep(0.2)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    return await asyncio.wait_for(reader.read(pool, {"kem": Site()}, ORDER), 5)


async def test_a_page_that_never_gets_ready_is_described_to_dtek_edge_and_not_in_the_log(monkeypatch, capsys):
    read = await slow_read(monkeypatch, challenge, NOT_READY)
    error = read["error"]
    assert read["ok"] is False and error[:100].rstrip() == NOT_READY_TEXT
    assert "answers: 403 /ua/shutdowns with x-iinfo, 200 /ua/shutdowns no x-iinfo |" in error
    assert "page: https://www.dtek-kem.example/ua/shutdowns |" in error
    assert "frames: https://www.dtek-kem.example/_Incapsula_Resource?SWUDNSAI=31" in error and "9" * 120 not in error
    assert "title: Прикладна | csrf-token: no |" in error
    assert error.endswith('<title>Прикладна</title> <script src="/challenge.js"></script></head></html>')
    out = capsys.readouterr()
    assert out.out == "kem: not read\n" and out.err == ""


async def test_the_description_is_short_and_tells_a_csrf_token(monkeypatch):
    async def long():
        return '<meta name="csrf-token" content="x">' + "ї" * 9000

    error = (await slow_read(monkeypatch, long, NOT_READY))["error"]
    assert "csrf-token: yes" in error and len(error) < 2000


@pytest.mark.parametrize("content, why", [(breaks, "RuntimeError"), (hangs, "TimeoutError")])
async def test_a_page_that_cannot_be_looked_at_leaves_the_error_as_it_was(monkeypatch, content, why):
    error = (await slow_read(monkeypatch, content, NOT_READY))["error"]
    assert error[:100].rstrip() == NOT_READY_TEXT
    assert "SWUDNSAI=31" in error and error.endswith(f"the rest not seen: {why}")


async def test_a_look_that_is_not_over_is_not_waited_for(monkeypatch):
    assert (await slow_read(monkeypatch, hangs, NOT_READY, look_timeout=60))["error"] == NOT_READY_TEXT


@pytest.mark.parametrize("content", [challenge, breaks, hangs])
async def test_a_slow_read_that_succeeds_is_unchanged(monkeypatch, content):
    read = await slow_read(monkeypatch, content, RAW, look_timeout=60)
    assert "error" not in read and read["ok"] is True
    assert {key: read[key] for key in ("house", "house_ts", "fact", "names")} == reader.house_read(RAW, "7")
