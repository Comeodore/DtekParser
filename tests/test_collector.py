import copy
import json

import pytest

from app.collector import SourceCollector, error_kind
from app.dtek.client import FetchError, RawData, SiteDown
from app.notify.router import Router
from app.storage.memory import MemoryStore
from tests.conftest import fixture, kyiv

HOURS_ON = {str(h): "yes" for h in range(1, 25)}
DAY_OCT1, DAY_OCT2 = "1790802000", "1790888400"


def fact(update, days):
    return {"update": update, "today": int(DAY_OCT1), "data": days}


def hours(*off):
    result = dict(HOURS_ON)
    for h in off:
        result[str(h + 1)] = "no"
    return result


class FakeSite:
    def __init__(self):
        self.answer = fixture("kem_gethomenum.json")
        self.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours()}})
        self.names = {"GPV4.1": "Черга 4.1"}
        self.fail = False

    async def fetch(self):
        if self.fail:
            raise FetchError("TimeoutError: page did not load")
        return RawData(copy.deepcopy(self.answer), copy.deepcopy(self.fact), dict(self.names), ["yes", "no"])


@pytest.fixture
def pipeline(settings):
    store, site, clock = MemoryStore(), FakeSite(), {"now": kyiv(2026, 10, 1, 18)}
    collector = SourceCollector(settings.source("kem"), site, store, Router(settings), clock=lambda: clock["now"])
    return collector, site, store, clock


def texts(store):
    return [m.text for m in store.queued() if m.chat_id == "111"]


async def test_first_cycle_initialises_without_messages(pipeline):
    collector, _, store, _ = pipeline
    assert await collector.cycle()
    assert store.queued() == []
    assert store.data.sources["kem"].snapshot["days"][0]["date"] == "2026-10-01"
    assert collector.healthy()


async def test_tomorrow_published_reaches_every_chat_once(pipeline):
    collector, site, store, clock = pipeline
    await collector.cycle()
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    clock["now"] = kyiv(2026, 10, 1, 19, 41)
    await collector.cycle()
    await collector.cycle()
    assert [m.chat_id for m in store.queued()] == ["111", "222"]
    assert texts(store) == ["📅 <b>Tomorrow's schedule published</b> (02.10)\n\n🔴 08:00 – 10:00"]


async def test_fetch_failures_do_not_touch_the_baseline(pipeline):
    collector, site, store, clock = pipeline
    await collector.cycle()
    baseline_before = json.dumps(store.data.sources["kem"].baseline, sort_keys=True)
    site.fail = True
    for minute in range(1, 6):
        clock["now"] = kyiv(2026, 10, 1, 18, minute)
        assert not await collector.cycle()
    assert collector.failures == 5
    assert json.dumps(store.data.sources["kem"].baseline, sort_keys=True) == baseline_before
    assert store.queued() == []


async def test_first_error_names_a_run_of_failures(pipeline):
    collector, site, _, clock = pipeline
    site.fail = True
    assert not await collector.cycle()
    original = site.fetch

    async def http_502():
        raise FetchError("Error: getHomeNum HTTP 502: <html>")
    site.fetch = http_502
    assert not await collector.cycle()
    assert collector.first_error == "fetch: TimeoutError: page did not load"
    assert collector.last_error == "fetch: Error: getHomeNum HTTP 502: <html>"
    site.fetch, site.fail = original, False
    assert await collector.cycle()
    assert (collector.first_error, collector.last_error) == ("", "")


@pytest.mark.parametrize("error, kind", [
    ("fetch: Error: Page.evaluate: Error: getHomeNum HTTP 502: <html>", "HTTP 502"),
    ("fetch: TimeoutError: Page.wait_for_function: Timeout 29999ms exceeded.", "timeout"),
    ("fetch: Error: Page.evaluate: AbortError: signal is aborted without reason", "timeout"),
    ("fetch: Incapsula shows an hCaptcha; solve it with tools/solve_captcha.sh", "Incapsula challenge"),
    ("fetch: getHomeNum answered result=False", "fetch: getHomeNum"),
    ("store: ConnectionRefusedError: [Errno 111]", "store: ConnectionRefusedError"),
])
def test_error_kind(error, kind):
    assert error_kind(error) == kind


async def test_failed_commit_loses_nothing(pipeline):
    collector, site, store, clock = pipeline
    await collector.cycle()
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8)}})
    store.fail_next_commit = True
    assert not await collector.cycle()
    assert store.queued() == []
    assert await collector.cycle()
    assert len(texts(store)) == 1


async def test_restart_does_not_resend_or_swallow(pipeline, settings):
    collector, site, store, clock = pipeline
    await collector.cycle()
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8)}})
    restarted = SourceCollector(settings.source("kem"), site, store, Router(settings), clock=lambda: clock["now"])
    await restarted.restore()
    assert restarted.latest is not None
    await restarted.cycle()
    await restarted.cycle()
    assert len(texts(store)) == 1


async def test_a_house_given_blank_for_ten_minutes_says_nothing_and_stays_shown(pipeline, caplog):
    collector, site, store, clock = pipeline
    caplog.set_level("INFO", logger="app.collector")
    site.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours(19, 20)}})
    whole = dict(fixture("outage_entries_20261001.json")["emergency"], sub_type_reason=["GPV4.1"])
    site.answer["data"]["7"] = whole
    await collector.cycle()
    before = collector.latest
    site.answer["data"]["7"] = {**{key: "" for key in whole}, "sub_type_reason": [], "voluntarily": None, "cek": None}
    for minute in range(1, 11):
        clock["now"] = kyiv(2026, 10, 1, 18, minute)
        assert await collector.cycle()
        assert (collector.latest.days, collector.latest.outage) == (before.days, before.outage)
    assert collector.latest.availability is before.availability
    assert store.data.sources["kem"].snapshot == collector.latest.to_dict()
    site.answer["data"]["7"] = whole
    for minute in (11, 12):
        clock["now"] = kyiv(2026, 10, 1, 18, minute)
        await collector.cycle()
    assert texts(store) == []
    assert [r.message for r in caplog.records if "lack" in r.message] == [
        "[kem] DTEK's answer lacks the house's group and its notice: holding the last known",
        "[kem] no longer holding what DTEK's answer lacked: the house's group and its notice"]


async def test_a_house_given_blank_over_midnight_says_nothing(pipeline, caplog):
    collector, site, store, clock = pipeline
    caplog.set_level("INFO", logger="app.collector")
    whole = dict(fixture("outage_entries_20261001.json")["emergency"], sub_type_reason=["GPV4.1"])
    site.answer["data"]["7"] = whole
    await collector.cycle()
    notice = collector.latest.outage
    site.answer["data"]["7"] = {**dict.fromkeys(whole, ""), "sub_type_reason": []}
    for clock["now"] in (kyiv(2026, 10, 1, 23, 58), kyiv(2026, 10, 1, 23, 59), kyiv(2026, 10, 2, 0, 0),
                         kyiv(2026, 10, 2, 0, 1), kyiv(2026, 10, 2, 0, 2)):
        assert await collector.cycle()
        assert collector.latest.outage == notice
    assert collector.latest.days == ()
    site.answer["data"]["7"] = whole
    for clock["now"] in (kyiv(2026, 10, 2, 0, 4), kyiv(2026, 10, 2, 0, 5)):
        await collector.cycle()
    assert texts(store) == []
    assert [r.message for r in caplog.records if "lack" in r.message] == [
        "[kem] DTEK's answer lacks the house's group and its notice: holding the last known",
        "[kem] no longer holding what DTEK's answer lacked: the house's group and its notice"]


@pytest.mark.parametrize("lacking", [{DAY_OCT1: {"GPV4.1": hours()}}, []], ids=["tomorrow-missing", "no-days-at-all"])
async def test_only_a_published_day_without_outages_cancels_them(pipeline, caplog, lacking):
    collector, site, store, clock = pipeline
    site.fact = fact("01.10.2026 19:40", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours(8, 9)}})
    await collector.cycle()
    days = collector.latest.days
    site.fact = fact("01.10.2026 19:50", lacking)
    for minute in range(30):
        clock["now"] = kyiv(2026, 10, 1, 20, minute)
        await collector.cycle()
    assert texts(store) == [] and collector.latest.days == days
    assert len([r for r in caplog.records if "DTEK's answer lacks" in r.message and "02.10" in r.message]) == 1
    site.fact = fact("01.10.2026 20:30", {DAY_OCT1: {"GPV4.1": hours()}, DAY_OCT2: {"GPV4.1": hours()}})
    await collector.cycle()
    assert texts(store) == ["📅 <b>Tomorrow's outages cancelled</b> (02.10)\n\n"
                            "⏭ Next outage: tomorrow 08:00 – 10:00 → <b>—</b>\n\n✅ No outages planned"]


async def test_todays_outages_published_away_are_no_more(pipeline):
    collector, site, store, _ = pipeline
    site.fact = fact("01.10.2026 06:50", {DAY_OCT1: {"GPV4.1": hours(19, 20)}})
    await collector.cycle()
    site.fact = fact("01.10.2026 18:05", {DAY_OCT1: {"GPV4.1": hours()}})
    await collector.cycle()
    assert len(texts(store)) == 1 and texts(store)[0].endswith("✅ No more outages today")


async def test_emergency_notice_and_restoration_change(pipeline):
    collector, site, store, clock = pipeline
    await collector.cycle()
    entry = fixture("outage_entries_20261001.json")["emergency"]
    site.answer["data"]["7"] = dict(entry, sub_type_reason=["GPV4.1"])
    await collector.cycle()
    site.answer["data"]["7"]["end_date"] = "17:30 01.10.2026"
    await collector.cycle()
    sent = texts(store)
    assert sent[0].startswith("🚨 <b>Emergency outage</b>")
    assert sent[1].startswith("🕐 <b>Restoration time changed</b>\n\n15:04 → <b>until 17:30</b>")


async def test_krem_does_not_get_outage_notices(settings):
    store, site = MemoryStore(), FakeSite()
    site.answer = fixture("krem_gethomenum.json")
    site.fact = fact("01.10.2026 06:36", {DAY_OCT1: {"GPV3.1": hours(), "GPV2.2": hours()}})
    clock = lambda: kyiv(2026, 10, 1, 12)
    collector = SourceCollector(settings.source("krem"), site, store, Router(settings), clock=clock)
    await collector.cycle()
    site.answer["data"]["2"] = dict(fixture("outage_entries_20261001.json")["emergency"],
                                     sub_type_reason=["GPV3.1", "GPV2.2"])
    await collector.cycle()
    assert store.queued() == []
    assert collector.latest.outage is not None


async def test_dtek_site_not_answering_is_waited_out_without_alarm(pipeline):
    collector, site, _, clock = pipeline
    assert await collector.cycle()

    async def timeout():
        raise SiteDown("TimeoutError: Page.goto: Timeout 45000ms exceeded.")
    original, site.fetch = site.fetch, timeout
    for clock["now"] in (kyiv(2026, 10, 1, 18, 1), kyiv(2026, 10, 1, 18, 3), kyiv(2026, 10, 1, 23)):
        assert not await collector.cycle()
    assert not collector.healthy() and not collector.alarming()
    site.fetch = original
    assert await collector.cycle()
    assert not collector.site_down


async def test_other_failures_alarm_after_3_minutes(pipeline):
    collector, site, _, clock = pipeline
    assert await collector.cycle()
    site.fail = True
    for minute in (1, 2):
        clock["now"] = kyiv(2026, 10, 1, 18, minute)
        assert not await collector.cycle()
    assert not collector.alarming()
    clock["now"] = kyiv(2026, 10, 1, 18, 3)
    assert not await collector.cycle()
    assert collector.alarming()


async def test_krem_shows_the_chosen_line_and_journals_the_other(tmp_path, caplog):
    from app.config import load_settings
    from tests.conftest import BASE_ENV
    settings = load_settings({**BASE_ENV, "KREM_GROUPS": "GPV2.2"})
    store, site, clock = MemoryStore(), FakeSite(), {"now": kyiv(2026, 10, 1, 12)}
    site.answer = fixture("krem_gethomenum.json")
    site.names = {"GPV3.1": "Черга 3.1", "GPV2.2": "Черга 2.2"}
    site.fact = fact("01.10.2026 06:36", {DAY_OCT1: {"GPV3.1": hours(), "GPV2.2": hours()}})
    path = tmp_path / "lines-krem.jsonl"

    def collector():
        return SourceCollector(settings.source("krem"), site, store, Router(settings), clock=lambda: clock["now"],
                               lines_path=str(path))
    krem = collector()
    caplog.set_level("INFO", logger="app.dtek.lines")
    await krem.cycle()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[0] == {"at": "2026-10-01T12:00:00+03:00", "groups": ["GPV3.1", "GPV2.2"], "shown": ["GPV2.2"]}
    assert [(r["group"], r["shown"]) for r in rows[1:]] == [("GPV3.1", False), ("GPV2.2", True)]

    site.fact = fact("01.10.2026 12:10", {DAY_OCT1: {"GPV3.1": hours(14, 15), "GPV2.2": hours()}})
    clock["now"] = kyiv(2026, 10, 1, 12, 11)
    await krem.cycle()
    assert store.queued() == []
    assert "hidden line Черга 3.1 (GPV3.1), 01.10: 14:00–16:00" in caplog.text
    last = json.loads(path.read_text().splitlines()[-1])
    assert (last["group"], last["shown"], last["slots"][14]) == ("GPV3.1", False, "power_off")

    site.fact = fact("01.10.2026 12:20", {DAY_OCT1: {"GPV3.1": hours(14, 15), "GPV2.2": hours(18)}})
    clock["now"] = kyiv(2026, 10, 1, 12, 21)
    await krem.cycle()
    sent = [m.text for m in store.queued() if m.chat_id == "222"]
    assert len(sent) == 1 and "18:00 – 19:00" in sent[0] and "Лінія" not in sent[0] and "14:00" not in sent[0]

    before = path.read_text()
    restarted = collector()
    clock["now"] = kyiv(2026, 10, 1, 12, 30)
    await restarted.cycle()
    assert path.read_text() == before

    house = site.answer["data"]["2"]
    site.answer["data"]["2"] = dict(house, sub_type_reason=[])
    await restarted.cycle()
    site.answer["data"]["2"] = house
    await restarted.cycle()
    rows = [json.loads(line) for line in path.read_text().removeprefix(before).splitlines()]
    assert [(r["groups"], r["shown"]) for r in rows] == [([], []), (["GPV3.1", "GPV2.2"], ["GPV2.2"])]


async def test_krem_without_a_choice_keeps_no_journal(settings, tmp_path):
    store, site = MemoryStore(), FakeSite()
    site.answer = fixture("krem_gethomenum.json")
    site.names = {"GPV3.1": "Черга 3.1", "GPV2.2": "Черга 2.2"}
    site.fact = fact("01.10.2026 06:36", {DAY_OCT1: {"GPV3.1": hours(), "GPV2.2": hours()}})
    krem = SourceCollector(settings.source("krem"), site, store, Router(settings), clock=lambda: kyiv(2026, 10, 1, 12),
                           lines_path=str(tmp_path / "lines-krem.jsonl"))
    await krem.cycle()
    assert [line.group for line in krem.latest.days[0].lines] == ["GPV3.1", "GPV2.2"]
    assert not (tmp_path / "lines-krem.jsonl").exists()
