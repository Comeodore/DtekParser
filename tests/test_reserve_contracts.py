"""Each body is made by its producer's own code and read by its consumer's own code: never hand-write one here."""
from contextlib import asynccontextmanager
from datetime import date, timedelta

import pytest
from aiohttp.test_utils import TestServer
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import load_settings
from app.inverter.deye import parse_device_latest
from app.inverter.sun import SunForecast
from app.reserve_hook import ReserveHook, charge_table, ranges
from app.service import Service
from app.storage.memory import MemoryStore
from deye_reserve.config import load_config
from deye_reserve.inputs import Emergency, parse_schedule
from deye_reserve.net import HttpSources
from deye_reserve.state import table_to_list
from deye_reserve.web import make_app
from tests.conftest import BASE_ENV, day, emergency, kyiv, slots, snapshot
from tests.test_inverter import DEYE_ENV, device
from tests.test_reserve_hook import span
from tests.test_reserve_service import ENV as RESERVE_ENV
from tests.test_reserve_service import Slept, T, make, plan_with_tomorrow, ready, with_errors  # noqa: F401
from tests.test_sun import three_models


def server(**env):
    return Service(load_settings({**BASE_ENV, **DEYE_ENV, **env}), store=MemoryStore(), gateway=object())


class Answer:
    def __init__(self, response):
        self.status, self._response = response.status_code, response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._response.json()


class ServerSession:
    """What deye-reserve's HttpSources asks of aiohttp, answered by dtek-service's app at the URL asked."""

    def __init__(self, service):
        self._http = TestClient(create_app(service))

    def get(self, url, params=None):
        return Answer(self._http.get(url, params=params))


def asks(service, config):
    return HttpSources(config, ServerSession(service))


@asynccontextmanager
async def deye_reserve_at(reserve):
    async with TestServer(make_app(reserve)) as http:
        yield str(http.make_url("/"))


async def owners_table(reserve, now):
    async with deye_reserve_at(reserve) as url:
        return charge_table(await ReserveHook(url).plan(), now)


async def test_the_owners_table_is_deye_reserves_plan_for_today_and_tomorrow(make):      # noqa: F811
    reserve, clock, report = await plan_with_tomorrow(make, T(17, 12), DEYE_RESERVE_WRITE="true")
    shown = await owners_table(reserve, clock["now"])
    today, tomorrow = date(2026, 10, 17), date(2026, 10, 18)
    assert [(b["kind"], b["current"], b["from"]) for b in shown["blocks"]] == [
        ("today", True, None), ("tomorrow", False, f"{report.switch_at:%H:%M}")]
    assert [span(b["ranges"]) for b in shown["blocks"]] == [span(ranges(table_to_list(report.tables[d])))
                                                            for d in (today, tomorrow)]
    assert (shown["status"], shown["at"], shown["stale"]) == ("written", "12:00", False)
    assert shown["why"] == {"at": "12:00", "reasons": reserve.state.why[today.isoformat()]["reasons"]}


async def test_the_owners_table_tells_a_failed_write_and_a_plan_kept_without_an_input(make):      # noqa: F811
    reserve, clock = make(now=T(17, 12), DEYE_RESERVE_WRITE="true")
    reserve._sleep = Slept()
    with_errors(reserve, [500] * 4, "540")
    await ready(reserve, clock["now"])
    await reserve.replan(clock["now"], "test")
    reserve.forecast, reserve.sources.weather_ok = None, False
    clock["now"] = T(17, 12, 20)
    kept = await reserve.replan(clock["now"], "hourly")
    shown = await owners_table(reserve, clock["now"])
    assert (shown["status"], shown["fallback"], shown["kept_from"]) == ("failed", kept.fallback, "12:00")


async def test_a_collection_stopped_in_deye_reserve_is_a_problem_in_the_servers_metrics(make):      # noqa: F811
    reserve, clock = make()
    await ready(reserve, clock["now"])
    clock["now"] += timedelta(hours=37)
    stopped = reserve.collecting()
    assert len(stopped) == 2
    async with deye_reserve_at(reserve) as url:
        troubles = await server(DEYE_RESERVE_URL=url).troubles()
    assert [reason for check, reason, _ in troubles if check == "deye-reserve"] == stopped


async def test_deye_reserve_reads_outages_an_emergency_and_a_quiet_season_from_the_servers_schedule(monkeypatch):
    cfg = load_config(RESERVE_ENV)
    now = kyiv(2026, 10, 1, 12, 0)
    dtek = server()
    krem = dtek.collectors["krem"]
    monkeypatch.setattr("app.api.now_kyiv", lambda: now)
    sources = asks(dtek, cfg)

    async def read(*days, outage=None):
        krem.latest, krem.last_success = snapshot(days, outage, source="krem"), now - timedelta(minutes=1)
        return parse_schedule(await sources.schedule(), cfg.group, now, timedelta(hours=cfg.schedule_max_age_h))
    both = (day(now.date(), (cfg.group, slots(off=[16, 17, 23], second=[20]))),
            day(now.date() + timedelta(days=1), (cfg.group, slots(off=[0, 1]))))
    schedule = await read(*both)
    assert schedule.outages == ((kyiv(2026, 10, 1, 16), kyiv(2026, 10, 1, 18)),
                                (kyiv(2026, 10, 1, 20, 30), kyiv(2026, 10, 1, 21)),
                                (kyiv(2026, 10, 1, 23), kyiv(2026, 10, 2, 2)))
    assert schedule.tomorrow_published and schedule.group_found and schedule.updated == krem.latest.schedule_updated
    with pytest.raises(Emergency):
        await read(*both, outage=emergency(suspended=True))
    quiet = await read()
    assert quiet.outages == () and not quiet.tomorrow_published


async def test_deye_reserve_plans_and_samples_grid_charging_by_the_servers_reading(make, monkeypatch):    # noqa: F811
    reserve, clock = make(now=T(17, 18))
    dtek = server()
    monkeypatch.setattr("app.api.now_kyiv", lambda: clock["now"])
    reserve.sources.inverter = asks(dtek, reserve.cfg).inverter

    def read(**points):
        item = device(**points)
        item["collectionTime"] = str(int(clock["now"].timestamp()) - 30)
        dtek.inverter.latest = parse_device_latest(item, 100)
        return dtek.inverter.latest
    charging = read()
    await ready(reserve, clock["now"])
    report = await reserve.replan(clock["now"], "test")
    assert report.reading_fresh and (report.real_soc, report.grid_present) == (charging.soc, True)
    await reserve.watch(clock["now"])
    clock["now"] += timedelta(minutes=3)
    read(TotalDCInputPower="2500")
    await reserve.watch(clock["now"])
    assert reserve.state.charge_samples == [[charging.at.isoformat(), charging.battery_w, charging.grid_w,
                                             charging.load_w, charging.soc]]


async def test_deye_reserve_takes_the_servers_sun_forecast(make):      # noqa: F811
    now = T(18, 5, 40)
    reserve, _ = make(now=now)
    dtek = server(**{k: RESERVE_ENV[k] for k in ("DEYE_RESERVE_LATITUDE", "DEYE_RESERVE_LONGITUDE",
                                                 "DEYE_RESERVE_PV_PER_GTI")})

    async def open_meteo():
        return three_models()
    dtek.sun = SunForecast(dtek.settings.sun, clock=lambda: now, fetch=open_meteo)
    assert await dtek.sun.refresh(now)
    reserve.sources.sun = asks(dtek, reserve.cfg).sun
    await reserve.refresh_forecast(now)
    forecast = reserve.forecast
    assert forecast is not None and forecast.fetched_at == dtek.sun.fetched_at
    assert forecast.models[now.date()] == list(reserve.cfg.sun_models)
    assert {d.isoformat(): round(forecast.total_kwh(d), 2) for d in forecast.models} == dtek.sun.days(now)
