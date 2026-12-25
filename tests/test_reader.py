"""The reserve's reader on GitHub (edge/reader.py): what it brings to dtek-edge, and that its public log says nothing."""
import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from app.dtek.client import FetchError, RawData
from edge import reader

HOUSE = {"sub_type_reason": ["GPV4.1"], "sub_type": "", "start_date": "", "end_date": "", "type": ""}
RAW = RawData(
    answer={"result": True, "data": {"43": HOUSE, "45": {}}, "updateTimestamp": "12:47 25.12.2026"},
    fact={"update": "25.12.2026 12:40", "today": 1, "data": {"1": {"GPV4.1": {"1": "no"}, "GPV2.2": {"1": "yes"}}}},
    names={"GPV4.1": "Черга 4.1", "GPV2.2": "Черга 2.2"},
)
ORDER = {"source": "kem", "url": "https://dtek.example/ua/shutdowns", "city": None, "street": "вул. Прикладна", "building": "43"}


def test_only_the_house_and_its_groups_are_brought():
    read = reader.house_read(RAW, "43")
    assert read["house"] == HOUSE and read["house_ts"] == "12:47 25.12.2026"
    assert read["fact"] == {"update": "25.12.2026 12:40", "today": 1, "data": {"1": {"GPV4.1": {"1": "no"}}}}
    assert read["names"] == {"GPV4.1": "Черга 4.1"}


def test_names_dtek_does_not_have_are_still_seen_as_missing():
    raw = RawData(RAW.answer, RAW.fact, {"GPV1.1": "Черга 1.1"})
    assert reader.house_read(raw, "43")["names"] == {"-": "-"}
    assert reader.house_read(RawData(RAW.answer, {**RAW.fact, "data": []}, {}), "43")["fact"]["data"] == []


def test_a_house_dtek_does_not_name_is_an_error():
    with pytest.raises(LookupError):
        reader.house_read(RAW, "44")


@pytest.fixture
async def edge(monkeypatch, unused_tcp_port):
    """dtek-edge and GitHub's token endpoint: `replies` are given in turn, `calls` is what was brought."""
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
    assert edge.calls[1] == edge.calls[2]  # brought again after the 503
    assert edge.calls[3][0]["ok"] is True and edge.calls[3][0]["house"] == HOUSE
    assert edge.Site.made == 1  # one visitor for the whole run
    assert "Прикладна" not in capsys.readouterr().out


async def test_a_refusal_goes_to_dtek_edge_and_not_to_the_log(edge, capsys):
    edge.site = FetchError("HTTP 403 for вул. Прикладна")
    edge.replies = [{"next_s": 0, "sources": [ORDER]}, {"next_s": None}]
    await reader.main()
    read = edge.calls[1][0]
    assert read["ok"] is False and "403" in read["error"] and json.dumps(read)
    out = capsys.readouterr()
    assert out.out == "kem: not read\n" and out.err == ""


async def test_gives_up_when_dtek_edge_stays_away(edge):
    edge.replies = [500, 500, 500]
    with pytest.raises(SystemExit):
        await reader.main()
