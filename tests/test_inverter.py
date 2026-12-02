from dataclasses import replace
from datetime import date, timedelta
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import ConfigError, load_settings
from app.inverter.deye import DeyeError, Fetch, InverterMonitor, InverterReading, parse_device_latest
from app.inverter.grid_day import GridDay
from app.notify.router import Router
from app.power.state import PowerState, PowerStatus
from app.service import Service
from app.storage.memory import MemoryStore
from app.timeutil import format_duration
from tests.conftest import BASE_ENV, fixture, kyiv, one, snapshot

DEYE_ENV = {
    "DEYE_APP_ID": "202511086802012",
    "DEYE_APP_SECRET": "0" * 32,
    "DEYE_EMAIL": "owner@example.com",
    "DEYE_PASSWORD_SHA256": "A" * 64,
    "DEYE_STATION_ID": "61918417",
}


def device(**changes) -> dict:
    """The inverter's reading from 16.10 17:22: grid on, battery charging from it, panels idle."""
    item = fixture("krem_deye_device_latest_20261016_1722.json")["deviceDataList"][0]
    for point in item["dataList"]:
        if point["key"] in changes:
            point["value"] = changes.pop(point["key"])
    item["dataList"] += [{"key": k, "value": v, "unit": ""} for k, v in changes.items()]
    return item


def test_reading_follows_deye_signs():
    r = parse_device_latest(device(), min_grid_voltage=100)
    assert r.at == kyiv(2026, 10, 16, 17, 22, 3)
    assert (r.soc, r.battery_w, r.load_w, r.pv_w, r.grid_w) == (78, 2613, 141, 0, 2861)
    assert r.grid_present and r.grid_v == 220.5


def test_grid_presence_comes_from_voltage():
    assert not parse_device_latest(device(GridVoltageL1L2="0.00"), 100).grid_present
    assert not parse_device_latest(device(GridVoltageL1L2="62.00"), 100).grid_present
    three_phase = device()
    three_phase["dataList"] = [p for p in three_phase["dataList"] if p["key"] != "GridVoltageL1L2"]
    three_phase["dataList"].append({"key": "GridVoltageL1", "value": "231.0", "unit": "V"})
    assert parse_device_latest(three_phase, 100).grid_present


def test_missing_points_are_none_not_zero():
    item = device(SOC="--")
    item["dataList"] = [p for p in item["dataList"] if p["key"] != "TotalDCInputPower"]
    r = parse_device_latest(item, 100)
    assert r.soc is None and r.pv_w is None
    with pytest.raises(DeyeError):
        parse_device_latest({**device(), "collectionTime": None}, 100)


def test_payload_marks_old_readings():
    r = parse_device_latest(device(), 100)
    fresh = r.to_dict(kyiv(2026, 10, 16, 17, 30), stale_after_s=900)
    assert fresh["time"] == "17:22" and not fresh["stale"]
    assert r.to_dict(kyiv(2026, 10, 16, 17, 40), stale_after_s=900)["stale"]
    yesterday = r.to_dict(kyiv(2026, 10, 17, 7, 0), stale_after_s=900)
    assert yesterday["time"] == "17:22" and yesterday["stale"]


class FakeReader:
    def __init__(self, *results):
        self.results = list(results)

    async def latest(self):
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return Fetch(result, {}) if isinstance(result, InverterReading) else result


def deye_config():
    return load_settings({**BASE_ENV, **DEYE_ENV}).deye


async def test_monitor_keeps_last_reading_and_backs_off():
    monitor = InverterMonitor(deye_config(), clock=lambda: kyiv(2026, 10, 16, 17, 23))
    reading = parse_device_latest(device(), 100)
    assert await monitor.poll(FakeReader(reading)) == 55
    waits = [await monitor.poll(FakeReader(DeyeError("rate limited"))) for _ in range(3)]
    assert waits == [120, 240, 480]
    assert monitor.latest is reading and monitor.failures == 3 and "rate limited" in monitor.last_error
    assert await monitor.poll(FakeReader(reading)) == 55 and monitor.failures == 0


async def test_polls_follow_the_loggers_rhythm():
    now = [kyiv(2026, 10, 16, 17, 23, 0)]
    monitor = InverterMonitor(deye_config(), clock=lambda: now[0])
    first = parse_device_latest(device(), 100)                      # taken 17:22:03
    # The next one should reach the cloud 72 + 40 s after that, at 17:23:55.
    assert await monitor.poll(FakeReader(first)) == 55
    now[0] = kyiv(2026, 10, 16, 17, 23, 55)
    assert await monitor.poll(FakeReader(first)) == 15              # not there yet: one more look
    now[0] = kyiv(2026, 10, 16, 17, 24, 10)
    assert await monitor.poll(FakeReader(first)) == 57              # still not: next upload slot
    second = replace(first, at=kyiv(2026, 10, 16, 17, 23, 15))
    now[0] = kyiv(2026, 10, 16, 17, 24, 20)
    assert await monitor.poll(FakeReader(second)) == 47             # next due 17:25:07
    assert (monitor.cadence, monitor.last_lag_s, monitor.readings, monitor.calls) == (72, 65, 2, 4)


async def test_a_silent_logger_costs_one_poll_per_upload_slot():
    now = [kyiv(2026, 10, 16, 17, 25, 7)]
    monitor = InverterMonitor(deye_config(), clock=lambda: now[0])
    monitor.latest = replace(parse_device_latest(device(), 100), at=kyiv(2026, 10, 16, 17, 23, 15))
    assert await monitor.poll(FakeReader(monitor.latest)) == 15
    for minute in range(26, 60):
        now[0] = kyiv(2026, 10, 16, 17, minute, 7)
        wait = await monitor.poll(FakeReader(monitor.latest))
        assert monitor.MIN_WAIT_S <= wait <= monitor.cadence


def test_schedule_survives_skipped_uploads_and_skewed_clocks():
    monitor = InverterMonitor(deye_config())
    monitor._gaps.extend([72, 144, 73])
    assert monitor.cadence == 73
    monitor.latest = parse_device_latest(device(), 100)
    ahead = monitor.latest.at - timedelta(hours=1)                  # logger clock an hour fast
    assert monitor.next_wait(ahead) == 73 + 40


BATTERIES_ENV = {"DEYE_BATTERIES": "Elevator:2407244424, water:2407244735", "DEYE_BATTERIES_SOURCE": "kem"}


async def test_building_batteries_ride_on_the_same_fetch():
    monitor = InverterMonitor(load_settings({**BASE_ENV, **DEYE_ENV, **BATTERIES_ENV}).deye,
                              clock=lambda: kyiv(2026, 10, 16, 18, 10))
    main = parse_device_latest(device(), 100)
    elevator = replace(main, at=kyiv(2026, 10, 16, 18, 5, 15), soc=90, battery_w=4)
    water = replace(main, at=kyiv(2026, 10, 16, 17, 40), soc=24, battery_w=-1100)
    await monitor.poll(FakeReader(Fetch(main, {"2407244424": elevator, "2407244735": water, "999": main})))
    rows = monitor.batteries_payload(kyiv(2026, 10, 16, 18, 10))
    assert [(r["name"], r["soc"], r["battery_w"], r["stale"]) for r in rows] == [
        ("elevator", 90, 4, False), ("water", 24, -1100, True)]
    # A reading missing from the next answer keeps the last one.
    await monitor.poll(FakeReader(Fetch(main, {"2407244735": replace(water, at=kyiv(2026, 10, 16, 18, 9))})))
    assert [r["stale"] for r in monitor.batteries_payload(kyiv(2026, 10, 16, 18, 10))] == [False, False]


def grid_monitor(store, now, env=None):
    settings = load_settings({**BASE_ENV, **DEYE_ENV, **(env or {})})
    snap = snapshot([one(date(2026, 10, 16), [18, 19, 20])], source="krem")
    return InverterMonitor(settings.deye, clock=lambda: now[0], store=store, router=Router(settings),
                           snapshot=lambda: snap)


async def test_grid_loss_and_return_reach_krem_chats():
    store, now = MemoryStore(), [kyiv(2026, 10, 16, 18, 0)]
    monitor = grid_monitor(store, now)
    await monitor.restore()
    on = replace(parse_device_latest(device(), 100), at=kyiv(2026, 10, 16, 17, 59))
    await monitor.poll(FakeReader(on))
    assert store.queued() == []                                     # first sight only initialises
    off = replace(on, at=kyiv(2026, 10, 16, 18, 1, 12), grid_present=False, grid_v=0.0, soc=88)
    now[0] = kyiv(2026, 10, 16, 18, 2, 5)
    await monitor.poll(FakeReader(off))
    lost = store.queued()
    assert [m.chat_id for m in lost] == ["222", "333"]
    # The schedule has power off 18:00-21:00, so this is the scheduled outage and its end is known.
    assert lost[0].text == ("🔴 <b>Світло зникло</b>\n\n⏱ Було світло: <b>2 хв</b>\n🔋 Батарея: <b>88%</b>\n\n"
                            "⚡ За графіком, відновлення о <b>21:00</b>")
    assert store.data.power_slots[2] == PowerState(PowerStatus.OFF, off.at) and store.data.power is None
    now[0] = kyiv(2026, 10, 16, 18, 41)
    await monitor.poll(FakeReader(replace(off, at=kyiv(2026, 10, 16, 18, 40, 3), grid_present=True, grid_v=229.0)))
    assert store.queued()[-1].text.startswith("🟢 <b>Світло з'явилося</b>\n\n⏱ Не було світла: <b>38 хв</b>")


def test_ukrainian_durations_are_spaced_words():
    assert format_duration(2 * 86400 + 3 * 3600 + 5 * 60, "uk") == "2 дн 3 год 5 хв"
    assert format_duration(2 * 86400 + 3 * 3600 + 5 * 60, "en") == "2d 3h 5m"


async def test_grid_change_while_the_service_was_down_keeps_its_real_time():
    store, now = MemoryStore(), [kyiv(2026, 10, 16, 18, 30)]
    store.data.power_slots[2] = PowerState(PowerStatus.ON, kyiv(2026, 10, 16, 9))
    monitor = grid_monitor(store, now)
    await monitor.restore()
    off = replace(parse_device_latest(device(), 100), at=kyiv(2026, 10, 16, 18, 29), grid_present=False)
    await monitor.poll(FakeReader(off))
    assert store.queued()[0].text.startswith("🔴 <b>Світло зникло</b>\n\n⏱ Було світло: <b>9 год 29 хв</b>")
    assert store.data.power_slots[2] == PowerState(PowerStatus.OFF, off.at)


async def test_grid_messages_can_be_switched_off():
    store, now = MemoryStore(), [kyiv(2026, 10, 16, 18, 30)]
    store.data.power_slots[2] = PowerState(PowerStatus.ON, kyiv(2026, 10, 16, 9))
    monitor = grid_monitor(store, now, {"DEYE_NOTIFY_GRID": "false"})
    await monitor.restore()
    await monitor.poll(FakeReader(replace(parse_device_latest(device(), 100), grid_present=False)))
    assert store.queued() == [] and store.data.power_slots[2].status is PowerStatus.OFF


def test_deye_settings():
    deye = load_settings({**BASE_ENV, **DEYE_ENV}).deye
    assert (deye.source, deye.station_id, deye.device_sn, deye.interval) == ("krem", 61918417, None, 60)
    assert deye.password_sha256 == "a" * 64
    assert deye.base_url == "https://eu1-developer.deyecloud.com"
    assert (deye.batteries, deye.batteries_source) == ((), None)
    with_batteries = load_settings({**BASE_ENV, **DEYE_ENV, **BATTERIES_ENV}).deye
    assert with_batteries.batteries == (("elevator", "2407244424"), ("water", "2407244735"))
    assert with_batteries.batteries_source == "kem"
    assert load_settings(BASE_ENV).deye is None


@pytest.mark.parametrize("change, message", [
    ({"DEYE_PASSWORD_SHA256": "plain password"}, "sha256"),
    ({"DEYE_SOURCE": "nope"}, "not in SOURCES"),
    ({"DEYE_STATION_ID": ""}, "DEYE_STATION_ID"),
    ({"DEYE_BATTERIES": "elevator"}, "name:serial"),
    ({"DEYE_BATTERIES": "a:1", "DEYE_BATTERIES_SOURCE": "nope"}, "not in SOURCES"),
    ({"DEYE_BATTERIES": ",".join(f"b{i}:{i}" for i in range(10))}, "at most 9"),
])
def test_bad_deye_settings(change, message):
    with pytest.raises(ConfigError, match=message):
        load_settings({**BASE_ENV, **DEYE_ENV, **change})


def test_only_the_inverters_source_gets_it(monkeypatch):
    service = Service(load_settings({**BASE_ENV, **DEYE_ENV, **BATTERIES_ENV}), store=MemoryStore(), gateway=object())
    service.inverter.latest = parse_device_latest(device(), 100)
    service.inverter.batteries["water"] = replace(service.inverter.latest, soc=99, battery_w=82)
    service.power.battery_soc, service.power.battery_w, service.power.connected = 86, -2767, True
    monkeypatch.setattr("app.api.now_kyiv", lambda: kyiv(2026, 10, 16, 17, 25))
    http = TestClient(create_app(service))
    krem = http.get("/api/v1/schedule?source=krem").json()
    assert krem["inverter"]["grid_w"] == 2861 and krem["inverter"]["battery_w"] == 2613
    assert krem["inverter"]["time"] == "17:22" and krem["batteries"] == []
    kem = http.get("/api/v1/schedule?source=kem").json()
    assert kem["inverter"] is None
    assert [(b["name"], b["soc"], b["battery_w"]) for b in kem["batteries"]] == [("home", 86, -2767), ("water", 99, 82)]
    health = http.get("/api/v1/health").json()["inverter"]
    assert health["source"] == "krem" and health["cadence_s"] == 72 and health["calls_per_reading"] is None


def scrape(http: TestClient) -> dict[str, tuple[float, Optional[int]]]:
    """The inverter's part of /metrics as {series: (value, timestamp in ms or None)}."""
    samples = {}
    for line in http.get("/metrics").text.splitlines():
        if line.startswith("deye_"):
            series, value, *stamp = line.split(" ")
            samples[series] = (float(value), int(stamp[0]) if stamp else None)
    return samples


def test_metrics_are_stamped_with_the_loggers_time():
    service = Service(load_settings({**BASE_ENV, **DEYE_ENV}), store=MemoryStore(), gateway=object())
    http = TestClient(create_app(service))
    assert scrape(http) == {}
    reading = parse_device_latest(device(DCPowerPV1="1200", DCPowerPV2="900", SOC="--"), 100)
    service.inverter.latest = reading
    ms = int(kyiv(2026, 10, 16, 17, 22, 3).timestamp() * 1000)
    samples = scrape(http)
    assert samples['deye_battery_power_watts{source="krem"}'] == (2613, ms)
    assert samples['deye_grid_power_watts{source="krem"}'] == (2861, ms)
    assert samples['deye_grid_present{source="krem"}'] == (1, ms)
    assert samples['deye_load_today_kwh{source="krem"}'] == (7.4, ms)
    assert samples['deye_battery_discharged_today_kwh{source="krem"}'] == (4.2, ms)
    assert samples['deye_pv_string_power_watts{source="krem",string="2"}'] == (900, ms)
    assert samples['deye_pv_string_voltage_volts{source="krem",string="1"}'] == (110.4, ms)
    assert samples['deye_reading_timestamp_seconds{source="krem"}'] == (ms / 1000, None)
    # Deye's "--" is no point at all, and the grid is split by tariff only once 07:00 was seen.
    assert not [s for s in samples if s.startswith(("deye_battery_soc", "deye_grid_tariff"))]
    service.inverter.grid_day.follow(replace(reading, at=kyiv(2026, 10, 16, 6, 59), grid_today_kwh=2.5),
                                     replace(reading, at=kyiv(2026, 10, 16, 7, 0, 12), grid_today_kwh=2.6))
    samples = scrape(http)
    assert samples['deye_grid_tariff_today_kwh{source="krem",tariff="night"}'] == (2.5, ms)
    assert samples['deye_grid_tariff_today_kwh{source="krem",tariff="day"}'] == (5.5, ms)
    assert http.get("/metrics", headers={"cf-connecting-ip": "203.0.113.7"}).status_code == 404


class SharedToken:
    def __init__(self, shared):
        self.shared = shared

    def shared_token(self):
        return self.shared


def test_reserve_reads_the_batteries_with_the_token_in_use():
    monitor = InverterMonitor(load_settings({**BASE_ENV, **DEYE_ENV, **BATTERIES_ENV}).deye)
    # Not polling yet, or no token yet: nothing to hand over.
    assert monitor.reserve_access() is None
    monitor.cloud = SharedToken(None)
    assert monitor.reserve_access() is None
    monitor.cloud = SharedToken(("tok", kyiv(2026, 12, 1)))
    access = monitor.reserve_access()
    assert access["token"] == "tok" and access["expires_at"] == int(kyiv(2026, 12, 1).timestamp() * 1000)
    assert access["batteries"] == [list(pair) for pair in monitor.config.batteries]
    assert access["min_grid_voltage"] == monitor.config.min_grid_voltage
    # Without building inverters there is nothing for the reserve to read.
    alone = InverterMonitor(deye_config())
    alone.cloud = SharedToken(("tok", kyiv(2026, 12, 1)))
    assert alone.reserve_access() is None


async def test_the_reserve_gets_the_deye_items_each_page_draws_from():
    monitor = InverterMonitor(load_settings({**BASE_ENV, **DEYE_ENV, **BATTERIES_ENV}).deye,
                              clock=lambda: kyiv(2026, 10, 16, 18, 10))
    main = parse_device_latest(device(), 100)
    item = lambda sn, at: {"deviceSn": sn, "collectionTime": at}     # noqa: E731
    assert monitor.reserve_items("krem") is None
    await monitor.poll(FakeReader(Fetch(main, {}, {"M": item("M", 100), "2407244424": item("2407244424", 90),
                                                   "2407244735": item("2407244735", 80)}, "M")))
    assert monitor.reserve_items("krem") == [item("M", 100)]
    assert monitor.reserve_items("kem") == [item("2407244424", 90), item("2407244735", 80)]
    # Each inverter's newest stays: an older answer does not take its place.
    await monitor.poll(FakeReader(Fetch(main, {}, {"2407244424": item("2407244424", 70),
                                                   "2407244735": item("2407244735", 95)}, "M")))
    assert monitor.reserve_items("kem") == [item("2407244424", 90), item("2407244735", 95)]
    assert monitor.reserve_items("other") is None


def test_the_reserves_grid_marks_fill_only_the_hours_missed(tmp_path):
    path = str(tmp_path / "grid-day-krem.json")
    own = GridDay(23, 7, path)
    own.add("2026-12-02", {"23": 9.0})
    own._save()
    # Claimed at the start, before the monitor restores: the file's own mark stays, the missed hour is taken.
    grid = GridDay(23, 7, path)
    assert grid.fill("2026-12-02", {"7": 1.4, "23": 8.0}) == [7]
    assert grid.payload()["marks"] == {"23": 9.0, "7": 1.4}
    again = GridDay(23, 7, path)
    again.restore()
    assert again.payload()["marks"] == {"23": 9.0, "7": 1.4}                 # saved
    assert grid.fill("2026-12-01", {"7": 3.0}) == []                         # an earlier day's: left out
    assert grid.fill("2026-12-03", {"7": 2.0}) == [7] and grid.payload()["marks"] == {"7": 2.0}
    assert grid.fill("2026-12-03", {}) == [] and grid.fill(None, {"7": 1}) == [] and grid.fill("x", {"7": 1}) == []
