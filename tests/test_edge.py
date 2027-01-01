import base64
import copy
import json
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import playwright
import pytest

from app import brain
from app.collector import SourceCollector
from app.config import ConfigError, load_settings
from app.dtek.models import Snapshot
from app.dtek.protocol import parse_house
from app.edge import AWAY_AFTER, Edge
from app.engine.events import ScheduleChange, ScheduleEvent
from app.inverter.reading import parse_device_latest
from app.notify.messages import render_power
from app.notify.router import Router
from app.power.state import PowerState, PowerStatus, PowerTransition
from app.storage.memory import MemoryStore
from app.timeutil import parse_dtek_datetime
from tests.conftest import BASE_ENV, fixture, kyiv, one
from tests.test_collector import DAY_OCT1, DAY_OCT2, FakeSite, fact, hours, texts
from tests.test_inverter import device

PUBLISHED = "📅 <b>Tomorrow's schedule published</b> (02.10)\n\n🔴 08:00 – 10:00"


class FakeEdge(Edge):
    def __init__(self):
        super().__init__("https://edge.test", "key", {"lightbot": "1:a", "schedulebot": "2:b"})
        self.calls = []
        self.up = True
        self.reserve = None
        self.power_left = {}
        self.grid_day = {}
        self.read = None
        self.emergency = None
        self.troubles_there = []

    async def _post(self, source, action, body):
        self.calls.append((action, source, copy.deepcopy(body)))
        if not self.up:
            return None
        if action == "claim" and body.get("power"):
            return {"power": self.power_left.pop(source, None), "grid_day": self.grid_day.get(source)}
        if action == "claim":
            baseline, self.reserve = self.reserve, None
            return {"baseline": baseline, "grid_day": self.grid_day.get(source)}
        if body.get("ask") and self.emergency is not None:
            return {"ok": True, "emergency": self.emergency}
        if body.get("alive") and self.read is not None:
            return {"ok": True, "read": self.read}
        return {"ok": True, "troubles": self.troubles_there}

    def actions(self):
        return [action for action, _, _ in self.calls]


@pytest.fixture
def pipeline(settings):
    store, site, clock, edge = MemoryStore(), FakeSite(), {"now": kyiv(2026, 10, 1, 18)}, FakeEdge()
    collector = SourceCollector(settings.source("kem"), site, store, Router(settings), clock=lambda: clock["now"],
                                edge=edge)
    return collector, site, store, clock, edge


def reserve_read(site, push, now, **extra):
    return brain.process({
        "source": "kem", "now": int(now.timestamp() * 1000), "building": "7",
        "answer": copy.deepcopy(site.answer), "fact": copy.deepcopy(site.fact), "names": {"GPV4.1": "Черга 4.1"},
        "baseline": push["baseline"], "fingerprint": push["fingerprint"],
        "lang": push["lang"], "notify_outages": push["notify_outages"], **extra,
    })


def reserve_reads(site, push, **extra):
    state = {"baseline": push["baseline"], "shown": []}

    def read(now):
        reply = reserve_read(site, dict(push, baseline=state["baseline"]), now, shown=state["shown"], **extra)
        state.update(baseline=reply["baseline"], shown=reply["shown"])
        return reply
    return read


async def test_every_good_cycle_pushes_the_baseline_bot_and_chats(pipeline):
    collector, _, store, clock, edge = pipeline
    await collector.cycle()
    clock["now"] = kyiv(2026, 10, 1, 18, 1)
    await collector.cycle()
    assert edge.actions() == ["claim", "home", "home"]
    push = edge.calls[-1][2]
    assert push["baseline"] == store.data.sources["kem"].baseline
    assert (push["token"], push["chat_ids"], push["lang"], push["notify_outages"]) == ("1:a", ["111", "222"], "en", True)
    assert push["fingerprint"] == collector.config.fingerprint
    assert push["groups"] == []
    assert "power" not in push


async def test_the_reserves_troubles_are_kept_until_they_are_over(pipeline):
    collector, _, _, clock, edge = pipeline
    since = int(kyiv(2026, 10, 1, 9, 17).timestamp() * 1000)
    edge.troubles_there = [{"what": "DTEK", "since": since, "error": "HTTP 403"},
                           {"what": "power", "since": since, "error": "VRM /users/me: HTTP 401"}]
    await collector.cycle()
    assert edge.troubles() == [
        ("reserve", "cannot read DTEK for kem since 01.10 09:17 (HTTP 403)", ""),
        ("reserve", "cannot read kem's power since 01.10 09:17 (VRM /users/me: HTTP 401)", "")]
    edge.troubles_there = []
    clock["now"] += timedelta(minutes=1)
    await collector.cycle()
    assert edge.troubles() == []


async def test_failed_cycle_only_says_it_is_alive(pipeline):
    collector, site, _, clock, edge = pipeline
    site.fail = True
    assert not await collector.cycle()
    assert edge.calls == [("home", "kem", {"alive": True})]
    clock["now"] += timedelta(seconds=30)
    await collector.cycle()
    assert len(edge.calls) == 1
    clock["now"] += timedelta(seconds=31)
    await collector.cycle()
    assert edge.actions() == ["home", "home"]
    site.fail = False
    await collector.cycle()
    assert edge.actions()[-2:] == ["claim", "home"] and "baseline" in edge.calls[-1][2]
    site.fail = True
    clock["now"] += timedelta(seconds=30)
    await collector.cycle()
    assert len(edge.calls) == 4


async def test_pushes_carry_the_power_state_the_reserve_goes_on_from(pipeline):
    collector, site, _, clock, edge = pipeline
    state = PowerState(PowerStatus.OFF, kyiv(2026, 10, 1, 17, 5))
    edge.power = lambda source: state if source == "kem" else None
    await collector.cycle()
    assert edge.calls[-1][2]["power"] == {"on": False, "since": ms(kyiv(2026, 10, 1, 17, 5))}
    site.fail = True
    clock["now"] += timedelta(minutes=2)
    await collector.cycle()
    assert edge.calls[-1][2] == {"alive": True, "power": {"on": False, "since": ms(kyiv(2026, 10, 1, 17, 5))},
                                 "known": ms(kyiv(2026, 10, 1, 18))}


async def test_a_start_takes_back_the_power_the_reserve_watched():
    store, edge = MemoryStore(), FakeEdge()
    async with store.transaction() as tx:
        await tx.save_power_state(PowerState(PowerStatus.ON, kyiv(2026, 10, 1, 7, 30)), 1)
        await tx.save_power_state(PowerState(PowerStatus.ON, kyiv(2026, 10, 1, 6, 0)), 2)
    edge.power_left = {"kem": {"on": False, "since": ms(kyiv(2026, 10, 1, 19, 1))}}
    await edge.take_back_power(store, [("kem", 1), ("krem", 2)])
    assert [(a, s, b) for a, s, b in edge.calls] == [("claim", "kem", {"power": True}), ("claim", "krem", {"power": True})]
    async with store.transaction() as tx:
        assert await tx.load_power_state(1) == PowerState(PowerStatus.OFF, kyiv(2026, 10, 1, 19, 1))
        assert await tx.load_power_state(2) == PowerState(PowerStatus.ON, kyiv(2026, 10, 1, 6, 0))
    edge.up, edge.power_left = False, {"kem": {"on": True, "since": ms(kyiv(2026, 10, 1, 20, 0))}}
    await edge.take_back_power(store, [("kem", 1)])
    async with store.transaction() as tx:
        assert await tx.load_power_state(1) == PowerState(PowerStatus.OFF, kyiv(2026, 10, 1, 19, 1))


async def test_back_after_the_reserve_took_over_sends_nothing_twice(pipeline):
    collector, site, store, clock, edge = pipeline
    await collector.cycle()
    last_push = edge.calls[-1][2]
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    reserve = reserve_read(site, last_push, kyiv(2026, 10, 1, 19, 45))
    assert reserve["texts"] == [PUBLISHED]
    assert reserve["events"] == ["schedule 2026-10-02 published"]
    edge.reserve = reserve["baseline"]
    clock["now"] = kyiv(2026, 10, 1, 20, 30)
    await collector.cycle()
    assert edge.actions()[-2:] == ["claim", "home"]
    assert texts(store) == []
    site.fact = fact("01.10.2026 20:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8)}})
    clock["now"] = kyiv(2026, 10, 1, 20, 41)
    await collector.cycle()
    assert texts(store) == ["📅 <b>Tomorrow's schedule updated</b> (02.10)\n\n"
                            "⏭ Next outage: tomorrow 08:00 – 10:00 → <b>tomorrow 08:00 – 09:00</b>\n\n"
                            "🔴 08:00 – 09:00"]


@pytest.mark.parametrize("reachable", [True, False], ids=["reserve-idle", "reserve-unreachable"])
async def test_back_without_the_reserves_baseline_reports_the_difference(pipeline, reachable):
    collector, site, store, clock, edge = pipeline
    edge.up = reachable
    await collector.cycle()
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    clock["now"] = kyiv(2026, 10, 1, 19, 41)
    await collector.cycle()
    assert texts(store) == [PUBLISHED]
    assert edge.actions() == ["claim", "home", "claim", "home"]


async def test_brain_initialises_without_a_baseline():
    site = FakeSite()
    reply = reserve_read(site, {"baseline": None, "fingerprint": "f", "lang": "en", "notify_outages": True},
                         kyiv(2026, 10, 1, 18))
    assert reply["initialized"] and reply["texts"] == [] and reply["baseline"]["fingerprint"] == "f"
    assert "shown" not in reply


async def test_reserve_in_charge_shows_the_schedule_once(pipeline):
    collector, site, _, _, edge = pipeline
    site.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours(19, 20)}})
    await collector.cycle()
    read = reserve_reads(site, edge.calls[-1][2])
    assert read(kyiv(2026, 10, 1, 18, 10))["texts"] == ["📅 <b>Today's schedule</b> (01.10)\n\n🔴 19:00 – 21:00"]
    assert read(kyiv(2026, 10, 1, 18, 15))["texts"] == []
    assert read(kyiv(2026, 10, 1, 20, 15))["texts"] == []


async def test_reserve_sends_a_day_with_news_once(pipeline):
    collector, site, _, _, edge = pipeline
    await collector.cycle()
    read = reserve_reads(site, edge.calls[-1][2])
    assert read(kyiv(2026, 10, 1, 18, 10))["texts"] == ["📅 <b>Today's schedule</b> (01.10)\n\n✅ No more outages today"]
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    reply = read(kyiv(2026, 10, 1, 19, 45))
    assert reply["texts"] == [PUBLISHED]
    assert [d["date"] for d in reply["shown"]] == ["2026-10-01", "2026-10-02"]
    assert read(kyiv(2026, 10, 2, 0, 5))["texts"] == []


async def test_reserve_shows_tomorrow_published_without_outages(pipeline):
    collector, site, _, _, edge = pipeline
    await collector.cycle()
    read = reserve_reads(site, edge.calls[-1][2])
    read(kyiv(2026, 10, 1, 18, 10))
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours()}})
    reply = read(kyiv(2026, 10, 1, 19, 45))
    assert reply["events"] == []
    assert reply["texts"] == ["📅 <b>Tomorrow's schedule</b> (02.10)\n\n✅ No outages planned"]


async def test_reserve_shows_the_schedule_once_it_applies_again(pipeline):
    """DTEK publishes days during an emergency without schedules; they apply once it becomes a stabilisation outage."""
    collector, site, _, _, edge = pipeline
    house = site.answer["data"]["7"]
    house.update(type="2", start_date="11:35 30.09.2026", end_date="20:00 01.10.2026",
                 sub_type="Екстренні відключення (Аварійне без застосування графіку погодинних відключень)")
    await collector.cycle()
    read = reserve_reads(site, edge.calls[-1][2])
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours(21, 22)}})
    assert read(kyiv(2026, 10, 1, 19, 45))["texts"] == []
    house.update(start_date="20:23 01.10.2026", end_date="23:00 01.10.2026",
                 sub_type="Стабілізаційне відключення (Згідно графіку погодинних відключень)")
    reply = read(kyiv(2026, 10, 1, 20, 30))
    assert reply["events"] == ["outage started"]
    assert reply["texts"] == ["📅 <b>Today's schedule</b> (01.10)\n\n🔴 21:00 – 23:00"]


BLANK = {"sub_type": "", "start_date": "", "end_date": "", "type": "", "sub_type_reason": [], "voluntarily": None, "cek": None}


async def test_the_reserve_holds_what_a_read_lacks(pipeline):
    collector, site, _, _, edge = pipeline
    whole = {DAY_OCT1: {"GPV4.1": hours(21, 22)}, DAY_OCT2: {"GPV4.1": hours(8, 9)}}
    site.fact = fact("01.10.2026 17:50", whole)
    await collector.cycle()
    push = edge.calls[-1][2]
    read = reserve_reads(site, push)
    assert len(read(kyiv(2026, 10, 1, 18, 10))["texts"]) == 1
    house, site.answer["data"]["7"] = site.answer["data"]["7"], BLANK
    state = {"on": True, "since": ms(kyiv(2026, 10, 1, 7, 30))}
    for minute in range(15, 60, 5):
        now = kyiv(2026, 10, 1, 18, minute)
        reply = read(now)
        assert reply["texts"] == [] and reply["baseline"] == push["baseline"]
        page = reserve_page(site, now, baseline=push["baseline"])
        assert [d["date"] for d in page["days"]] == ["2026-10-01", "2026-10-02"] and page["availability"] == "ok"
    off = power_call(site, kyiv(2026, 10, 1, 21, 2), state, False, kyiv(2026, 10, 1, 21, 1), baseline=push["baseline"])
    assert "23:00" in off["texts"][0]
    assert reserve_page(site, now)["availability"] == "no_group"
    site.answer["data"]["7"], site.fact = house, fact("01.10.2026 19:10", [])
    assert read(kyiv(2026, 10, 1, 19, 15))["texts"] == []
    site.fact = fact("01.10.2026 19:20", {**whole, DAY_OCT2: {"GPV4.1": hours()}})
    assert read(kyiv(2026, 10, 1, 19, 25))["events"] == ["schedule 2026-10-02 cleared"]


def test_dtek_news_expires_sooner_than_power_messages(settings):
    router, now = Router(settings), kyiv(2026, 10, 1, 18)
    snapshot = Snapshot("kem", now, ("GPV4.1",), (one(date(2026, 10, 2), off=[8]),), None, "", "")
    event = ScheduleEvent(date(2026, 10, 2), ScheduleChange.PUBLISHED, snapshot.days[0], None)
    news = router.for_events(settings.source("kem"), [event], snapshot, now)
    power = router.for_power(PowerTransition(PowerStatus.OFF, now, now - timedelta(hours=1), "80%"),
                             snapshot, now)
    assert {m.expires_at for m in news} == {now + timedelta(minutes=15)}
    assert {m.expires_at for m in power} == {now + timedelta(hours=6)}


def test_edge_url_and_key_go_together():
    with pytest.raises(ConfigError):
        load_settings(dict(BASE_ENV, EDGE_URL="https://edge.test"))
    settings = load_settings(dict(BASE_ENV, EDGE_URL="https://edge.test/", EDGE_KEY="k"))
    assert (settings.edge_url, settings.edge_key) == ("https://edge.test", "k")


def reserve_page(site, now, read_at=None, **extra):
    return brain.page({
        "source": "kem", "now": int(now.timestamp() * 1000), "building": "7",
        "answer": copy.deepcopy(site.answer), "fact": copy.deepcopy(site.fact), "names": {"GPV4.1": "Черга 4.1"},
        "read_at": int((read_at or now).timestamp() * 1000), "lang": "en", **extra,
    })


def ms(at):
    return int(at.timestamp() * 1000)


def test_reserve_page_shows_the_last_read_and_the_victron():
    site = FakeSite()
    site.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours(19, 20)}, DAY_OCT2: {"GPV4.1": hours(8)}})
    now = kyiv(2026, 10, 1, 19, 30)
    victron = {"grid": False, "grid_since": ms(kyiv(2026, 10, 1, 19, 2)), "grid_at": ms(now) - 40_000,
               "soc": 71.5, "battery_w": -420, "battery_at": ms(now) - 40_000}
    page = reserve_page(site, now, read_at=kyiv(2026, 10, 1, 19, 27), victron=victron)
    assert page["reserve"] is True and page["updated_at"].startswith("2026-10-01T19:27")
    assert [d["date"] for d in page["days"]] == ["2026-10-01", "2026-10-02"]
    assert (page["power"]["state"], page["power"]["since"], page["power"]["verdict"]) == ("off", "19:02", "agree")
    assert page["batteries"] == [{"name": "home", "soc": 71.5, "battery_w": -420, "stale": False}]


def test_reserve_page_without_fresh_power_data_says_so():
    site = FakeSite()
    now = kyiv(2026, 10, 1, 19, 30)
    old = ms(now) - 20 * 60_000
    victron = {"grid": True, "grid_since": None, "grid_at": old, "soc": 40, "battery_w": 0, "battery_at": old}
    page = reserve_page(site, now, read_at=kyiv(2026, 10, 1, 19, 10), victron=victron)
    assert page["power"] is None
    assert page["batteries"] == [{"name": "home", "soc": 40, "battery_w": 0, "stale": True}]


def deye_item(sn, at, **points):
    item = device(**points)
    item.update(deviceSn=sn, collectionTime=str(int(at.timestamp())))
    return item


def test_reserve_page_falls_back_on_the_building_inverters():
    site = FakeSite()
    now = kyiv(2026, 10, 1, 19, 30)
    lift = deye_item("L", now - timedelta(minutes=1), SOC="88", BatteryPower="150", GridVoltageL1L2="0")
    water = deye_item("W", now - timedelta(minutes=2), SOC="64", BatteryPower="-900", GridVoltageL1L2="0")
    deye = {"items": [water, lift], "batteries": [["elevator", "L"], ["water", "W"]], "min_grid_voltage": 100}
    page = reserve_page(site, now, deye=deye)
    assert (page["power"]["state"], page["power"]["since"]) == ("off", None)
    # Deye's BatteryPower is positive while discharging; the page's is positive while charging.
    assert [(b["name"], b["soc"], b["battery_w"], b["stale"]) for b in page["batteries"]] == [
        ("elevator", 88, -150, False), ("water", 64, 900, False)]
    assert page["inverter"] is None
    victron = {"grid": True, "grid_since": ms(now) - 3_600_000, "grid_at": ms(now), "soc": 90, "battery_w": 50,
               "battery_at": ms(now)}
    page = reserve_page(site, now, deye=deye, victron=victron)
    assert (page["power"]["state"], page["power"]["since"]) == ("on", "18:30")
    assert [b["name"] for b in page["batteries"]] == ["home", "elevator", "water"]
    deye["items"][0] = deye_item("W", now, SOC="64", GridVoltageL1L2="231")
    assert reserve_page(site, now, deye=deye)["power"] is None


def test_reserve_page_draws_the_krem_inverter():
    site = FakeSite()
    now = kyiv(2026, 10, 16, 17, 25)
    deye = {"items": [deye_item("K", kyiv(2026, 10, 16, 17, 22))], "main": "K", "min_grid_voltage": 100}
    page = reserve_page(site, now, deye=deye)
    inverter = page["inverter"]
    assert inverter == dict(parse_device_latest(deye["items"][0], 100).to_dict(now, 15 * 60),
                            grid_night_kwh=None, grid_day_kwh=None, pv_forecast_kwh=None)
    assert inverter["time"] == "17:22" and inverter["stale"] is False and inverter["grid_present"] is True
    power = page["power"]
    assert page["batteries"] == [] and (power["state"], power["since"]) == ("on", None)
    since = int(kyiv(2026, 10, 16, 9, 30).timestamp() * 1000)
    powers = [{"on": False, "since": since + 1}, None, {"on": True, "since": since}]
    assert reserve_page(site, now, deye=deye, powers=powers)["power"]["since"] == "09:30"
    old = reserve_page(site, now + timedelta(minutes=20), deye=deye)
    assert old["inverter"]["stale"] is True and old["power"] is None
    assert reserve_page(site, now, deye=dict(deye, main="X"))["inverter"] is None


def test_reserve_page_splits_the_grid_and_shows_the_forecast_the_home_service_pushed():
    site = FakeSite()
    now = kyiv(2026, 10, 16, 23, 40)
    deye = {"items": [deye_item("K", kyiv(2026, 10, 16, 23, 38))], "main": "K", "min_grid_voltage": 100}
    pushed = {"grid_day": {"day": "2026-10-16", "marks": {"7": 2.1}, "night_start_h": 23, "night_end_h": 7},
              "sun": {"2026-10-16": 6.4, "2026-10-17": 3.2}}
    own = {"day": "2026-10-16", "marks": {"23": 7.6}}
    inverter = reserve_page(site, now, deye=deye, inverter=pushed, grid_day=own)["inverter"]
    assert (inverter["grid_today_kwh"], inverter["grid_night_kwh"], inverter["grid_day_kwh"]) == (8.0, 2.5, 5.5)
    assert inverter["pv_forecast_kwh"] == 6.4
    both = reserve_page(site, now, deye=deye, inverter=pushed, grid_day={"day": "2026-10-16", "marks": {"7": 1.0, "23": 7.6}})
    assert both["inverter"]["grid_night_kwh"] == 2.5
    stale = reserve_page(site, now, deye=deye, inverter=pushed, grid_day={"day": "2026-10-15", "marks": {"23": 7.6}})
    assert (stale["inverter"]["grid_night_kwh"], stale["inverter"]["grid_day_kwh"]) == (None, None)
    later = kyiv(2026, 10, 17, 1, 10)
    deye["items"] = [deye_item("K", kyiv(2026, 10, 17, 1, 9), DailyEnergyPurchased="0.4")]
    inverter = reserve_page(site, later, deye=deye, inverter=pushed, grid_day=own)["inverter"]
    assert (inverter["grid_night_kwh"], inverter["grid_day_kwh"], inverter["pv_forecast_kwh"]) == (0.4, 0.0, 3.2)
    deye["items"] = [deye_item("K", kyiv(2026, 10, 16, 14, 58))]
    inverter = reserve_page(site, later, deye=deye, inverter=pushed, grid_day=own)["inverter"]
    assert (inverter["stale"], inverter["pv_forecast_kwh"]) == (True, 6.4)
    deye["items"] = [deye_item("K", kyiv(2026, 10, 19, 12, 0))]
    inverter = reserve_page(site, kyiv(2026, 10, 19, 12, 1), deye=deye)["inverter"]
    assert (inverter["grid_night_kwh"], inverter["grid_day_kwh"], inverter["pv_forecast_kwh"]) == (None, None, None)


async def test_the_inverters_source_pushes_its_day_for_the_reserve_page(pipeline):
    collector, _, _, _, edge = pipeline
    day = {"grid_day": {"day": "2026-10-01", "marks": {"7": 2.1}, "night_start_h": 23, "night_end_h": 7},
           "sun": {"2026-10-01": 6.4}}

    async def inverter(source):
        return day if source == "kem" else None
    edge.inverter = inverter
    await collector.cycle()
    assert edge.calls[-1][2]["inverter"] == day

    async def broken(source):
        raise RuntimeError("no")
    edge.inverter = broken
    await collector.cycle()
    assert edge.calls[-1][0] == "home" and "inverter" not in edge.calls[-1][2]


async def test_the_batteries_source_pushes_what_the_reserve_reads_deye_with(pipeline):
    collector, _, _, _, edge = pipeline
    access = {"token": "t", "expires_at": 1, "base_url": "https://deye.test", "batteries": [["elevator", "1"]],
              "min_grid_voltage": 100}
    edge.deye = lambda source: access if source == "kem" else None
    await collector.cycle()
    assert edge.calls[-1][2]["deye"] == access
    edge.deye = lambda source: None
    await collector.cycle()
    assert "deye" not in edge.calls[-1][2]


def power_call(site, now, state, on, at, battery="71%", lang="en", **extra):
    return brain.power({
        "source": "kem", "now": ms(now), "lang": lang, "building": "7",
        "answer": copy.deepcopy(site.answer), "fact": copy.deepcopy(site.fact), "names": {"GPV4.1": "Черга 4.1"},
        "read_at": ms(now), "state": state, "observed": {"on": on, "at": ms(at), "battery": battery}, **extra,
    })


def test_reserve_power_messages_are_the_home_services():
    site = FakeSite()
    site.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours(19, 20)}})
    first = power_call(site, kyiv(2026, 10, 1, 18, 0), None, True, kyiv(2026, 10, 1, 7, 30))
    assert first == {"state": {"on": True, "since": ms(kyiv(2026, 10, 1, 7, 30))}, "texts": []}
    assert power_call(site, kyiv(2026, 10, 1, 18, 30), first["state"], True, kyiv(2026, 10, 1, 18, 29))["texts"] == []
    off = power_call(site, kyiv(2026, 10, 1, 19, 2), first["state"], False, kyiv(2026, 10, 1, 19, 1))
    transition = PowerTransition(PowerStatus.OFF, kyiv(2026, 10, 1, 19, 1), kyiv(2026, 10, 1, 7, 30), "71%")
    snapshot = brain._snapshot({"source": "kem", "building": "7", "answer": site.answer, "fact": site.fact,
                                "names": {"GPV4.1": "Черга 4.1"}, "now": ms(kyiv(2026, 10, 1, 19, 2))},
                               kyiv(2026, 10, 1, 19, 2), None)
    assert off["texts"] == [render_power(transition, snapshot, kyiv(2026, 10, 1, 19, 2), "en")]
    assert "21:00" in off["texts"][0]
    assert off["state"] == {"on": False, "since": ms(kyiv(2026, 10, 1, 19, 1))}
    back = power_call(site, kyiv(2026, 10, 1, 20, 47), off["state"], True, kyiv(2026, 10, 1, 20, 46), "38%")
    assert back["texts"][0].startswith("🟢") and "38%" in back["texts"][0] and "1h 45m" in back["texts"][0]


def test_reserve_words_the_power_from_the_pushed_baseline():
    site = FakeSite()
    site.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours(19, 20)}})
    baseline = reserve_read(site, {"baseline": None, "fingerprint": "f", "lang": "en", "notify_outages": True},
                            kyiv(2026, 10, 1, 18, 0))["baseline"]
    state = {"on": True, "since": ms(kyiv(2026, 10, 1, 7, 30))}
    off = brain.power({"source": "kem", "now": ms(kyiv(2026, 10, 1, 19, 2)), "lang": "en", "building": "7",
                       "baseline": baseline, "read_at": ms(kyiv(2026, 10, 1, 18, 0)), "state": state,
                       "observed": {"on": False, "at": ms(kyiv(2026, 10, 1, 19, 1)), "battery": "71%"}})
    assert off["texts"] == power_call(site, kyiv(2026, 10, 1, 19, 2), state, False, kyiv(2026, 10, 1, 19, 1))["texts"]
    assert "21:00" in off["texts"][0]
    bare = brain.power({"source": "kem", "now": ms(kyiv(2026, 10, 1, 19, 2)), "lang": "en", "state": state,
                        "observed": {"on": False, "at": ms(kyiv(2026, 10, 1, 19, 1)), "battery": "71%"}})
    assert "21:00" not in bare["texts"][0]


def test_the_service_pushes_the_power_it_messages():
    from app.service import Service
    from tests.test_inverter import DEYE_ENV
    env = {**BASE_ENV, **DEYE_ENV, "EDGE_URL": "https://edge.test", "EDGE_KEY": "k"}
    service = Service(load_settings(env), store=MemoryStore(), gateway=object())
    assert service.power_slots() == [("kem", 1), ("krem", 2)]
    service.power._state = PowerState(PowerStatus.ON, kyiv(2026, 10, 1, 7, 30))
    service.inverter._grid = PowerState(PowerStatus.OFF, kyiv(2026, 10, 1, 6, 0))
    assert service.edge.power("kem") == service.power.state
    assert service.edge.power("krem") == service.inverter.grid
    quiet = Service(load_settings({**env, "DEYE_NOTIFY_GRID": "false"}), store=MemoryStore(), gateway=object())
    assert quiet.power_slots() == [("kem", 1)] and quiet.edge.power("krem") is None


async def test_pushes_carry_the_newest_data_for_the_stand_in_page(pipeline):
    collector, site, _, clock, edge = pipeline
    readings = {"victron": {"grid": True, "grid_at": 1}, "deye_items": [{"deviceSn": "L", "collectionTime": 5}]}
    edge.readings = lambda source: readings if source == "kem" else {}
    await collector.cycle()
    push = edge.calls[-1][2]
    assert push["snapshot"] == collector.latest.to_dict()
    assert (push["victron"], push["deye_items"]) == (readings["victron"], readings["deye_items"])
    site.fail = True
    clock["now"] += timedelta(minutes=2)
    await collector.cycle()
    alive = edge.calls[-1][2]
    assert alive["alive"] and alive["victron"] == readings["victron"] and "snapshot" not in alive

    def broken(source):
        raise RuntimeError("no")
    edge.readings = broken
    site.fail = False
    clock["now"] += timedelta(minutes=1)
    await collector.cycle()
    assert edge.calls[-1][0] == "home" and "victron" not in edge.calls[-1][2] and "snapshot" in edge.calls[-1][2]


def reserve_kept(site, fact_, at):
    return {"house": copy.deepcopy(site.answer["data"]["7"]), "house_ts": site.answer["updateTimestamp"],
            "fact": fact_, "names": {"GPV4.1": "Черга 4.1"}, "read_at": ms(at)}


async def test_the_reserves_newer_read_is_shown_while_dtek_fails_here(pipeline):
    collector, site, store, clock, edge = pipeline
    await collector.cycle()
    site.fail = True
    clock["now"] = kyiv(2026, 10, 1, 18, 10)
    newer = fact("01.10.2026 18:05", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    edge.read = reserve_kept(site, newer, kyiv(2026, 10, 1, 18, 8))
    await collector.cycle()
    snapshot, at, reserve = collector.shown()
    assert at == kyiv(2026, 10, 1, 18, 8) and reserve
    assert [d.date for d in snapshot.days] == [date(2026, 10, 1), date(2026, 10, 2)]
    assert collector.last_success == kyiv(2026, 10, 1, 18) and not collector.healthy() and texts(store) == []
    clock["now"] = kyiv(2026, 10, 1, 18, 12)
    await collector.cycle()
    assert edge.calls[-1][2]["known"] == ms(kyiv(2026, 10, 1, 18, 8)) and collector.shown()[1] == kyiv(2026, 10, 1, 18, 8)
    clock["now"] = kyiv(2026, 10, 1, 18, 15)
    edge.read = {**reserve_kept(site, fact("01.10.2026 18:12", {}), kyiv(2026, 10, 1, 18, 13)), "house": BLANK}
    await collector.cycle()
    assert collector.shown()[1] == kyiv(2026, 10, 1, 18, 13) and collector.shown()[0].days == snapshot.days
    site.fail = False
    clock["now"] = kyiv(2026, 10, 1, 18, 30)
    await collector.cycle()
    assert collector.shown()[1:] == (kyiv(2026, 10, 1, 18, 30), False) and collector.reserve_latest is None
    collector.adopt(reserve_kept(site, newer, kyiv(2026, 10, 1, 18, 20)))
    collector.adopt({"read_at": ms(kyiv(2026, 10, 1, 18, 40)), "house": None})
    assert collector.reserve_latest is None


async def test_the_mini_app_and_the_power_messages_go_by_the_shown_data(monkeypatch):
    from app.api import create_app
    from app.service import Service
    from fastapi.testclient import TestClient
    service = Service(load_settings(BASE_ENV), store=MemoryStore(), gateway=object())
    kem = service.collectors["kem"]
    site = FakeSite()
    newer = fact("01.10.2026 18:05", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    kem.adopt(reserve_kept(site, newer, kyiv(2026, 10, 1, 18, 8)))
    assert service.power._snapshot() is kem.reserve_latest
    monkeypatch.setattr("app.api.now_kyiv", lambda: kyiv(2026, 10, 1, 18, 10))
    page = TestClient(create_app(service)).get("/api/v1/schedule?source=kem").json()
    assert page["updated_at"].startswith("2026-10-01T18:08") and [d["date"] for d in page["days"]][-1] == "2026-10-02"
    assert page["reserve"] is True


async def test_a_claim_hands_back_the_reserves_grid_marks(pipeline):
    collector, _, _, _, edge = pipeline
    taken = []
    edge.grid_marks = lambda source, marks: taken.append((source, marks))
    marks = {"day": "2026-10-01", "marks": {"7": 1.4}}
    edge.grid_day = {"kem": marks}
    await collector.cycle()
    assert taken == [("kem", marks)]
    await edge.claim_power("kem")
    assert taken[-1] == ("kem", marks) and len(taken) == 2
    edge.grid_day = {}
    await edge.claim("kem")
    assert len(taken) == 2

    def broken(source, marks):
        raise RuntimeError("no")
    edge.grid_marks, edge.grid_day = broken, {"kem": marks}
    assert await edge.claim("kem") is None


def test_the_service_takes_the_marks_and_gives_its_readings(tmp_path):
    from app.service import Service
    from tests.test_inverter import BATTERIES_ENV, DEYE_ENV
    env = {**BASE_ENV, **DEYE_ENV, **BATTERIES_ENV, "EDGE_URL": "https://edge.test", "EDGE_KEY": "k",
           "STATE_DIR": str(tmp_path)}
    service = Service(load_settings(env), store=MemoryStore(), gateway=object())
    service.edge.grid_marks("krem", {"day": "2026-12-02", "marks": {"7": 1.4}})
    assert service.inverter.grid_day.payload()["marks"] == {"7": 1.4}
    service.edge.grid_marks("kem", {"day": "2026-12-02", "marks": {"23": 9.0}})
    assert service.inverter.grid_day.payload()["marks"] == {"7": 1.4}
    service.inverter.items = {"1111111111": {"deviceSn": "1111111111", "collectionTime": 1}}
    assert service.edge.readings("kem") == {"deye_items": [{"deviceSn": "1111111111", "collectionTime": 1}]}
    service.power.connected = True
    service.power.battery_soc = 50.0
    assert service.edge.readings("kem")["victron"]["soc"] == 50.0
    assert service.edge.readings("krem") == {}


def test_reserve_page_shows_the_home_services_push_when_it_is_newer():
    from app.dtek.protocol import build_snapshot, parse_fact, parse_house
    site = FakeSite()
    site.fact = fact("01.10.2026 19:20", {DAY_OCT1: {"GPV4.1": hours(19, 20)}, DAY_OCT2: {"GPV4.1": hours(8)}})
    pushed_at = kyiv(2026, 10, 1, 19, 28)
    snapshot = build_snapshot("kem", parse_house(site.answer, "7"), parse_fact(site.fact), {"GPV4.1": "Черга 4.1"},
                              pushed_at)
    now = kyiv(2026, 10, 1, 19, 30)
    page = brain.page({"source": "kem", "now": ms(now), "snapshot": snapshot.to_dict(), "read_at": ms(pushed_at),
                       "lang": "en"})
    assert page["reserve"] is True and page["updated_at"].startswith("2026-10-01T19:28")
    assert [d["date"] for d in page["days"]] == ["2026-10-01", "2026-10-02"]


def test_the_reserve_shows_the_lines_the_home_service_shows():
    from tests.conftest import fixture
    answer = fixture("krem_gethomenum.json")
    data = fact("01.10.2026 06:36", {DAY_OCT1: {"GPV3.1": hours(14), "GPV2.2": hours(18)}})
    request = {"source": "krem", "now": int(kyiv(2026, 10, 1, 12).timestamp() * 1000), "building": "2",
               "answer": answer, "fact": data, "names": {"GPV3.1": "Черга 3.1", "GPV2.2": "Черга 2.2"},
               "baseline": None, "fingerprint": "f", "lang": "uk", "notify_outages": False}
    lines = lambda reply: [line["group"] for line in reply["baseline"]["days"][0]["lines"]]
    assert lines(brain.process(request)) == ["GPV3.1", "GPV2.2"]
    assert lines(brain.process(dict(request, groups=["GPV2.2"]))) == ["GPV2.2"]


ROOT = Path(__file__).resolve().parents[1]


def test_dtek_brain_loads_with_the_standard_library_alone():
    """What `import app.brain` loads is what edge/bundle.py packs, and Python Workers have no site-packages."""
    probe = "import sys; sys.path.insert(0, sys.argv[1]); import app.brain"
    run = subprocess.run([sys.executable, "-B", "-I", "-S", "-c", probe, str(ROOT)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def test_home_claims_a_source_back_before_the_reserves_lease_runs_out():
    lease = re.search(r"^const LEASE_MIN = (\d+);$", (ROOT / "edge" / "worker.js").read_text(), re.M)
    assert lease and AWAY_AFTER < timedelta(minutes=int(lease[1]))


def worker(expression, *args):
    """Evaluates `expression` over worker.js (`w`) and `args` (`a`) with the Node.js that Playwright brings."""
    source = (ROOT / "edge" / "worker.js").read_text()
    source = re.sub(r"^import { DurableObject } .*$", "class DurableObject {}", source, count=1, flags=re.M)
    source = re.sub(r"^import PAGE_HTML .*$", "const PAGE_HTML = '';", source, count=1, flags=re.M)
    script = f"""const w = await import("data:text/javascript;base64,{base64.b64encode(source.encode()).decode()}");
        const a = {json.dumps(args)};
        let out;
        try {{ out = {{ value: {expression} }}; }} catch (e) {{ out = {{ error: e.message }}; }}
        console.log(JSON.stringify(out));"""
    node = Path(playwright.__file__).parent / "driver" / "node"
    run = subprocess.run([node, "--input-type=module", "-"], input=script, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


TWO_GROUPS = {"GPV4.1": hours(8, 9), "GPV2.2": hours(3)}


def copy_file(fact_, **status):
    """A file of the copy, in its collector's order of keys."""
    return json.dumps({
        "status": {"ok": True, "code": "ok", "message": 'DisconSchedule.<key> = {…} "x"', **status},
        "notice": {"text": 'Увага: "fact": {', "fetchedAt": "2026-10-01T19:42:00+03:00"},
        "schedules": {"4.1": {"intervals": [{"kind": "off", "origin": "fact"}]}},
        "raw": {"preset": {"sch_names": {}}, "fact": fact_},
    }, ensure_ascii=False, indent=2) + "\n"


def test_the_copy_is_cut_to_the_houses_groups():
    whole = fact("01.10.2026 19:40", {DAY_OCT1: TWO_GROUPS, DAY_OCT2: TWO_GROUPS})
    read = worker("w.readCopy(...a)", copy_file(whole), ["GPV4.1"])["value"]
    assert read == {"ok": True, "code": "ok", "seen": ms(kyiv(2026, 10, 1, 19, 42)),
                    "fact": {**whole, "data": {day: {"GPV4.1": hours(8, 9)} for day in (DAY_OCT1, DAY_OCT2)}}}
    failed = worker("w.readCopy(...a)", copy_file(None, ok=False, code="waf_blocked"), ["GPV4.1"])["value"]
    assert (failed["ok"], failed["code"], failed["fact"]) == (False, "waf_blocked", None)
    assert worker("w.readCopy(...a)", copy_file({**whole, "data": []}), ["GPV4.1"])["value"]["fact"] is None
    text = copy_file(whole)
    for changed in text.replace('"fact":', '"facts":'), text[:-40], text.replace("\n  }\n}\n", ',"more": {}\n  }\n}\n'):
        assert worker("w.readCopy(...a)", changed, ["GPV4.1"]) == {"error": "fact is not where it was"}


def test_a_schedule_not_whole_for_the_house_is_refused():
    short = {hour: value for hour, value in hours().items() if hour != "24"}
    first, now = {DAY_OCT1: TWO_GROUPS}, "01.10.2026 19:40"
    flaws = [worker("w.flaw(...a)", fact(update, {**first, DAY_OCT2: second}), ["GPV4.1"])["value"]
             for update, second in ((now, TWO_GROUPS), (now, {"GPV2.2": hours()}), (now, {"GPV4.1": short}),
                                    ("2026-10-01 19:40", TWO_GROUPS))]
    missing = "not every hour of GPV4.1 is there"
    assert flaws == [None, missing, missing, "fact.update is not a stamp"]


def test_dteks_stamps_are_compared_by_time():
    stamps = ["30.09.2026 23:59", "01.10.2026 00:10", "01.10.2026 19:40", "01.01.2027 00:00"]
    values = worker("a[0].map(w.stamp)", stamps)["value"]
    assert values == sorted(set(values)) and all(values)
    assert worker("a[0].map(w.stamp)", ["", None, "19:40 01.10.2026", "41.10.2026 19:40"])["value"] == [0, 0, 0, 0]


SUSPENDED = "Екстренні відключення (Аварійне без застосування графіку погодинних відключень)"
NOTICES = {
    **fixture("outage_entries_20261001.json"),
    "suspended": {"type": "2", "sub_type": SUSPENDED, "start_date": "11:35 30.09.2026", "end_date": "20:00 01.10.2026"},
    "planned_like_emergency": {"type": "1", "sub_type": "Аварійні роботи", "start_date": "10:00 01.10.2026", "end_date": ""},
    "other": {"type": "3", "sub_type": "Стабілізаційне відключення", "start_date": "10:00 01.10.2026", "end_date": ""},
    "none": {"type": "", "sub_type": "", "start_date": "", "end_date": ""},
    "building_managed": {"voluntarily": True},
    "other_operator": {"cek": True},
}


@pytest.mark.parametrize("entry", NOTICES.values(), ids=NOTICES)
async def test_the_reserve_rebuilds_the_house_home_knew(pipeline, entry):
    collector, site, _, clock, edge = pipeline
    site.answer["data"]["7"].update({**entry, "sub_type_reason": ["GPV4.1"]})
    await collector.cycle()
    push = edge.calls[-1][2]
    newer = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    at = kyiv(2026, 10, 1, 19, 45)
    read = worker("w.readFrom(a[0], a[0].baseline.outage, a[1], a[2])", push, newer, ms(at))["value"]
    answer = {"result": True, "data": {"7": read["house"]}, "updateTimestamp": read["house_ts"]}
    house, known = parse_house(answer, "7"), collector.latest
    assert (house.groups, house.outage, house.availability) == (known.groups, known.outage, known.availability)
    assert read["names"] == {line.group: line.name for day in known.days for line in day.lines}
    assert house.outage_updated == "19:40 01.10.2026"
    reply = reserve_read(site, push, at, answer=answer, fact=newer)
    assert not any(event.startswith("outage") for event in reply["events"])
    assert reply["baseline"]["outage"] == push["baseline"]["outage"]
    unchanged = worker("w.readFrom(a[0], null, a[1], 0).house_ts", push, site.fact)["value"]
    assert unchanged == known.outage_updated


def test_the_house_without_its_group_is_read_by_the_lines_home_holds():
    day = one(date(2026, 10, 1)).to_dict()
    held, whole = {"groups": [], "days": [day]}, {"groups": ["GPV2.2", "GPV4.1"], "days": []}
    assert worker("a.map(w.groupsOf)", {"snapshot": held}, {"snapshot": whole, "groups": ["GPV4.1"]},
                  {"snapshot": whole, "groups": []}, {})["value"] == [
        {"all": ["GPV4.1"], "shown": ["GPV4.1"]}, {"all": ["GPV2.2", "GPV4.1"], "shown": ["GPV4.1"]},
        {"all": ["GPV2.2", "GPV4.1"], "shown": ["GPV2.2", "GPV4.1"]}, {"all": [], "shown": []}]


def test_a_notice_is_over_at_its_end_in_kyiv_once_home_is_away():
    ends = ["09:34 29.12.2026", "09:34 01.07.2026", "00:00 01.01.2027"]
    # The days the clock changes: an hour that comes twice, and one that does not come.
    ends += [f"{hour:02d}:{minute} {day}" for day in ("25.10.2026", "28.03.2027") for hour in range(24) for minute in ("00", "30")]
    second, lease, day = 1000, 5 * 60_000, 24 * 3600_000
    cases = [(end, ms(at) - day, ms(at) + late) for end in ends for at in [parse_dtek_datetime(end)] for late in (-second, 0)]
    assert worker("a[0].map((c) => w.over(...c))", cases)["value"] == [False, True] * len(ends)

    at = ms(parse_dtek_datetime("09:34 29.12.2026"))
    pushing = [("09:34 29.12.2026", at + day - lease + second, at + day), ("", at + day - lease + second, at + day)]
    assert worker("a[0].map((c) => w.over(...c))", pushing)["value"] == [False, False]
    unreadable = [(end, at, at + 4 * 3600_000 + late) for end in ("", None, "29.12.2026", "31:00 29.12.2026") for late in (-second, 0)]
    assert worker("a[0].map((c) => w.over(...c))", unreadable)["value"] == [False, True] * 4


async def test_a_notice_that_is_over_lets_out_the_schedules_it_kept_back(pipeline):
    collector, site, _, _, edge = pipeline
    site.answer["data"]["7"].update({**NOTICES["suspended"], "sub_type_reason": ["GPV4.1"]})
    site.fact = fact("01.10.2026 17:40", {DAY_OCT1: {"GPV4.1": hours(21)}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    await collector.cycle()
    push = edge.calls[-1][2]
    now = kyiv(2026, 10, 1, 20, 4)
    read = worker("w.readFrom(a[0], null, a[1], a[2])", push, site.fact, ms(now))["value"]
    answer = {"result": True, "data": {"7": read["house"]}, "updateTimestamp": read["house_ts"]}
    left = dict(push, baseline={**push["baseline"], "outage": None})
    # The second as worker.js sends it when the copy is older than what is known.
    for known in site.fact, {**site.fact, "update": "01.10.2026 15:00", "data": {}}:
        reply = reserve_read(site, left, now, answer=answer, fact=known, shown=[])
        assert reply["texts"] == ["📅 <b>Today's schedule</b> (01.10)\n\n🔴 21:00 – 22:00\n\n"
                                  "📅 <b>Tomorrow's schedule</b> (02.10)\n\n🔴 08:00 – 10:00"]
        assert reply["events"] == [] and reply["baseline"] == {**push["baseline"], "outage": None}
