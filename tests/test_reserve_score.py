from datetime import date, timedelta

import pytest

from deye_reserve.archive import Archive
from deye_reserve.planner import FULL_TABLE, Params, plain_table
from deye_reserve.reserve import find_lost, new_ones, remember, reserve, with_surprises
from deye_reserve.score import Day, score_day, score_lines, sun_w
from deye_reserve.state import table_to_list
from tests.test_reserve_service import T, make, ready, with_tomorrow      # noqa: F401 (make is a fixture)

P = Params()
FLAT = {h: 300.0 for h in range(24)}


def points(start, hours, load=300.0, pv=0.0, soc=100.0, lost=()):
    out, t = [], start
    while t < start + timedelta(hours=hours):
        away = any(a <= t < b for a, b in lost)
        sun = pv(t) if callable(pv) else pv
        grid = 0.0 if away else max(10.0, load - sun + 40)
        out.append({"timeStamp": t.timestamp(), "consumptionPower": load, "generationPower": sun, "batterySOC": soc,
                    "wirePower": grid, "purchasePower": grid or None})
        t += timedelta(minutes=5)
    return out


def test_outages_are_found_in_deyes_history():
    lost = [(T(5, 9), T(5, 12)), (T(5, 12, 5), T(5, 13)),
            (T(5, 15), T(5, 15, 10)),                           # the import crossing zero in the sun
            (T(5, 23, 30), T(6, 2))]
    found = find_lost(points(T(5, 0), 25, lost=lost))
    assert found == [(T(5, 9), T(5, 13))]


def test_only_what_was_not_announced_in_time_is_a_surprise():
    def row(at, *outages):
        return {"at": at.isoformat(), "kind": "replan", "outages": [[a.isoformat(), b.isoformat()] for a, b in outages]}
    rows = [row(T(5, 1), (T(5, 9), T(5, 12))),
            row(T(5, 7), (T(5, 9), T(5, 15))),
            {"at": T(5, 2).isoformat(), "kind": "replan", "outages": None}]
    a, b = with_surprises([(T(5, 9), T(5, 14)), (T(7, 1), T(7, 3))], rows)
    assert a.surprise_h == pytest.approx(2) and b.surprise_h == pytest.approx(2)
    assert with_surprises([(T(1, 1), T(1, 3))], rows)[0].surprise_h is None
    assert new_ones([(a.start, a.end), (b.start, b.end)], [a]) == [(b.start, b.end)]


def test_the_reserve_is_least_without_schedules_and_full_with_heavy_ones():
    def off(day, *hours):
        return tuple((T(day, a), T(day, b)) for a, b in hours)

    def kept(*outages, before=None):
        return reserve(remember(before or {}, sum(outages, ()), date(2026, 10, 17)), FLAT, P)
    quiet = kept()
    assert quiet.soc == P.day_floor and "графіків немає" in quiet.line() and "вистачить приблизно на" in quiet.line()
    assert quiet.covers_h == pytest.approx((P.day_floor - 10) / 100 * P.capacity_kwh * P.efficiency / 0.3, abs=0.1)
    light, more = kept(off(17, (0, 2))), kept(off(18, (0, 2), (12, 14)))
    assert P.day_floor < light.soc < more.soc < 100 and "за графіком до 4.0 год" in more.line()
    assert kept(off(17, (0, 4), (12, 16))).soc == kept(off(18, (4, 16))).soc == 100
    assert kept(off(17, (0, 4)), off(18, (0, 2))) == more
    assert kept(off(19, (0, 12))) == quiet
    assert kept(before={"2026-10-10": 8.0}).soc == 100 and kept(before={"2026-10-09": 8.0}) == quiet
    assert kept(before={"2026-10-18": 8.0}) == quiet and kept(before={"2026-10-17": 8.0}).soc == 100
    assert reserve({}, None, P).covers_h is None


def test_the_sun_is_measured_unless_a_full_battery_holds_the_panels_down():
    assert sun_w(900, 80, 0, 2000) == (900, True)
    assert sun_w(200, 100, 350, 2000) == (200, True)
    assert sun_w(300, 100, 20, 2000) == (2000, False)
    assert sun_w(2500, 100, 20, 2000) == (2500, True)


def test_a_day_is_scored_against_the_real_one_the_full_table_and_hindsight():
    day = Day(date(2026, 10, 5), points(T(5, 0), 24, lost=[(T(5, 9), T(5, 13))]), {})
    assert day.complete and day.lost() == ((T(5, 9), T(5, 13)),)
    rows = [{"kind": "replan", "at": T(4, 20).isoformat(), "table": table_to_list(plain_table(P, 80))}]
    s = score_day(day, rows, P, {})
    assert s["day"] == "2026-10-05" and s["lost_h"] == 4 and s["real"]["load"] == pytest.approx(7.2)
    assert s["plan"]["start"] == 100 and s["plan"]["uah"] < s["full"]["uah"] and s["plan"]["battery_kwh"] > 1.2
    assert s["real"]["uah"] < s["full"]["uah"] < s["real"]["uah"] + 6
    assert s["hindsight"]["uah_adj"] <= s["plan"]["uah_adj"] and s["hindsight"]["unserved_kwh"] == 0
    assert s["plan"]["cover_h"] < s["full"]["cover_h"]
    assert "covers" in score_lines([s])[0] and score_lines([s])[1].startswith("1 days: plan ")
    assert score_day(day, rows, P, {"plan": 30.0})["plan"]["start"] == 30


def test_a_battery_that_runs_out_shows():
    day = Day(date(2026, 10, 5), points(T(5, 0), 24, load=800, lost=[(T(5, 8), T(5, 22))]), {})
    s = score_day(day, [], P, {"plan": 45.0, "full": 100.0})
    assert s["full"]["unserved_kwh"] > 0 and s["full"]["lowest"] == pytest.approx(P.shutdown_soc)
    assert not Day(date(2026, 10, 5), points(T(5, 0), 12), {}).complete


async def test_each_night_the_days_over_are_learned_from_once(make):      # noqa: F811
    service, clock = make()
    service.state.scored = "2026-10-09"
    hours = [178]                       # 16.10 only to 16:00: the logger is late

    async def history(station_id, start, end):
        return points(T(9, 6), hours[0], lost=[(T(d, 9), T(d, 13)) for d in (10, 12, 13, 15)])
    service.deye.history_power = history
    await ready(service, clock["now"])
    assert service.state.scored == "2026-10-15" and service.health()["score"]["days"] == 6
    service.load, hours[0] = None, 200
    await service.refresh_history(clock["now"])
    scores = list(service.archive.read("score"))
    assert [s["day"] for s in scores] == [f"2026-10-{d:02d}" for d in range(10, 17)]
    assert service.state.scored == "2026-10-16" and service.health()["score"]["days"] == 7
    outages = list(service.archive.read("outage"))
    assert len(outages) == 4 and all(o["surprise_h"] is None for o in outages)
    service.load = None
    await service.refresh_history(clock["now"])
    assert len(list(service.archive.read("score"))) == 7 and len(list(service.archive.read("outage"))) == len(outages)
    assert "score" not in "".join(service.collecting())


async def test_a_new_planner_is_scored_from_its_first_whole_day(make):      # noqa: F811
    service, clock = make()
    await ready(service, clock["now"])
    assert service.state.scored == "2026-10-17" and list(service.archive.read("score")) == []


def test_an_archive_line_cut_off_by_a_power_cut_costs_only_itself(tmp_path):
    archive = Archive(tmp_path)
    archive.add("score", T(1, 0), day="a", x=list(range(50)))
    archive.add("score", T(2, 0), day="b", x=list(range(50)))
    path = tmp_path / "score-2026-10.jsonl.gz"
    path.write_bytes(path.read_bytes()[:-20])
    assert [s["day"] for s in archive.read("score")] == ["a"]
    archive.add("score", T(3, 0), day="c")
    archive.add("score", T(3, 0) + timedelta(days=40), day="d")
    assert [s["day"] for s in archive.read("score")] == ["a", "c", "d"]
    assert [s["day"] for s in archive.read("score", since=T(30, 0) + timedelta(days=5))] == ["d"]


async def test_while_nothing_is_written_the_plan_drives_a_battery_of_its_own(make):   # noqa: F811
    service, clock = make()
    service.sources.reading = {"soc": 100.0, "grid_present": True, "load_w": 1000.0, "pv_w": 0.0, "grid_w": 1040.0}
    await ready(service, clock["now"])
    report = await service.replan(clock["now"], "test")
    assert report.soc == 100 and report.table != FULL_TABLE
    for _ in range(30):
        clock["now"] += timedelta(minutes=3)
        await service.watch(clock["now"])
    report = await service.replan(clock["now"], "test")
    assert report.soc == pytest.approx(100 - 1.5 / 0.95 / 10.24 * 100, abs=1) and report.real_soc == 100
    row = [r for r in service.journal.read() if r["kind"] == "replan"][-1]
    assert row["soc"] == 100 and row["plan_soc"] == report.soc and row["reserve"]["soc"] >= 45
    service.sources.reading = {**service.sources.reading, "grid_present": False, "grid_w": 0.0, "load_w": 3000.0}
    for _ in range(50):
        clock["now"] += timedelta(minutes=3)
        await service.watch(clock["now"])
    assert service.state.shadow["soc"] == pytest.approx(10, abs=0.1)


async def test_a_plan_that_is_written_goes_by_the_real_battery(make):      # noqa: F811
    service, clock = make(DEYE_RESERVE_WRITE="true")
    service.state.shadow = {"at": T(17, 15).isoformat(), "soc": 30.0}
    await ready(service, clock["now"])
    assert (await service.replan(clock["now"], "test")).soc == 82 and service.state.shadow is None


async def test_a_restart_goes_on_with_the_plan_it_had(make):      # noqa: F811
    service, clock = make()
    service.sources.reading = {"soc": 100.0, "grid_present": True, "load_w": 600.0, "pv_w": 0.0, "grid_w": 640.0}
    await ready(service, clock["now"])
    await service.replan(clock["now"], "test")
    service.report, service.state.shadow = None, {"at": clock["now"].isoformat(), "soc": 90.0}
    clock["now"] += timedelta(minutes=50)
    await service.watch(clock["now"])
    assert service.state.shadow["soc"] < 90


async def test_a_plan_from_before_a_heavy_schedule_is_not_held(make):      # noqa: F811
    service, clock = make()
    service.sources.payload, service.state.last_full = {**service.sources.payload, "days": []}, "2026-10-16"
    await ready(service, clock["now"])
    await service.replan(clock["now"], "test")
    service.forecast = None
    clock["now"] += timedelta(minutes=10)
    assert (await service.replan(clock["now"], "test")).kept_from
    service.sources.payload = with_tomorrow(service.sources.payload, set(range(8, 20)))
    report = await service.replan(clock["now"], "schedule")
    assert report.table == FULL_TABLE and report.kept_from is None


async def test_the_reserve_rises_over_the_plan_there_was(make):      # noqa: F811
    service, clock = make()
    service.sources.payload = {**service.sources.payload, "days": []}
    service.state.last_full = "2026-10-16"
    await ready(service, clock["now"])
    quiet = await service.replan(clock["now"], "test")
    assert min(s.soc for s in quiet.table) == P.day_floor
    service.sources.payload = with_tomorrow(service.sources.payload, {9, 10, 11, 14, 15, 16})
    clock["now"] += timedelta(minutes=10)
    heavy = await service.replan(clock["now"], "schedule")
    assert heavy.reserve.soc > 80 and all(s.soc >= heavy.reserve.soc and s.grid_charge for s in heavy.table)


async def test_a_calibration_is_not_put_off_for_the_plan_there_was(make):      # noqa: F811
    service, clock = make()
    service.state.last_full = "2026-10-16"
    await ready(service, clock["now"])
    assert (await service.replan(clock["now"], "test")).plan.night < 100
    service.state.last_full = "2026-10-01"
    assert (await service.replan(clock["now"], "test")).table[0].soc == 100


async def test_a_season_without_schedules_is_planned_and_an_emergency_fills_the_battery(make):   # noqa: F811
    service, clock = make()
    service.sources.payload = {**service.sources.payload, "days": []}
    await ready(service, clock["now"])
    quiet = await service.replan(clock["now"], "test")
    assert quiet.fallback is None and quiet.plan.outages == () and quiet.table != FULL_TABLE
    service.sources.payload["schedules_suspended"] = True
    clock["now"] += timedelta(minutes=10)
    report = await service.replan(clock["now"], "test")
    assert report.table == FULL_TABLE and report.kept_from is None and "аварійні" in report.fallback
    good, service.sources.schedule = service.sources.schedule, None
    clock["now"] += timedelta(minutes=10)
    report = await service.replan(clock["now"], "test")
    assert report.kept_from and report.table == FULL_TABLE
    service.sources.schedule, service.sources.payload["schedules_suspended"] = good, False
    assert (await service.replan(clock["now"], "test")).reserve.soc == 100


async def test_the_journal_has_all_a_plan_was_made_from(make):       # noqa: F811
    service, clock = make()
    await ready(service, clock["now"])
    for _ in range(3):
        await service.replan(clock["now"], "test")
        clock["now"] += timedelta(hours=1)
    row, = [r for r in service.journal.read() if r["kind"] == "inputs"]
    assert len(row["load_mean"]) == len(row["load_p80"]) == 24 and "2026-10-18T12" in row["p50"]
    assert row["params"]["day_floor"] == service.reserve().soc
